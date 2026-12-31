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


# Step 10A extends the existing setup; all final posting stays disabled.
OPENING_CHECKLIST_KINDS = (
    ('RECEIVABLE', 'Outstanding customer invoices', ('RECEIVABLE', 'AR_CONTROL')),
    ('PAYABLE', 'Outstanding supplier bills', ('PAYABLE', 'AP_CONTROL')),
    ('SALARY', 'Outstanding employee salaries', ('SALARY',)),
    ('CUSTOMER_DEPOSIT', 'Customer deposits', ('CUSTOMER_DEPOSIT',)),
    ('SUPPLIER_ADVANCE', 'Supplier advances', ('SUPPLIER_ADVANCE',)),
    ('INVENTORY', 'Inventory', ('INVENTORY',)),
    ('FIXED_ASSET', 'Machinery and equipment', ('FIXED_ASSET',)),
    ('OWNER_LOAN', 'Owner loans', ('OWNER_LOAN',)),
    ('OWNER_INVESTMENT', 'Owner investments', ('OWNER_INVESTMENT',)),
    ('OTHER_ASSET', 'Other assets', ('OTHER_ASSET',)),
    ('LIABILITY', 'Other liabilities', ('LIABILITY',)),
    ('EQUITY', 'Opening equity', ('EQUITY',)),
)
OPENING_STAGES = ('Not Started', 'Draft Saved', 'Ready for Review', 'Accountant Verified', 'CEO Approved', 'Activated')


def opening_checklist_definitions(actor, banks):
    from crm.services.chart_of_accounts import STEP9_INSTRUMENTS
    from crm.services.financial_permissions import accessible_financial_sides
    sides = accessible_financial_sides(actor)
    by_key = {bank.gl_account.system_key: bank for bank in banks}
    rows = []
    for code, key, title, kind, side, currency in STEP9_INSTRUMENTS:
        if side not in sides:
            continue
        bank = by_key.get(key)
        rows.append(dict(key='BANK_' + key, side=side, title=f'{title} ({currency})',
            kind='BANK_CASH', kinds=('BANK_CASH',), bank_id=bank.pk if bank else None,
            currency=currency, mapping_missing=bank is None))
    for side in sorted(sides):
        for key, title, kinds in OPENING_CHECKLIST_KINDS:
            rows.append(dict(key=key, side=side, title=title, kind=key, kinds=kinds,
                bank_id=None, currency='CAD' if side == 'CA' else 'BDT', mapping_missing=False))
    return rows


def opening_checklist(actor, banks):
    from django.db.models import Case, When, Value, IntegerField, Min, Count, Window, F, Exists, OuterRef
    from django.db.models.functions import RowNumber
    from crm.services.financial_permissions import accessible_financial_sides
    from urllib.parse import urlencode
    rows = opening_checklist_definitions(actor, banks)
    stage = Case(
        When(journal__state='POSTED', then=Value(5)),
        When(state='APPROVED', after_values__accountant_status='VERIFIED', then=Value(4)),
        When(state='SUBMITTED', after_values__accountant_status='VERIFIED', then=Value(3)),
        When(state='DRAFT', after_values__preparation_status='READY_FOR_REVIEW', then=Value(2)),
        default=Value(1), output_field=IntegerField())
    # Presentation metadata uses the same grouped query; evidence joins must not multiply balances.
    from crm.models import FinancialDocument
    evidence = FinancialDocument.objects.filter(adjustment_requests=OuterRef('pk'))
    groups = list(opening_setup_queryset(actor).exclude(state='REJECTED').values(
        'side', 'currency', 'after_values__balance_kind', 'after_values__form_values__bank_account'
    ).annotate(stage=Min(stage), records=Count('pk'), first_id=Min('pk'),
        display_amount=Min('native_amount'), missing_amounts=Count('pk', filter=Q(native_amount__isnull=True)),
        evidenced_records=Count('pk', filter=Exists(evidence))).order_by())
    decisions = FinancialAuditEvent.objects.filter(action='OPENING_APPLICABILITY',
        after_value__side__in=accessible_financial_sides(actor), after_value__closing_date=OPENING_CLOSING_DATE.isoformat()
    ).annotate(latest=Window(RowNumber(), partition_by=F('source_reference'), order_by=F('id').desc())).filter(latest=1)
    decisions = {(event.after_value['side'], event.after_value['item']): event for event in decisions}
    for row in rows:
        matches = [g for g in groups if g['side'] == row['side'] and g['after_values__balance_kind'] in row['kinds']
            and (row['kind'] != 'BANK_CASH' or str(g['after_values__form_values__bank_account']) == str(row['bank_id']))]
        decision = decisions.get((row['side'], row['key']))
        row.update(stage=min((g['stage'] for g in matches), default=0), records=sum(g['records'] for g in matches),
            version=decision.pk if decision else 0, reason=decision.reason if decision else '',
            not_applicable=bool(decision and decision.after_value.get('not_applicable') and not matches))
        row['display_amount'] = matches[0]['display_amount'] if len(matches)==1 and row['records']==1 else None
        row['missing_amounts'] = sum(g['missing_amounts'] for g in matches)
        row['evidenced_records'] = sum(g['evidenced_records'] for g in matches)
        row['status'] = 'Not applicable' if row['not_applicable'] else OPENING_STAGES[row['stage']]
        row['currencies'] = ', '.join(sorted({g['currency'] for g in matches}))
        params = dict(setup='opening', kind=row['kind'], side=row['side'], currency=row['currency'])
        if row['bank_id']:
            params['bank_account'] = row['bank_id']
        row['entry_url'] = '?' + urlencode(params)
        row['draft_url'] = '?setup=opening&draft=' + str(min(g['first_id'] for g in matches)) if matches else ''
    required = [r for r in rows if not r['not_applicable']]
    ready = sum(r['stage'] >= 2 for r in required)
    return dict(rows=rows, groups=[dict(title={'CA':'Canada','BD':'Bangladesh'}[side], rows=[r for r in rows if r['side']==side]) for side in ('CA','BD') if any(r['side']==side for r in rows)], total=len(required), prepared=ready,
        verified=sum(r['stage'] >= 3 for r in required), approved=sum(r['stage'] >= 4 for r in required),
        not_applicable=len(rows)-len(required), progress=round(100*ready/len(required)) if required else 0)


