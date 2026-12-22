from decimal import Decimal
from hashlib import sha256

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from crm.models import CashBankAccount, FinancialAccount, FinancialAdjustmentRequest, FinancialAuditEvent
from crm.services.financial_currency import CurrencySnapshot, money
from crm.services.financial_journal import (
    JournalLineSpec,
    create_draft_journal,
    post_journal,
    reverse_journal,
)
from crm.services.financial_permissions import (
    can_approve_financial_adjustment,
    can_create_financial_adjustment,
)


class FinancialAdjustmentError(ValueError):
    pass


def _audit(record, action, actor, *, reason="", before=None, after=None):
    FinancialAuditEvent.objects.create(
        content_type=ContentType.objects.get_for_model(record, for_concrete_model=False),
        object_id=record.pk,
        action=action,
        reason=reason,
        before_value=before or {},
        after_value=after or {},
        source_reference=record.request_id,
        actor=actor,
    )


def _require_text(value, label):
    value = (value or "").strip()
    if not value:
        raise FinancialAdjustmentError(f"{label} is required.")
    return value


def _validate_bank_opening_proposal(values, actor):
    """Validate only the new prospective opening proposal; no ledger mutation."""
    from crm.services.financial_permissions import accessible_financial_sides, PROSPECTIVE_BANK_KEYS, BANK_TRACKING_START
    after = values.get("after_values") or {}
    if not after.get("bank_opening_proposal"):
        if values.get("adjustment_type") == FinancialAdjustmentRequest.TYPE_OPENING and any(
            getattr(values.get(field), "system_key", None) in PROSPECTIVE_BANK_KEYS
            for field in ("debit_account", "credit_account")
        ):
            raise FinancialAdjustmentError("Use the bank opening form for prospective banks.")
        return
    bank = CashBankAccount.objects.select_for_update().select_related("gl_account").filter(
        pk=after.get("bank_account_id"), side="CA", currency="CAD", kind="BANK",
        side__in=accessible_financial_sides(actor), gl_account__system_key__in=PROSPECTIVE_BANK_KEYS,
        gl_account__account_type="ASSET",
    ).first()
    if not bank or values.get("side") != "CA" or values.get("currency") != "CAD" or values.get("adjustment_type") != FinancialAdjustmentRequest.TYPE_OPENING:
        raise FinancialAdjustmentError("Select an authorized prospective Canadian bank opening.")
    if not values.get("journal_date") or values["journal_date"] < BANK_TRACKING_START:
        raise FinancialAdjustmentError("Prospective bank openings cannot predate December 20, 2026.")
    if Decimal(str(values.get("rate_to_cad", 0))) != 1 or Decimal(str(values.get("rate_to_bdt", 0))) <= 0:
        raise FinancialAdjustmentError("A CAD opening requires CAD rate 1 and an evidenced positive BDT rate.")
    debit, credit = values.get("debit_account"), values.get("credit_account")
    if not debit or not credit or bank.gl_account_id not in (debit.pk, credit.pk):
        raise FinancialAdjustmentError("The opening must use the selected bank asset.")
    offset = credit if debit.pk == bank.gl_account_id else debit
    if not offset.is_active or offset.account_type not in ("EQUITY", "LIABILITY"):
        raise FinancialAdjustmentError("Select an active, accountant-approved opening offset.")
    amount = money(after.get("statement_balance"))
    if not amount or abs(amount) != money(values.get("native_amount")) or (amount > 0) != (debit.pk == bank.gl_account_id):
        raise FinancialAdjustmentError("The journal proposal must match the signed statement balance.")
    if FinancialAdjustmentRequest.objects.filter(adjustment_type=FinancialAdjustmentRequest.TYPE_OPENING).filter(
        Q(debit_account_id=bank.gl_account_id) | Q(credit_account_id=bank.gl_account_id)
    ).exclude(state__in=(FinancialAdjustmentRequest.STATE_REJECTED, FinancialAdjustmentRequest.STATE_REVERSED)).exists():
        raise FinancialAdjustmentError("An opening proposal already exists for this bank. Review it before creating another.")


