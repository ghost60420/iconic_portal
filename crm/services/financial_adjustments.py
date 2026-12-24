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
    if after.get("opening_setup"):
        raise FinancialAdjustmentError("Use Opening Balance Setup for setup drafts and verification.")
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
    if request.after_values.get("opening_setup"):
        raise FinancialAdjustmentError("Use the Opening Balance Setup accountant and CEO review controls.")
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


# Opening preparation extends the existing adjustment/evidence/audit workflow.
# It deliberately has no posting or activation function.
from datetime import date

ACCOUNTING_START = date(2027, 1, 1)
OPENING_CLOSING_DATE = date(2026, 12, 31)


def opening_setup_queryset(actor):
    from crm.services.financial_permissions import scope_by_financial_side
    if not can_create_financial_adjustment(actor):
        raise FinancialAdjustmentError('Opening setup requires existing Finance or CEO permission.')
    return scope_by_financial_side(FinancialAdjustmentRequest.objects.filter(after_values__opening_setup=True), actor)


def opening_setup_initial(record):
    if not record:
        return {}
    data = dict(record.after_values.get('form_values', {}))
    data.update(draft_token=record.request_id.removeprefix('OPEN9-'), revision=record.after_values.get('revision', 1))
    return data


def _opening_identity(c):
    kind = c['balance_kind']
    if kind == 'BANK_CASH':
        part = str(c['balance_account'].pk) if c.get('balance_account') else ''
    elif kind in ('AR_CONTROL', 'AP_CONTROL'):
        part = kind
    elif kind in ('RECEIVABLE', 'PAYABLE', 'CUSTOMER_DEPOSIT', 'SUPPLIER_ADVANCE'):
        party = c.get('customer') or c.get('supplier')
        document = c.get('invoice') or c.get('supplier_bill')
        ref = str(document.pk) if document else (c.get('source_reference') or '').strip().casefold()
        part = f'{party.pk}:{ref}' if party and ref else ''
    else:
        part = (c.get('employee_reference') or c.get('source_reference') or '').strip().casefold()
    return sha256('|'.join((c['side'], c['currency'], kind, part)).encode()).hexdigest() if part else ''


@transaction.atomic
def save_opening_setup(*, actor, data, existing=None):
    from crm.forms_financial_core import OpeningBalanceSetupForm
    from crm.services.financial_permissions import can_manage_financial_transactions
    if not getattr(settings, 'FINANCIAL_CORE_WRITES_ENABLED', False):
        raise FinancialAdjustmentError('Financial writes are disabled.')
    scope = opening_setup_queryset(actor)
    form = OpeningBalanceSetupForm(data, user=actor)
    if not form.is_valid():
        raise FinancialAdjustmentError(form.errors.as_text())
    c = form.cleaned_data
    account, offset = c.get('balance_account'), c.get('offset_account')
    if account:
        FinancialAccount.objects.select_for_update().get(pk=account.pk)
    key = _opening_identity(c)
    record = None
    if existing:
        record = scope.select_for_update().get(pk=existing.pk)
        if record.state != 'DRAFT':
            raise FinancialAdjustmentError('Verified/submitted opening drafts are immutable. Reject and prepare a replacement.')
        if record.created_by_id != actor.pk and not can_manage_financial_transactions(actor):
            raise FinancialAdjustmentError('This opening draft belongs to another preparer.')
        if c.get('revision') != record.after_values.get('revision', 1):
            raise FinancialAdjustmentError('This draft changed in another session. Reload before editing.')
    request_id = 'OPEN9-' + str(c['draft_token']).replace('-', '')
    previous = FinancialAdjustmentRequest.objects.filter(request_id=request_id).first()
    if previous and (not record or previous.pk != record.pk):
        raise FinancialAdjustmentError('This draft was already saved. Open the existing draft instead of submitting twice.')
    if key and scope.exclude(pk=record.pk if record else None).exclude(state='REJECTED').filter(after_values__opening_identity=key).exists():
        raise FinancialAdjustmentError('An opening draft already exists for this account or original source. Review it instead of entering it again.')
    if c['balance_kind'] == 'BANK_CASH' and account:
        earlier = FinancialAdjustmentRequest.objects.filter(side=c['side'], currency=c['currency'], adjustment_type='OPENING').filter(Q(debit_account=account) | Q(credit_account=account)).exclude(pk=record.pk if record else None).exclude(state__in=('REJECTED', 'REVERSED'))
        if earlier.exists():
            raise FinancialAdjustmentError('An existing bank/opening proposal already covers this ledger account. Reconcile that proposal first.')
    values = {k: str(v.pk) if hasattr(v, 'pk') else str(v) if v is not None else '' for k,v in c.items() if k not in ('supporting_document', 'draft_token', 'revision')}
    revision = (record.after_values.get('revision', 0) if record else 0) + 1
    before = {'state': record.state, 'revision': revision - 1} if record else {}
    if record is None:
        record = FinancialAdjustmentRequest(request_id=request_id, adjustment_type='OPENING', created_by=actor)
    direction = c.get('balance_direction')
    record.journal_date = ACCOUNTING_START
    record.side, record.currency = c['side'], c['currency']
    record.native_amount = c.get('native_amount')
    record.rate_to_cad, record.rate_to_bdt = c.get('rate_to_cad'), c.get('rate_to_bdt')
    record.debit_account = account if direction == 'DEBIT' else offset if direction == 'CREDIT' else None
    record.credit_account = offset if direction == 'DEBIT' else account if direction == 'CREDIT' else None
    record.reason = c.get('notes') or 'Opening setup draft; source information incomplete.'
    record.before_values = {'closing_date': OPENING_CLOSING_DATE.isoformat(), 'live_records_unchanged': True}
    record.after_values = {'opening_setup': True, 'manual_balance_proposal': True, 'activation': 'DISABLED',
        'revision': revision, 'opening_identity': key, 'balance_kind': c['balance_kind'],
        'balance_account_id': account.pk if account else None, 'balance_direction': direction,
        'balance_status': c['balance_status'], 'source_reference': (c.get('source_reference') or '').strip().casefold(),
        'form_values': values, 'accountant_status': 'NOT_VERIFIED', 'ceo_status': 'NOT_APPROVED'}
    record.modified_by, record.state = actor, 'DRAFT'
    record.full_clean(); record.save()
    _audit(record, 'OPENING_DRAFT_SAVED', actor, reason=record.reason, before=before,
           after={'revision': revision, 'amount_status': c['balance_status'], 'activation': 'DISABLED'})
    return record