def financial_year_readiness(actor, checklist, periods=None):
    """Reuse authorized checklist and prefetched periods; no per-item queries."""
    from calendar import monthrange
    from crm.models import FinancialPeriod
    from crm.services.financial_permissions import accessible_financial_sides
    sides = sorted(accessible_financial_sides(actor))
    if periods is None:
        periods = list(FinancialPeriod.objects.filter(side__in=('', *sides),
            start_date__lte=date(2027,12,31), end_date__gte=ACCOUNTING_START).values('side','start_date','end_date','state'))
    calendar_rows = []
    for side in sides:
        ready = closed = 0
        for month in range(1,13):
            start, end = date(2027,month,1), date(2027,month,monthrange(2027,month)[1])
            matches = [p for p in periods if p['side'] in ('',side) and p['start_date'] <= end and p['end_date'] >= start]
            if len(matches) == 1 and (matches[0]['side'],matches[0]['start_date'],matches[0]['end_date']) == (side,start,end):
                ready += 1
                closed += matches[0]['state'] != FinancialPeriod.STATE_OPEN
        calendar_rows.append(dict(side=side, ready=ready, closed=closed, complete=ready==12))
    required = [r for r in checklist['rows'] if not r['not_applicable']]
    return dict(calendar_rows=calendar_rows, calendar_ready=all(r['complete'] for r in calendar_rows),
        drafts=sum(r['records'] for r in required),
        missing_balances=sum(not r['records'] or bool(r['missing_amounts']) for r in required),
        missing_documents=sum(r['evidenced_records'] < max(r['records'],1) for r in required),
        mappings_missing=sum(r['mapping_missing'] for r in required),
        year_recognized=timezone.localdate() >= ACCOUNTING_START)