@transaction.atomic
def submit_adjustment_request(*, actor, evidence_documents=(), **values):
    if not can_create_financial_adjustment(actor):
        raise FinancialAdjustmentError("You do not have permission to propose financial adjustments.")
    _validate_bank_opening_proposal(values, actor)
    evidence_documents = tuple(evidence_documents)
    if not evidence_documents:
        raise FinancialAdjustmentError("At least one supporting evidence document is required.")
    after = values.get('after_values') or {}
    if after.get('manual_balance_proposal'):
        from crm.services.financial_permissions import accessible_financial_sides
        if values.get('side') not in accessible_financial_sides(actor):
            raise FinancialAdjustmentError('This country is outside your existing financial permissions.')
        exception = values.get('exception')
        evidence_type = ContentType.objects.get_for_model(exception).pk if exception else None
        if not exception or exception.side not in ('', values['side']) or any(
            document.object_id != exception.pk or document.content_type_id != evidence_type
            for document in evidence_documents
        ):
            raise FinancialAdjustmentError('Use the matching country review and its supporting documents.')
        kind = after.get('balance_kind')
        expected_type = {'BANK_CASH': 'OPENING', 'LIABILITY': 'OPENING', 'OWNER': 'OPENING',
                         'RECEIVABLE': 'RECEIVABLE', 'PAYABLE': 'PAYABLE'}.get(kind)
        if not expected_type or values.get('adjustment_type') != expected_type:
            raise FinancialAdjustmentError('The balance kind must match the existing adjustment workflow.')
        account_id = after.get('balance_account_id')
        account = FinancialAccount.objects.select_for_update().get(pk=account_id)
        if account not in (values.get('debit_account'), values.get('credit_account')):
            raise FinancialAdjustmentError('The proposed balance account must be included in the preview.')
        reference = _require_text(after.get('source_reference'), 'Original balance reference').casefold()
        values['after_values'] = dict(after, source_reference=reference)
        scope = FinancialAdjustmentRequest.objects.filter(side=values['side'], currency=values['currency'])
        if kind == 'BANK_CASH':
            duplicates = scope.filter(adjustment_type='OPENING').filter(
                Q(debit_account_id=account_id) | Q(credit_account_id=account_id))
            identity = str(account_id)
        else:
            duplicates = scope.filter(after_values__manual_balance_proposal=True,
                after_values__balance_kind=kind, after_values__source_reference=reference)
            identity = reference
        if duplicates.exclude(state__in=('REJECTED', 'REVERSED')).exists():
            raise FinancialAdjustmentError('A proposal already exists for this balance. Review it instead of entering it again.')
        # Existing unique request_id also prevents two concurrent confirmations
        # creating the same proposal. A rejected proposal can be replaced.
        key = '|'.join((values['side'], values['currency'], kind, identity))
        prefix = 'BAL-' + sha256(key.encode()).hexdigest()[:24] + '-'
        values['request_id'] = prefix + str(FinancialAdjustmentRequest.objects.filter(request_id__startswith=prefix).count())
    values["reason"] = _require_text(values.get("reason"), "Reason")
    if not values.get("before_values") or not values.get("after_values"):
        raise FinancialAdjustmentError("Before and after values are required.")
    now = timezone.now()
    request = FinancialAdjustmentRequest(
        **values,
        state=FinancialAdjustmentRequest.STATE_SUBMITTED,
        created_by=actor,
        modified_by=actor,
        submitted_by=actor,
        submitted_at=now,
    )
    request.full_clean()
    try:
        request.save()
    except IntegrityError as exc:
        raise FinancialAdjustmentError('This balance proposal was already submitted; review the existing request.') from exc
    request.evidence_documents.set(evidence_documents)
    _audit(
        request,
        "SUBMITTED",
        actor,
        reason=request.reason,
        after={"state": request.state, "before": request.before_values, "after": request.after_values},
    )
    return request


@transaction.atomic
def decide_adjustment_request(request, *, actor, approve, notes):
    if not can_approve_financial_adjustment(actor):
        raise FinancialAdjustmentError("You do not have permission to approve financial adjustments.")
    notes = _require_text(notes, "Approval notes")
    locked = FinancialAdjustmentRequest.objects.select_for_update().get(pk=request.pk)
    if locked.state != FinancialAdjustmentRequest.STATE_SUBMITTED:
        raise FinancialAdjustmentError("Only submitted adjustment requests may be decided.")
    if locked.created_by_id == actor.pk:
        raise FinancialAdjustmentError("A user may not approve their own high-risk adjustment.")
    if not locked.evidence_documents.exists():
        raise FinancialAdjustmentError("Supporting evidence is required before approval.")
    previous = locked.state
    now = timezone.now()
    locked.state = (
        FinancialAdjustmentRequest.STATE_APPROVED
        if approve
        else FinancialAdjustmentRequest.STATE_REJECTED
    )
    locked.approval_notes = notes
    locked.approved_by = actor if approve else None
    locked.approved_at = now if approve else None
    locked.modified_by = actor
    locked.save(
        update_fields=("state", "approval_notes", "approved_by", "approved_at", "modified_by", "modified_at")
    )
    _audit(
        locked,
        "APPROVED" if approve else "REJECTED",
        actor,
        reason=notes,
        before={"state": previous},
        after={"state": locked.state},
    )
    return locked