def opening_setup_issues(record):
    """Validation for preparation only; this does not authorize a ledger write."""
    from crm.forms_financial_core import OpeningBalanceSetupForm
    c = record.after_values.get('form_values', {})
    issues = []
    if record.native_amount is None or c.get('balance_status') == 'MISSING':
        issues.append('Provide the closing amount or explicitly confirm zero.')
    if not record.after_values.get('balance_account_id') or not c.get('balance_direction'):
        issues.append('Confirm the balance ledger account and debit/credit direction.')
    if not c.get('source_reference') or not c.get('reconciliation_notes'):
        issues.append('Provide the original source reference and reconciliation notes.')
    kind = c.get('balance_kind')
    if kind in ('RECEIVABLE', 'CUSTOMER_DEPOSIT') and not c.get('customer'):
        issues.append('Select the customer for this detailed balance.')
    if kind in ('PAYABLE', 'SUPPLIER_ADVANCE') and not c.get('supplier'):
        issues.append('Select the supplier for this detailed balance.')
    if kind in ('SALARY', 'OWNER_LOAN', 'OWNER_INVESTMENT', 'INVENTORY', 'FIXED_ASSET') and not c.get('employee_reference'):
        issues.append('Identify the employee, owner, inventory schedule or fixed asset.')
    if kind == 'BANK_CASH' and not c.get('bank_account'):
        issues.append('Select the separate bank/cash instrument; do not use a legacy expense mapping.')
    if record.native_amount and kind not in ('AR_CONTROL', 'AP_CONTROL'):
        if not record.debit_account_id or not record.credit_account_id:
            issues.append('Confirm the proposed offset; no offset is inferred.')
        if not record.rate_to_cad or not record.rate_to_bdt:
            issues.append('Provide evidenced exchange-rate snapshots for any proposed journal.')
    return issues


@transaction.atomic
def verify_opening_setup(record, *, actor, notes):
    from crm.services.financial_permissions import has_final_finance_approval_authority
    from crm.services.operations_permissions import operations_role_names, ROLE_FINANCE
    scope = opening_setup_queryset(actor)
    locked = scope.select_for_update().get(pk=record.pk)
    if has_final_finance_approval_authority(actor) or ROLE_FINANCE not in operations_role_names(actor):
        raise FinancialAdjustmentError('An independent authorized Finance accountant must verify; CEO approval cannot replace this verification.')
    if actor.pk == locked.created_by_id:
        raise FinancialAdjustmentError('An independent Finance reviewer must verify another preparer’s opening draft.')
    if locked.state != 'DRAFT':
        raise FinancialAdjustmentError('Only draft opening balances may be verified.')
    if timezone.localdate() < ACCOUNTING_START:
        raise FinancialAdjustmentError('Final December 31 closing balances can be verified only from January 1, 2027. Keep preparation as draft.')
    notes = _require_text(notes, 'Accountant reconciliation notes')
    issues = opening_setup_issues(locked)
    if issues:
        raise FinancialAdjustmentError(' '.join(issues))
    if not locked.evidence_documents.exists():
        raise FinancialAdjustmentError('A closing statement, cash count or balance schedule is required for accountant verification. A receipt is not mandatory.')
    if locked.after_values.get('balance_kind') in ('RECEIVABLE', 'AR_CONTROL', 'PAYABLE', 'AP_CONTROL'):
        title = 'Customer receivables' if locked.after_values['balance_kind'] in ('RECEIVABLE', 'AR_CONTROL') else 'Supplier payables'
        row = next((r for r in opening_reconciliation(actor) if r['side'] == locked.side and r['currency'] == locked.currency and r['title'] == title), None)
        if not row or not row['matched']:
            raise FinancialAdjustmentError('Detailed balances must reconcile to the corresponding proposed ledger control total before verification.')
    data = dict(locked.after_values)
    data.update(accountant_status='VERIFIED', accountant_id=actor.pk, accountant_verified_at=timezone.now().isoformat(), accountant_notes=notes)
    locked.after_values = data
    locked.state, locked.submitted_by, locked.submitted_at, locked.modified_by = 'SUBMITTED', actor, timezone.now(), actor
    locked.full_clean(); locked.save()
    _audit(locked, 'OPENING_ACCOUNTANT_VERIFIED', actor, reason=notes, after={'revision': data['revision'], 'activation': 'DISABLED'})
    return locked