@transaction.atomic
def set_opening_applicability(*, actor, side, item, not_applicable, reason, version):
    from crm.services.financial_journal import _audit as audit
    if not getattr(settings, 'FINANCIAL_CORE_WRITES_ENABLED', False):
        raise FinancialAdjustmentError('Financial writes are disabled.')
    scope = opening_setup_queryset(actor)
    reason = _require_text(reason, 'Applicability reason')
    # Existing chart row is a shared serialization anchor; no ledger row is changed.
    FinancialAccount.objects.select_for_update().get(system_key='ACCOUNTS_RECEIVABLE')
    banks = list(CashBankAccount.objects.select_related('gl_account').filter(gl_account__account_type='ASSET'))
    definition = next((r for r in opening_checklist_definitions(actor, banks) if r['key'] == item and r['side'] == side), None)
    if not definition:
        raise FinancialAdjustmentError('This checklist item or country is not permitted.')
    source = f'OPEN10A:{OPENING_CLOSING_DATE}:{side}:{item}'
    previous = FinancialAuditEvent.objects.filter(action='OPENING_APPLICABILITY', source_reference=source).order_by('-pk').first()
    if previous and previous.after_value.get('not_applicable') == not_applicable and previous.reason == reason:
        return previous  # Idempotent double submission.
    if int(version or 0) != (previous.pk if previous else 0):
        raise FinancialAdjustmentError('This checklist changed. Reload before recording a new decision.')
    active = scope.filter(side=side, after_values__balance_kind__in=definition['kinds']).exclude(state='REJECTED')
    if definition['kind'] == 'BANK_CASH':
        active = active.filter(after_values__form_values__bank_account=str(definition['bank_id']))
    if not_applicable and active.exists():
        raise FinancialAdjustmentError('Review the existing opening records first; an item with saved balances cannot be marked not applicable.')
    return audit(actor, 'OPENING_APPLICABILITY', actor, reason=reason,
        before=previous.after_value if previous else {},
        after={'side': side, 'item': item, 'closing_date': OPENING_CLOSING_DATE.isoformat(),
               'not_applicable': not_applicable, 'activation': 'DISABLED'}, source_reference=source)


@transaction.atomic
def submit_opening_setup(record, *, actor, notes):
    from crm.services.financial_permissions import can_manage_financial_transactions
    locked = opening_setup_queryset(actor).select_for_update().get(pk=record.pk)
    if not getattr(settings, 'FINANCIAL_CORE_WRITES_ENABLED', False):
        raise FinancialAdjustmentError('Financial writes are disabled.')
    if locked.state != 'DRAFT' or (locked.created_by_id != actor.pk and not can_manage_financial_transactions(actor)):
        raise FinancialAdjustmentError('Only an authorized preparer can submit an unposted draft.')
    notes = _require_text(notes, 'Submission notes')
    issues = opening_setup_issues(locked)
    if issues:
        raise FinancialAdjustmentError(' '.join(issues))
    if locked.after_values.get('preparation_status') == 'READY_FOR_REVIEW':
        return locked
    locked.after_values = dict(locked.after_values, preparation_status='READY_FOR_REVIEW',
        review_requested_by=actor.pk, review_requested_at=timezone.now().isoformat(), review_request_notes=notes)
    locked.modified_by = actor
    locked.save(update_fields=('after_values', 'modified_by', 'modified_at'))
    _audit(locked, 'OPENING_REVIEW_REQUESTED', actor, reason=notes, after={'activation': 'DISABLED'})
    return locked