@transaction.atomic
def post_approved_adjustment(request, *, actor):
    if not getattr(settings, "FINANCIAL_CORE_WRITES_ENABLED", False):
        raise FinancialAdjustmentError("Finance posting is disabled.")
    if not can_approve_financial_adjustment(actor):
        raise FinancialAdjustmentError("You do not have permission to post financial adjustments.")
    locked = FinancialAdjustmentRequest.objects.select_for_update().select_related(
        "debit_account", "credit_account", "source_journal"
    ).get(pk=request.pk)
    if locked.state != FinancialAdjustmentRequest.STATE_APPROVED:
        raise FinancialAdjustmentError("Only approved adjustment requests may be posted.")
    if locked.created_by_id == actor.pk:
        raise FinancialAdjustmentError("A user may not post their own high-risk adjustment.")

    if locked.after_values.get('manual_balance_proposal'):
        raise FinancialAdjustmentError('Historical balance posting is disabled pending verified reconciliation and separate activation approval.')

    if locked.adjustment_type == FinancialAdjustmentRequest.TYPE_OPENING:
        from crm.services.financial_permissions import PROSPECTIVE_BANK_KEYS
        prospective = bool(locked.after_values.get("bank_opening_proposal")) or any(
            account.system_key in PROSPECTIVE_BANK_KEYS for account in (locked.debit_account, locked.credit_account)
        )
        if prospective and not getattr(settings, "FINANCIAL_BANK_OPENINGS_POSTING_ENABLED", False):
            raise FinancialAdjustmentError("Prospective bank opening posting is disabled pending accounting activation.")

    if locked.adjustment_type in {
        FinancialAdjustmentRequest.TYPE_RECEIVABLE,
        FinancialAdjustmentRequest.TYPE_PAYABLE,
        FinancialAdjustmentRequest.TYPE_CURRENCY,
    }:
        raise FinancialAdjustmentError(
            "This correction must be posted by its dedicated receivable, payable, or currency service."
        )
    if locked.adjustment_type == FinancialAdjustmentRequest.TYPE_REVERSAL:
        journal = reverse_journal(
            locked.source_journal,
            actor=actor,
            reason=locked.reason,
            reversal_date=locked.journal_date,
        )
    else:
        if locked.adjustment_type == FinancialAdjustmentRequest.TYPE_MANUAL and (
            not locked.debit_account.allow_manual_posting or not locked.credit_account.allow_manual_posting
        ):
            raise FinancialAdjustmentError("The selected control account does not allow manual posting.")
        amount = money(locked.native_amount)
        snapshot = CurrencySnapshot(
            native_amount=amount,
            currency=locked.currency,
            rate_to_cad=locked.rate_to_cad,
            rate_to_bdt=locked.rate_to_bdt,
            amount_cad=money(amount * locked.rate_to_cad),
            amount_bdt=money(amount * locked.rate_to_bdt),
            rate_path=("APPROVED_ADJUSTMENT_SNAPSHOT",),
        )
        journal = create_draft_journal(
            journal_date=locked.journal_date,
            reference=locked.request_id,
            description=locked.reason,
            side=locked.side,
            snapshot=snapshot,
            source_key=f"ADJUSTMENT:{locked.request_id}",
            source_record=locked,
            actor=actor,
            lines=(
                JournalLineSpec(
                    account_key=locked.debit_account.system_key,
                    debit=amount,
                    description=locked.reason,
                ),
                JournalLineSpec(
                    account_key=locked.credit_account.system_key,
                    credit=amount,
                    description=locked.reason,
                ),
            ),
        )
        journal = post_journal(journal, actor=actor)

    locked.state = FinancialAdjustmentRequest.STATE_POSTED
    locked.journal = journal
    locked.modified_by = actor
    locked.save(update_fields=("state", "journal", "modified_by", "modified_at"))
    _audit(
        locked,
        "POSTED",
        actor,
        reason=locked.reason,
        before={"state": FinancialAdjustmentRequest.STATE_APPROVED},
        after={"state": locked.state, "journal": journal.reference},
    )
    return locked