@transaction.atomic
def decide_opening_setup(record, *, actor, approve, notes, confirm_self_approval=False):
    from crm.services.financial_permissions import has_final_finance_approval_authority
    locked = opening_setup_queryset(actor).select_for_update().get(pk=record.pk)
    notes = _require_text(notes, 'Decision notes')
    if locked.state not in ('DRAFT', 'SUBMITTED'):
        raise FinancialAdjustmentError('Only draft or accountant-verified setup records can be decided.')
    if approve:
        if not has_final_finance_approval_authority(actor):
            raise FinancialAdjustmentError('Final setup approval requires existing CEO authority.')
        if locked.state != 'SUBMITTED' or locked.after_values.get('accountant_status') != 'VERIFIED' or locked.after_values.get('accountant_id') == actor.pk:
            raise FinancialAdjustmentError('Independent accountant verification is required before CEO approval.')
        if locked.created_by_id == actor.pk and not confirm_self_approval:
            raise FinancialAdjustmentError('Explicit second confirmation is required for CEO self-approval.')
        locked.state, locked.approved_by, locked.approved_at = 'APPROVED', actor, timezone.now()
    else:
        if not can_approve_financial_adjustment(actor):
            raise FinancialAdjustmentError('Existing adjustment approval permission is required to reject a draft.')
        locked.state = 'REJECTED'
    locked.approval_notes, locked.modified_by = notes, actor
    locked.save(update_fields=('state', 'approved_by', 'approved_at', 'approval_notes', 'modified_by', 'modified_at'))
    _audit(locked, 'OPENING_CEO_APPROVED' if approve else 'OPENING_REJECTED', actor, reason=notes,
           after={'state': locked.state, 'self_approval': locked.created_by_id == actor.pk, 'activation': 'DISABLED'})
    return locked


def opening_reconciliation(actor):
    """Bounded aggregates, separate native currencies, no posting or imported zeros."""
    from django.db.models import Count, Sum, F, DecimalField, Case, When
    from crm.services.financial_reporting import _line_scope, ReportFilters
    from crm.services.financial_permissions import accessible_financial_sides
    recorded = {(r['journal__side'], r['journal__currency'], r['account__system_key']): r['total']
        for r in _line_scope(ReportFilters(as_of_date=OPENING_CLOSING_DATE)).filter(
            journal__side__in=accessible_financial_sides(actor),
            account__system_key__in=('ACCOUNTS_RECEIVABLE', 'ACCOUNTS_PAYABLE')).values(
            'journal__side', 'journal__currency', 'account__system_key').annotate(total=Sum(F('native_debit') - F('native_credit'))).order_by()}
    signed = Case(When(after_values__balance_direction='CREDIT', then=-F('native_amount')), default=F('native_amount'), output_field=DecimalField(max_digits=20, decimal_places=2))
    aggregates = list(opening_setup_queryset(actor).exclude(state='REJECTED').values('side', 'currency', 'after_values__balance_kind').annotate(
        total=Sum(signed), records=Count('pk'), missing=Count('pk', filter=Q(native_amount__isnull=True))))
    groups = {}
    for row in aggregates:
        group = groups.setdefault((row['side'], row['currency']), {})
        group[row['after_values__balance_kind']] = row
    rows = []
    for (side, currency), group in sorted(groups.items()):
        for detail, control, title in (('RECEIVABLE', 'AR_CONTROL', 'Customer receivables'), ('PAYABLE', 'AP_CONTROL', 'Supplier payables')):
            d, c = group.get(detail), group.get(control)
            complete = bool(d and c and not d['missing'] and not c['missing'])
            delta = d['total'] - c['total'] if complete else None
            rows.append({'side': side, 'currency': currency, 'title': title,
                'recorded': recorded.get((side, currency, 'ACCOUNTS_RECEIVABLE' if detail == 'RECEIVABLE' else 'ACCOUNTS_PAYABLE')),
                'details': d['total'] if d and not d['missing'] else None,
                'control': c['total'] if c and not c['missing'] else None,
                'difference': delta, 'matched': complete and delta == 0,
                'status': 'Schedule matches proposed control' if complete and delta == 0 else 'Reconciliation incomplete' if not complete else 'Mismatch — accountant review required'})
    return rows