def opening_full_reconciliation(actor):
    """Closing targets only. Never count per-draft offsets or AR/AP controls twice."""
    from django.db.models import Sum, F
    from crm.services.financial_reporting import ReportFilters, _line_scope
    from crm.services.financial_permissions import accessible_financial_sides
    zero = Decimal('0')
    # Reuse the journal money rounding per source, before summing. SQLite float
    # multiplication/rounding is not an accounting conversion rule.
    grouped = {}
    fields = ('side','currency','native_amount','rate_to_cad','rate_to_bdt',
        'after_values__balance_kind','after_values__balance_account_id','after_values__balance_direction')
    for source in opening_setup_queryset(actor).exclude(state='REJECTED').values(*fields).iterator(chunk_size=1000):
        key = (source['side'],source['currency'],source['after_values__balance_kind'],source['after_values__balance_account_id'])
        row = grouped.setdefault(key,dict(side=key[0],currency=key[1],after_values__balance_kind=key[2],
            after_values__balance_account_id=key[3],records=0,missing=0,missing_rates=0,
            debit=zero,credit=zero,cad_debit=zero,cad_credit=zero,bdt_debit=zero,bdt_credit=zero))
        row['records'] += 1
        direction = source['after_values__balance_direction']
        if source['native_amount'] is None or not key[3] or direction not in ('DEBIT','CREDIT'):
            row['missing'] += 1
            continue
        amount = money(source['native_amount']); column = direction.lower()
        row[column] += amount
        if amount and (source['rate_to_cad'] is None or source['rate_to_bdt'] is None):
            row['missing_rates'] += 1
        for base in ('cad','bdt'):
            rate = source['rate_to_'+base]
            if rate is not None or amount == 0:
                row[base+'_'+column] += money(amount * rate) if rate is not None else zero
    rows = list(grouped.values())
    ledger = list(_line_scope(ReportFilters(as_of_date=OPENING_CLOSING_DATE)).filter(
        journal__side__in=accessible_financial_sides(actor), account__account_type__in=('ASSET','LIABILITY','EQUITY')
    ).values('journal__side','journal__currency','account_id','account__code','account__name').annotate(total=Sum(F('native_debit')-F('native_credit'))).order_by())
    recorded = {(r['journal__side'],r['journal__currency'],r['account_id']):r for r in ledger}
    names = {key:title for key,title,_ in OPENING_CHECKLIST_KINDS}
    names.update(BANK_CASH='Bank / cash / clearing', AR_CONTROL='AR comparison control', AP_CONTROL='AP comparison control')
    totals = {}; detail = []
    for row in rows:
        kind = row['after_values__balance_kind']; row['kind'] = names.get(kind,kind)
        row['debit'] = money(row['debit'] or zero); row['credit'] = money(row['credit'] or zero)
        key=(row['side'],row['currency']); group=totals.setdefault(key,dict(side=key[0],currency=key[1],debit=zero,credit=zero,cad_debit=zero,cad_credit=zero,bdt_debit=zero,bdt_credit=zero,missing=0,missing_rates=0))
        existing = recorded.get((*key,row['after_values__balance_account_id']))
        row['recorded'] = existing['total'] if existing else None
        row['account_label'] = f"{existing['account__code']} {existing['account__name']}" if existing else 'No posted closing activity; mapping/source still needs review'
        row['target'] = None if row['missing'] else row['debit']-row['credit']
        row['difference'] = row['target']-row['recorded'] if row['target'] is not None and row['recorded'] is not None else None
        row['comparison_only'] = kind in ('AR_CONTROL','AP_CONTROL')
        if not row['comparison_only']:
            for field in ('debit','credit','cad_debit','cad_credit','bdt_debit','bdt_credit'):
                group[field] += row[field] or zero
            group['missing'] += row['missing']; group['missing_rates'] += row['missing_rates']
        detail.append(row)
    controls=[]
    for key,group in totals.items():
        group['difference']=money(group['debit']-group['credit']) if not group['missing'] else None
        group['cad_difference']=money(group['cad_debit']-group['cad_credit']) if not group['missing'] and not group['missing_rates'] else None
        group['bdt_difference']=money(group['bdt_debit']-group['bdt_credit']) if not group['missing'] and not group['missing_rates'] else None
        for a,b,title in (('RECEIVABLE','AR_CONTROL','Customer receivables'),('PAYABLE','AP_CONTROL','Supplier payables')):
            items=[r for r in rows if (r['side'],r['currency'])==key and r['after_values__balance_kind']==a]
            compares=[r for r in rows if (r['side'],r['currency'])==key and r['after_values__balance_kind']==b]
            known=bool(items and compares and all(r['target'] is not None for r in items+compares))
            difference=sum((r['target'] for r in items),zero)-sum((r['target'] for r in compares),zero) if known else None
            if items or compares:controls.append(dict(side=key[0],currency=key[1],title=title,difference=difference,matched=known and difference==0))
    converted = []
    for side in sorted({group['side'] for group in totals.values()}):
        groups = [group for group in totals.values() if group['side']==side]
        incomplete = any(group['missing'] or group['missing_rates'] for group in groups)
        for base in ('cad','bdt'):
            debit=sum((group[base+'_debit'] for group in groups),zero)
            credit=sum((group[base+'_credit'] for group in groups),zero)
            converted.append(dict(side=side,currency=base.upper(),debit=None if incomplete else debit,
                credit=None if incomplete else credit,difference=None if incomplete else money(debit-credit)))
    overlaps = []
    accounts = {}
    for row in detail:
        if not row['comparison_only'] and row['after_values__balance_account_id']:
            key=(row['side'],row['currency'],row['after_values__balance_account_id'])
            accounts.setdefault(key,set()).add(row['kind'])
    for key,kinds in accounts.items():
        if len(kinds)>1:
            overlaps.append(f"{key[0]} {key[1]}: {', '.join(sorted(kinds))} share one ledger account. Reconcile overlapping schedules before approval.")
    return {'balance_rows':detail,'closing_totals':list(totals.values()),'control_rows':controls,'converted_totals':converted,'overlap_warnings':overlaps,
        'preview_warning':'Closing targets are not additional transactions. Existing balances and source allocations must be reconciled; differences do not authorize a correcting journal.'}


