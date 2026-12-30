"""Display-only financial identifiers shared by existing entry services.

A separate helper is required because legacy receipts, bills and payroll do not
all have a FinanceOperation. It writes only the two reference metadata tables;
original numbers, dates, journals, balances and approval rules are never edited.
GET callers use annotate_financial_reference(), not per-row allocation/lookups.
"""
from calendar import monthrange
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from functools import wraps
import time

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, OperationalError, connections, transaction
from django.db.models import CharField, F, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from crm.models import FinancialDisplayReference, FinancialReferenceSequence

OPERATION_PREFIXES = {
    **dict.fromkeys(("CUSTOMER_PAYMENT", "CUSTOMER_REFUND", "CUSTOMER_CREDIT_NOTE", "CUSTOMER_CREDIT"), "PAY"),
    **dict.fromkeys(("COMPANY_EXPENSE", "UTILITY_BILL", "PRODUCTION_COST", "FACTORY_DAILY_COST"), "EXP"),
    "SUPPLIER_BILL": "BILL", "SUPPLIER_PAYMENT": "SP", "PAYROLL": "SAL", "ACCOUNT_TRANSFER": "TRF",
    **dict.fromkeys(("BANK_DEPOSIT", "BANK_WITHDRAWAL", "CASH_DEPOSIT", "CASH_WITHDRAWAL", "BANK_FEE", "PROCESSOR_FEE"), "BNK"),
    **dict.fromkeys(("OWNER_INVESTMENT", "OWNER_WITHDRAWAL", "LOAN_RECEIVED", "LOAN_PRINCIPAL", "LOAN_INTEREST", "SHAREHOLDER_ADVANCE", "SHAREHOLDER_REPAYMENT"), "OWN"),
}
PREFIXES = frozenset(("PAY", "EXP", "BILL", "SP", "BNK", "TRF", "SAL", "OWN"))
_current_operation = ContextVar("financial_reference_operation", default=None)


@contextmanager
def operation_reference_scope(operation):
    """Bind generated accounting mirrors to the existing approved operation."""
    token = _current_operation.set(operation)
    try:
        yield
    finally:
        _current_operation.reset(token)