def opening_history_preview(actor, kind, page=1):
    from django.core.paginator import Paginator
    from django.db.models import F, Sum
    from django.urls import reverse
    from urllib.parse import urlencode
    from crm.models import Invoice, SupplierBill
    from crm.services.financial_permissions import scope_invoices_for_user, accessible_financial_sides, can_view_payroll_detail
    from crm.services.financial_reporting import _line_scope, ReportFilters
    sides = accessible_financial_sides(actor)
    if kind == 'receivables':
        qs = scope_invoices_for_user(Invoice.objects.filter(is_archived=False, issue_date__lte=OPENING_CLOSING_DATE)
            .exclude(status='cancelled'),actor).annotate(recorded_outstanding=F('total_amount')-F('paid_amount'))
        qs = qs.filter(recorded_outstanding__gt=0).select_related('customer').order_by('due_date','pk')
        result=Paginator(qs,25).get_page(page)
        for row in result:
            row.review_title=row.invoice_number;row.review_party=str(row.customer)
            row.review_amount=row.recorded_outstanding;row.review_currency=row.currency
            side = (row.invoice_region or '').strip().upper()
            row.entry_url = ('?'+urlencode(dict(setup='opening',kind='RECEIVABLE',side=side,
                currency=row.currency,customer=row.customer_id,invoice=row.pk,source_reference=row.invoice_number))) if side in sides else ''
            row.review_title += ' / ' + (side if side in sides else 'Country unconfirmed; review source first')
            row.source_url=reverse('invoice_view',args=[row.pk])
    elif kind == 'payables':
        result=Paginator(SupplierBill.objects.filter(side__in=sides,bill_date__lte=OPENING_CLOSING_DATE,remaining_amount__gt=0)
            .exclude(approval_status__in=('REJECTED','REVERSED')).select_related('supplier').order_by('due_date','pk'),25).get_page(page)
        for row in result:
            row.review_title=row.bill_number;row.review_party=str(row.supplier)
            row.review_amount=row.remaining_amount;row.review_currency=row.currency
            row.entry_url='?'+urlencode(dict(setup='opening',kind='PAYABLE',side=row.side,currency=row.currency,
                supplier=row.supplier_id,supplier_bill=row.pk,source_reference=row.bill_number))
            row.source_url=reverse('financial_supplier_center')
    elif kind in ('deposits','payroll'):
        if kind=='payroll' and not can_view_payroll_detail(actor):
            raise FinancialAdjustmentError('Existing payroll detail permission is required.')
        key='PAYROLL_PAYABLE' if kind=='payroll' else 'CUSTOMER_DEPOSITS'
        qs=_line_scope(ReportFilters(as_of_date=OPENING_CLOSING_DATE)).filter(journal__side__in=sides,account__system_key=key)
        qs=qs.values('journal__side','journal__currency','customer_id','customer__account_brand').annotate(amount=Sum(F('native_credit')-F('native_debit'))).order_by('journal__side','journal__currency','customer_id')
        result=Paginator(qs,25).get_page(page)
    else:
        raise FinancialAdjustmentError('Choose a permitted historical source section.')
    return {'history_kind':kind,'history_page':result}


def opening_funding_preview(actor, page=1):
    from django.core.paginator import Paginator
    from django.db.models import Sum, F
    from crm.services.financial_permissions import scope_finance_operations_for_user, accessible_financial_sides
    from crm.services.financial_reporting import bangladesh_center_funding, bangladesh_center_lines, _line_scope, ReportFilters
    from datetime import date
    filters=ReportFilters(start_date=date(1900,1,1),end_date=OPENING_CLOSING_DATE,side='BD')
    qs=scope_finance_operations_for_user(bangladesh_center_funding(filters.start_date,filters.end_date),actor)
    transfers=Paginator(qs.select_related('from_account','to_account').order_by('-transaction_date','-pk'),25).get_page(page)
    # Reuse the verified principal/fee distinction. Never rewrite the historical journal.
    excluded=_line_scope(filters).exclude(pk__in=bangladesh_center_lines(filters).values('pk')).filter(account__account_type='COGS')
    excluded=excluded.filter(journal__side__in=accessible_financial_sides(actor))
    exceptions=list(excluded.values('journal_id','journal__reference','journal__currency','account__code','account__name')
        .annotate(amount=Sum(F('native_debit')-F('native_credit'))).order_by('journal_id')[:100])
    return {'funding_page':transfers,'funding_exceptions':exceptions}