def reference_on_success(function):
    """Metadata-only extension of existing atomic entry services; never retries business writes."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        with transaction.atomic():
            owner = args[0] if args and hasattr(args[0], "_meta") else None
            scope = operation_reference_scope(owner) if owner is not None and _current_operation.get() is None else nullcontext()
            with scope:
                result = function(*args, **kwargs)
            records = list(result.values()) if isinstance(result, dict) else list(result) if isinstance(result, (tuple, list)) else [result]
            sources = [row for row in records if hasattr(row, "_meta") and row._meta.model_name != "journalentry"]
            for source in sources:
                root = ensure_financial_reference(source)
                if root:
                    fields = {field.name for field in source._meta.fields}
                    for name in ("journal", "financial_journal", "payable_journal"):
                        if name in fields and getattr(source, name + "_id", None):
                            bind_financial_sources(root, getattr(source, name))
                    for row in records:
                        if hasattr(row, "_meta") and row._meta.model_name == "journalentry":
                            bind_financial_sources(root, row)
            return result
    return wrapped


def save_with_financial_reference(record):
    """Save an existing draft form and its display metadata in one transaction."""
    with transaction.atomic():
        record.save()
        ensure_financial_reference(record)
    return record


def _identity(source):
    if not source.pk:
        raise ValidationError("Save the existing financial record before assigning a display reference.")
    return {"source_model": source._meta.label_lower, "source_object_id": source.pk}


def _spec(source):
    """Use existing typed dates only; a fallback is explicit metadata, not a new transaction date."""
    name = source._meta.model_name
    if name == "financeoperation":
        return OPERATION_PREFIXES.get(source.operation_type), source.transaction_date, "transaction_date"
    fields = {"invoicepayment": ("PAY", "payment_date"), "supplierbill": ("BILL", "bill_date"),
              "expenserecord": ("EXP", "expense_date"), "productioncostrecord": ("EXP", "cost_date"),
              "payrollbatch": ("SAL", "period_end")}
    if name in fields:
        prefix, field = fields[name]
        return prefix, getattr(source, field), field
    if name == "receivableevent" and source.kind in ("CASH_RECEIPT", "REFUND", "CREDIT_NOTE"):
        return "PAY", source.event_date, "event_date"
    if name == "payableevent" and source.kind in ("PAYMENT", "CREDIT", "REFUND"):
        return "SP", source.event_date, "event_date"
    if name == "bdstaffmonth":
        return "SAL", date(source.year, source.month, monthrange(source.year, source.month)[1]), "salary_period"
    if name == "moneytransfer":
        if source.bd_entry_id:
            return "TRF", source.bd_entry.date, "linked_accounting_date"
        stamp = source.created_at
        day = timezone.localtime(stamp).date() if timezone.is_aware(stamp) else stamp.date()
        return "TRF", day, "created_at_fallback"
    if name == "journalentry" and source.source_key.startswith("COMPANY-TRANSFER:") and source.source_key.endswith(":OUT"):
        return "TRF", source.journal_date, "journal_date"
    return None, None, "unsupported_or_ambiguous"


def _explicit_parent(source):
    """Only persisted relationships or the existing exact transfer source-key protocol."""
    from django.contrib.contenttypes.models import ContentType
    from crm.models import FinanceOperation, InvoicePayment, ReceivableEvent, MoneyTransfer, JournalEntry
    name = source._meta.model_name
    if name == "financeoperation":
        return None
    active = _current_operation.get()
    if active is not None and (active._meta.label_lower, active.pk) != (source._meta.label_lower, source.pk):
        return active
    db = source._state.db or "default"
    ct = ContentType.objects.db_manager(db).get_for_model(source, for_concrete_model=False)
    parents = list(FinanceOperation.objects.using(db).filter(source_content_type=ct, source_object_id=source.pk).order_by("pk")[:2])
    if len(parents) > 1:
        raise ValidationError("Multiple finance operations share this source; review the reference mapping explicitly.")
    if parents:
        return parents[0]
    if name == "supplierbill":
        try:
            return source.expense_record
        except ObjectDoesNotExist:
            pass
    if name == "receivableevent" and source.legacy_invoice_payment_id:
        return source.legacy_invoice_payment
    if name == "payableevent" and source.kind == "BILL" and source.source_bill_id:
        return source.source_bill
    if name == "productioncostrecord":
        if source.expense_id:
            return source.expense
        if source.supplier_bill_id:
            return source.supplier_bill
    if name == "accountingentry":
        matches = list(InvoicePayment.objects.using(db).filter(accounting_entry_id=source.pk).order_by("pk")[:2])
        if len(matches) > 1:
            raise ValidationError("Multiple receipts share this historical entry; reference mapping requires review.")
        if matches:
            return matches[0]
        transfer = MoneyTransfer.objects.using(db).filter(bd_entry_id=source.pk).first()
        if transfer:
            return transfer
        return ReceivableEvent.objects.using(db).filter(accounting_entry_id=source.pk).first()
    if name == "journalentry":
        for related in ("receivable_event", "payable_event", "expense_record", "supplier_bill", "payroll_batch"):
            try:
                record = getattr(source, related)
            except (AttributeError, ObjectDoesNotExist):
                continue
            if record:
                return record
        if source.source_content_type_id and source.source_object_id:
            label = source.source_content_type.model
            if label in ("financeoperation", "invoicepayment", "expenserecord", "supplierbill", "payrollbatch", "productioncostrecord"):
                return source.source_record
        if source.source_key.startswith("COMPANY-TRANSFER:") and source.source_key.rsplit(":", 1)[-1] in ("IN", "FX"):
            return JournalEntry.objects.using(db).filter(source_key=source.source_key.rsplit(":", 1)[0] + ":OUT").first()
    return None


def _root(row):
    return row.canonical_reference if row.canonical_reference_id else row


def _assign(source, canonical=None, seen=None):
    db = source._state.db or "default"
    identity = _identity(source)
    existing = FinancialDisplayReference.objects.using(db).select_related("canonical_reference").filter(**identity).first()
    if existing:
        root = _root(existing)
        if canonical is not None and root.pk != _root(canonical).pk:
            raise ValidationError("An issued display reference cannot be reassigned to another transaction.")
        return root
    seen = set(seen or ())
    key = (identity["source_model"], identity["source_object_id"])
    if key in seen:
        raise ValidationError("A financial source relationship contains a reference cycle.")
    seen.add(key)
    if canonical is None:
        parent = _explicit_parent(source)
        if parent is not None:
            canonical = _assign(parent, seen=seen)
    if canonical is not None:
        canonical = _root(canonical)
        FinancialDisplayReference.objects.using(db).create(**identity, canonical_reference=canonical,
            reference_date=canonical.reference_date, date_basis="explicit_source_alias")
        return canonical
    prefix, day, basis = _spec(source)
    if prefix not in PREFIXES:
        return None
    if not isinstance(day, date):
        raise ValidationError("A verified record date is required for the display reference year.")
    return _allocate_reference(source, prefix, day, basis)


def _allocate_reference(source, prefix, day, basis):
    """Caller owns the atomic metadata transaction; never saves the source."""
    db = source._state.db or "default"
    counter, _ = FinancialReferenceSequence.objects.using(db).get_or_create(prefix=prefix, year=day.year)
    # SQL increment is atomic on SQLite as well as row-locking databases.
    # select_for_update() alone does not protect SQLite counters.
    FinancialReferenceSequence.objects.using(db).filter(pk=counter.pk).update(last_value=F("last_value") + 1)
    counter.refresh_from_db(using=db, fields=["last_value"])
    return FinancialDisplayReference.objects.using(db).create(**_identity(source),
        reference=f"{prefix}-{day.year:04d}-{counter.last_value:05d}", reference_date=day, date_basis=basis)


def assign_approved_legacy_transfer_pair(sending_id, receiving_id, *, approved_source_ids,
                                       expected_reference, expected_date, using="default"):
    """Explicit operator-only mapping of an evidenced, CEO-approved legacy pair.

    Not called by GET, normal backfill or financial posting. The approved batch
    manifest is retained with recovery evidence. Only reference metadata changes.
    Original transfer references, dates, values and audits remain untouched.
    """
    from crm.models import AccountingEntry, AccountingEntryAudit
    ids = {sending_id, receiving_id}
    if len(ids) != 2 or not ids.issubset(set(approved_source_ids)):
        raise ValidationError("Both distinct source IDs require explicit CEO approval.")
    if not expected_reference or not isinstance(expected_date, date):
        raise ValidationError("A verified original reference and date are required.")
    nested = connections[using].in_atomic_block
    for attempt in range(8):
        try:
            with transaction.atomic(using=using):
                legs = list(AccountingEntry.objects.using(using).select_for_update()
                            .filter(transfer_ref=expected_reference).order_by("pk"))
                by_id = {row.pk: row for row in legs}
                if len(legs) != 2 or set(by_id) != ids:
                    raise ValidationError("The original reference must identify exactly the approved two legs.")
                sending, receiving = by_id[sending_id], by_id[receiving_id]
                for row, side, direction, currency in ((sending, "CA", "OUT", "CAD"),
                                                       (receiving, "BD", "IN", "BDT")):
                    if (row.side, row.direction, row.currency, row.main_type, row.date) != (
                            side, direction, currency, "TRANSFER", expected_date):
                        raise ValidationError("Transfer identity or date differs from the approved evidence.")
                if (sending.created_by_id != receiving.created_by_id or sending.amount_original <= 0
                        or receiving.amount_original <= 0 or sending.rate_to_bdt <= 0
                        or (sending.amount_original * sending.rate_to_bdt).quantize(Decimal("0.01")) != receiving.amount_original
                        or sending.amount_bdt != receiving.amount_original
                        or receiving.amount_cad != sending.amount_original):
                    raise ValidationError("Transfer currency legs do not match the reviewed evidence.")
                creates = list(AccountingEntryAudit.objects.using(using).filter(
                    entry_id__in=ids, action="CREATE").values("entry_id", "after_data"))
                if any(not any(a["entry_id"] == pk and (a["after_data"] or {}).get("transfer_ref") == expected_reference
                               for a in creates) for pk in ids):
                    raise ValidationError("Both original CREATE audits must corroborate the transfer reference.")
                existing = list(FinancialDisplayReference.objects.using(using).select_related("canonical_reference")
                                .filter(source_model="crm.accountingentry", source_object_id__in=ids))
                if existing:
                    roots = {_root(row).pk for row in existing}
                    root = _root(existing[0])
                    if (len(existing) != 2 or len(roots) != 1 or root.source_model != "crm.accountingentry"
                            or root.source_object_id != sending_id or root.reference_date != expected_date
                            or not root.reference.startswith(f"TRF-{expected_date.year:04d}-")):
                        raise ValidationError("Existing issued references conflict with the approved pair.")
                    return root
                if any(_explicit_parent(row) is not None for row in legs):
                    raise ValidationError("A typed financial source now exists; review its existing reference first.")
                root = _allocate_reference(sending, "TRF", expected_date, "ceo_approved_legacy_pair")
                bind_financial_sources(root, receiving)
                return root
        except (OperationalError, IntegrityError) as error:
            locked = isinstance(error, OperationalError) and ("locked" in str(error).lower() or "busy" in str(error).lower())
            if nested or attempt == 7 or not (locked or isinstance(error, IntegrityError)):
                raise
            time.sleep(.015 * (attempt + 1))


def ensure_financial_reference(source, *, canonical=None):
    """Assign once, in the caller's financial transaction or a metadata-only transaction.

    A date edited later never renumbers an issued reference. SQLite lock retries
    are limited to this metadata-only unit, never a financial service or POST.
    A failure inside a financial atomic block propagates so that it rolls back.
    """
    db = source._state.db or "default"
    nested = connections[db].in_atomic_block
    for attempt in range(8):
        try:
            with transaction.atomic(using=db):
                return _assign(source, canonical=canonical)
        except (OperationalError, IntegrityError) as error:
            locked = isinstance(error, OperationalError) and ("locked" in str(error).lower() or "busy" in str(error).lower())
            if nested or attempt == 7 or not (locked or isinstance(error, IntegrityError)):
                raise
            time.sleep(.015 * (attempt + 1))


def bind_financial_sources(canonical, *sources):
    if canonical is None:
        return
    for source in sources:
        if source is not None:
            ensure_financial_reference(source, canonical=canonical)


def bind_payment_reference(payment, *, operation=None):
    root = ensure_financial_reference(operation or payment)
    bind_financial_sources(root, payment, payment.accounting_entry if payment.accounting_entry_id else None)
    from crm.models import ReceivableEvent
    event = ReceivableEvent.objects.filter(legacy_invoice_payment_id=payment.pk).select_related("financial_journal").first()
    if event:
        bind_financial_sources(root, event, event.financial_journal)
    return root


def bind_operation_reference(operation, source=None, journal=None):
    root = ensure_financial_reference(operation)
    bind_financial_sources(root, source, journal)
    if source is not None and source._meta.model_name == "invoicepayment":
        bind_payment_reference(source, operation=operation)
    return root


def annotate_financial_reference(queryset, *, name="display_reference", source_model=None, source_key="pk"):
    """One SQL subquery; no write, ContentType lookup, extra roundtrip or N+1."""
    refs = FinancialDisplayReference.objects.filter(source_model=source_model or queryset.model._meta.label_lower,
        source_object_id=OuterRef(source_key)).annotate(resolved=Coalesce("reference", "canonical_reference__reference"))
    return queryset.annotate(**{name: Coalesce(Subquery(refs.values("resolved")[:1], output_field=CharField()), Value(""))})


def backfill_financial_references(*, dry_run=True):
    """Idempotent historical metadata only. No source model save/update/delete."""
    from crm.models import (FinanceOperation, InvoicePayment, ReceivableEvent, SupplierBill, PayableEvent,
        ExpenseRecord, PayrollBatch, ProductionCostRecord, MoneyTransfer, BDStaffMonth, AccountingEntry, JournalEntry)
    models = (FinanceOperation, InvoicePayment, ExpenseRecord, SupplierBill, PayrollBatch, PayableEvent,
              ReceivableEvent, ProductionCostRecord, MoneyTransfer, BDStaffMonth, AccountingEntry, JournalEntry)
    report = {"dry_run": dry_run, "original_records_written": 0, "models": {}}
    for model in models:
        counts = {"examined": 0, "already_assigned": 0, "eligible": 0, "unclassified": 0, "created": 0}
        qs = annotate_financial_reference(model.objects.all()).order_by("pk")
        for source in qs.iterator(chunk_size=200):
            counts["examined"] += 1
            if source.display_reference:
                counts["already_assigned"] += 1
                continue
            if dry_run:
                # Read-only eligibility follows explicit relationships, without
                # consuming a sequence or editing metadata/source records.
                cursor, seen = source, set()
                while cursor is not None:
                    key = (cursor._meta.label_lower, cursor.pk)
                    if key in seen:
                        raise ValidationError("A financial reference source cycle requires review.")
                    seen.add(key)
                    parent = _explicit_parent(cursor)
                    if parent is None:
                        break
                    cursor = parent
                eligible = cursor is not None and _spec(cursor)[0] in PREFIXES
            else:
                eligible = ensure_financial_reference(source) is not None
            counts["eligible" if eligible else "unclassified"] += 1
            if eligible and not dry_run:
                counts["created"] += 1
        report["models"][model._meta.label_lower] = counts
    return report
