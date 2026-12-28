"""Isolated display-reference gates. No test writes to the live database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from crm.models import (
    AccountingEntry, BDStaff, BDStaffMonth, Customer, ExpenseCategory, ExpenseRecord,
    FinanceOperation, FinancialAccount, FinancialAuditEvent, FinancialDisplayReference,
    FinancialReferenceSequence, Invoice, InvoicePayment, JournalEntry, MoneyTransfer,
    PayableEvent, PayrollBatch, ReceivableEvent, Supplier, SupplierBill,
)
from crm.services.financial_references import (
    annotate_financial_reference, backfill_financial_references, bind_operation_reference,
    bind_payment_reference, ensure_financial_reference,
)


class ReferenceFixtures:
    def operation(self, number="ORIGINAL-FOP", kind="CUSTOMER_PAYMENT", day=date(2027, 1, 3), **extra):
        values = dict(operation_number=number, operation_type=kind, transaction_date=day,
            side="CA", currency="CAD", total_amount=Decimal("10"), amount_before_tax=Decimal("10"),
            rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("100"), amount_cad=Decimal("10"),
            amount_bdt=Decimal("1000"), reference="ORIGINAL-BANK-REFERENCE")
        values.update(extra)
        return FinanceOperation.objects.create(**values)

    def accounting(self, description="Original entry", day=date(2022, 6, 4)):
        return AccountingEntry.objects.create(date=day, side="CA", direction="IN", main_type="INCOME",
            currency="CAD", amount_original=Decimal("10"), rate_to_cad=Decimal("1"),
            rate_to_bdt=Decimal("100"), description=description)

    def customer_payment(self, suffix="A", *, entry=None, day=date(2022, 6, 4)):
        customer = Customer.objects.create(customer_code="REF-CUST-" + suffix, account_brand="Isolated customer")
        invoice = Invoice.objects.create(customer=customer, invoice_number="ORIGINAL-INV-" + suffix,
            invoice_date=day, issue_date=day, due_date=day, currency="CAD", total_amount=Decimal("50"))
        payment = InvoicePayment.objects.create(invoice=invoice, payment_date=day, amount=Decimal("10"),
            currency="CAD", side="CA", rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("100"),
            accounting_entry=entry, notes="Original receipt note")
        return invoice, payment

    def journal(self, key="ORIGINAL-JOURNAL", day=date(2022, 6, 4)):
        return JournalEntry.objects.create(journal_date=day, reference=key, source_key=key,
            description="Original journal", side="CA", currency="CAD", rate_to_cad=Decimal("1"),
            rate_to_bdt=Decimal("100"))

    def receipt(self, payment, entry=None, journal=None, key="ORIGINAL-RECEIPT"):
        return ReceivableEvent.objects.create(customer=payment.invoice.customer, source_invoice=payment.invoice,
            legacy_invoice_payment=payment, accounting_entry=entry, financial_journal=journal,
            kind=ReceivableEvent.KIND_CASH_RECEIPT, state=ReceivableEvent.STATE_DRAFT,
            event_date=payment.payment_date, effective_date=payment.payment_date, native_amount=Decimal("10"),
            currency="CAD", rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("100"),
            amount_cad=Decimal("10"), amount_bdt=Decimal("1000"), idempotency_key=key,
            external_reference="ORIGINAL-RECEIPT-REFERENCE")

    def source_snapshot(self):
        models = (FinanceOperation, Invoice, InvoicePayment, ReceivableEvent, AccountingEntry, SupplierBill,
                  ExpenseRecord, PayrollBatch, PayableEvent, MoneyTransfer, BDStaffMonth, JournalEntry,
                  FinancialAuditEvent)
        return {m._meta.label_lower: list(m.objects.order_by("pk").values()) for m in models}


class FinancialReferenceTests(ReferenceFixtures, TestCase):
    def test_all_eight_prefixes_sequential_unique_and_original_numbers_unchanged(self):
        families = {"PAY": "CUSTOMER_PAYMENT", "EXP": "COMPANY_EXPENSE", "BILL": "SUPPLIER_BILL",
                    "SP": "SUPPLIER_PAYMENT", "BNK": "BANK_DEPOSIT", "TRF": "ACCOUNT_TRANSFER",
                    "SAL": "PAYROLL", "OWN": "OWNER_INVESTMENT"}
        issued = []
        for prefix, kind in families.items():
            for number in (1, 2):
                original = f"LEGACY-{prefix}-{number}"
                op = self.operation(original, kind)
                before = FinanceOperation.objects.filter(pk=op.pk).values().get()
                ref = ensure_financial_reference(op)
                issued.append(ref.reference)
                self.assertEqual(ref.reference, f"{prefix}-2027-{number:05d}")
                self.assertEqual(ensure_financial_reference(op).pk, ref.pk)
                self.assertEqual(FinanceOperation.objects.filter(pk=op.pk).values().get(), before)
        self.assertEqual(len(set(issued)), 16)
        self.assertEqual(FinancialReferenceSequence.objects.count(), 8)

    def test_date_year_is_transaction_year_and_freezes_when_draft_date_changes(self):
        op = self.operation(day=date(2021, 12, 31))
        ref = ensure_financial_reference(op)
        self.assertEqual(ref.reference, "PAY-2021-00001")
        op.transaction_date = date(2027, 1, 1)
        op.save(update_fields=["transaction_date"])
        self.assertEqual(ensure_financial_reference(op).reference, "PAY-2021-00001")
        self.assertEqual(ensure_financial_reference(op).reference_date, date(2021, 12, 31))
        later = ensure_financial_reference(self.operation("LATER", day=date(2027, 1, 1)))
        self.assertEqual(later.reference, "PAY-2027-00001")

    def test_missing_date_and_unsaved_source_do_not_consume_numbers(self):
        unsaved = FinanceOperation(operation_type="CUSTOMER_PAYMENT", transaction_date=date(2027, 1, 1))
        with self.assertRaises(ValidationError):
            ensure_financial_reference(unsaved)
        op = self.operation()
        op.transaction_date = None  # Invalid in-memory input, never saved to the source record.
        with self.assertRaises(ValidationError):
            ensure_financial_reference(op)
        self.assertFalse(FinancialDisplayReference.objects.exists())
        self.assertFalse(FinancialReferenceSequence.objects.exists())
        op.refresh_from_db()
        self.assertEqual(op.transaction_date, date(2027, 1, 3))

    def test_deleted_draft_reference_is_retained_and_never_reused(self):
        op = self.operation()
        ref = ensure_financial_reference(op)
        source_pk = op.pk
        op.delete()
        self.assertTrue(FinancialDisplayReference.objects.filter(source_object_id=source_pk,
            source_model="crm.financeoperation", reference=ref.reference).exists())
        next_ref = ensure_financial_reference(self.operation("NEXT"))
        self.assertEqual(next_ref.reference, "PAY-2027-00002")
        with self.assertRaises(ValidationError):
            ref.delete()
        with self.assertRaises(ValidationError):
            FinancialReferenceSequence.objects.get(prefix="PAY", year=2027).delete()

    def test_issued_reference_aliases_and_constraints_are_immutable(self):
        op = self.operation()
        canonical = ensure_financial_reference(op)
        invoice, payment = self.customer_payment()
        bind_payment_reference(payment, operation=op)
        alias = FinancialDisplayReference.objects.get(source_model="crm.invoicepayment", source_object_id=payment.pk)
        other = ensure_financial_reference(self.operation("OTHER"))
        with self.assertRaises(ValidationError):
            ensure_financial_reference(payment, canonical=other)
        alias.canonical_reference = other
        with self.assertRaises(ValidationError):
            alias.save()
        canonical.reference = "PAY-2027-99999"
        with self.assertRaises(ValidationError):
            canonical.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            FinancialDisplayReference.objects.create(source_model="crm.invoice", source_object_id=invoice.pk,
                reference_date=date(2027, 1, 1), date_basis="invalid")
        with self.assertRaises(IntegrityError), transaction.atomic():
            FinancialDisplayReference.objects.create(source_model="crm.invoice", source_object_id=invoice.pk,
                reference="PAY-2027-00001", reference_date=date(2027, 1, 1), date_basis="duplicate")

    def test_one_payment_has_one_reference_across_explicit_operation_receipt_and_ledger_links(self):
        entry = self.accounting()
        invoice, payment = self.customer_payment(entry=entry)
        journal = self.journal()
        receipt = self.receipt(payment, entry, journal)
        op = self.operation(source_content_type=ContentType.objects.get_for_model(InvoicePayment),
                            source_object_id=payment.pk, invoice=invoice, customer=invoice.customer)
        before = self.source_snapshot()
        canonical = bind_operation_reference(op, payment, journal)
        for source in (payment, receipt, entry, journal):
            self.assertEqual(ensure_financial_reference(source).pk, canonical.pk)
        self.assertEqual(FinancialDisplayReference.objects.filter(reference__startswith="PAY-").count(), 1)
        self.assertEqual(self.source_snapshot(), before)
        self.assertEqual(invoice.invoice_number, "ORIGINAL-INV-A")

    def test_standalone_historical_receipt_and_equal_unrelated_payment_are_not_merged(self):
        entry = self.accounting()
        invoice, payment = self.customer_payment("A", entry=entry)
        receipt = self.receipt(payment, entry)
        _, separate = self.customer_payment("B")
        canonical = ensure_financial_reference(payment)
        self.assertEqual(ensure_financial_reference(receipt).pk, canonical.pk)
        self.assertEqual(ensure_financial_reference(entry).pk, canonical.pk)
        other = ensure_financial_reference(separate)
        self.assertNotEqual(other.pk, canonical.pk)
        self.assertEqual((canonical.reference, other.reference), ("PAY-2022-00001", "PAY-2022-00002"))
        self.assertEqual(invoice.invoice_number, "ORIGINAL-INV-A")

    def test_standalone_typed_bill_expense_supplier_payment_and_payroll_dates(self):
        account = FinancialAccount.objects.create(code="REFEXP", name="Expense fixture",
            account_type="OPERATING_EXPENSE", normal_balance="DEBIT")
        supplier = Supplier.objects.create(code="REFSUP", name="Supplier fixture", side="CA", default_currency="CAD")
        amounts = dict(currency="CAD", amount_before_tax=Decimal("10"), total_amount=Decimal("10"),
            rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("100"), amount_cad=Decimal("10"), amount_bdt=Decimal("1000"))
        bill = SupplierBill.objects.create(supplier=supplier, bill_number="ORIGINAL-SUPPLIER-NUMBER",
            bill_date=date(2020, 12, 31), due_date=date(2021, 1, 15), remaining_amount=Decimal("10"),
            expense_account=account, side="CA", **amounts)
        category = ExpenseCategory.objects.create(code="REFCAT", name="Expense fixture", default_account=account)
        expense = ExpenseRecord.objects.create(expense_number="ORIGINAL-EXPENSE", expense_date=date(2021, 2, 1),
            category=category, description="Original expense", side="CA", **amounts)
        payroll = PayrollBatch.objects.create(reference="ORIGINAL-PAYROLL", period_start=date(2021, 12, 1),
            period_end=date(2021, 12, 31), payment_date=date(2022, 1, 3), side="CA", currency="CAD")
        event = PayableEvent.objects.create(supplier=supplier, kind="PAYMENT", event_date=date(2022, 1, 4),
            currency="CAD", native_amount=Decimal("10"), rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("100"),
            amount_cad=Decimal("10"), amount_bdt=Decimal("1000"), reference="ORIGINAL-SUPPLIER-PAYMENT",
            source_key="ORIGINAL-SP-KEY", journal=self.journal("ORIGINAL-SP-JOURNAL"))
        before = self.source_snapshot()
        for source, expected in ((bill, "BILL-2020-00001"), (expense, "EXP-2021-00001"),
                                 (payroll, "SAL-2021-00001"), (event, "SP-2022-00001")):
            self.assertEqual(ensure_financial_reference(source).reference, expected)
        self.assertEqual(self.source_snapshot(), before)

    def test_legacy_transfer_and_staff_period_use_existing_recorded_dates(self):
        entry = self.accounting(day=date(2019, 8, 9))
        transfer = MoneyTransfer.objects.create(amount_cad=Decimal("10"), amount_bdt=Decimal("1000"),
            receiver_name="Isolated receiver", sent_method="bank", bd_entry=entry)
        ref = ensure_financial_reference(transfer)
        self.assertEqual(ref.reference, "TRF-2019-00001")
        self.assertEqual(ref.date_basis, "linked_accounting_date")
        self.assertEqual(ensure_financial_reference(entry).pk, ref.pk)
        staff = BDStaff.objects.create(name="Isolated employee", role="Fixture")
        salary = BDStaffMonth.objects.create(staff=staff, year=2020, month=12)
        self.assertEqual(ensure_financial_reference(salary).reference, "SAL-2020-00001")

    def test_exact_transfer_journal_protocol_has_one_reference_and_no_text_matching(self):
        outgoing = self.journal("COMPANY-TRANSFER:ORIGINAL:OUT", day=date(2023, 1, 2))
        incoming = self.journal("COMPANY-TRANSFER:ORIGINAL:IN", day=date(2023, 1, 2))
        fx = self.journal("COMPANY-TRANSFER:ORIGINAL:FX", day=date(2023, 1, 2))
        unrelated = self.journal("MANUAL-UNRELATED", day=date(2023, 1, 2))
        ref = ensure_financial_reference(outgoing)
        self.assertEqual(ref.reference, "TRF-2023-00001")
        self.assertEqual(ensure_financial_reference(incoming).pk, ref.pk)
        self.assertEqual(ensure_financial_reference(fx).pk, ref.pk)
        self.assertIsNone(ensure_financial_reference(unrelated))

    def test_backfill_dry_run_is_read_only_and_apply_is_metadata_only_and_idempotent(self):
        entry = self.accounting()
        invoice, payment = self.customer_payment(entry=entry)
        self.receipt(payment, entry)
        self.operation(source_content_type=ContentType.objects.get_for_model(InvoicePayment), source_object_id=payment.pk)
        self.accounting("Unclassified historical entry")
        before = self.source_snapshot()
        dry = backfill_financial_references(dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(FinancialDisplayReference.objects.exists())
        self.assertFalse(FinancialReferenceSequence.objects.exists())
        self.assertEqual(self.source_snapshot(), before)
        report = backfill_financial_references(dry_run=False)
        self.assertEqual(report["original_records_written"], 0)
        self.assertGreater(report["models"]["crm.accountingentry"]["unclassified"], 0)
        self.assertEqual(self.source_snapshot(), before)
        metadata = list(FinancialDisplayReference.objects.order_by("pk").values())
        counters = list(FinancialReferenceSequence.objects.order_by("pk").values())
        backfill_financial_references(dry_run=False)
        self.assertEqual(list(FinancialDisplayReference.objects.order_by("pk").values()), metadata)
        self.assertEqual(list(FinancialReferenceSequence.objects.order_by("pk").values()), counters)
        self.assertEqual(self.source_snapshot(), before)

    def test_read_annotation_and_search_stay_one_query_with_record_growth(self):
        op = self.operation()
        ref = ensure_financial_reference(op)
        for size in (1, 25):
            if size > 1:
                for n in range(2, size + 1):
                    ensure_financial_reference(self.operation("GROWTH-" + str(n)))
            with self.assertNumQueries(1):
                rows = list(annotate_financial_reference(FinanceOperation.objects.all()).order_by("pk"))
                self.assertEqual(len(rows), size)
                self.assertTrue(all(row.display_reference.startswith("PAY-2027-") for row in rows))
            with self.assertNumQueries(1):
                found = list(annotate_financial_reference(FinanceOperation.objects.filter(pk=op.pk)).filter(
                    display_reference__icontains=ref.reference))
                self.assertEqual([row.pk for row in found], [op.pk])
        self.assertEqual(FinancialDisplayReference.objects.count(), 25)

    def test_reference_creation_rolls_back_with_existing_financial_transaction(self):
        with self.assertRaisesRegex(RuntimeError, "fixture rollback"):
            with transaction.atomic():
                op = self.operation()
                ensure_financial_reference(op)
                raise RuntimeError("fixture rollback")
        self.assertFalse(FinanceOperation.objects.exists())
        self.assertFalse(FinancialDisplayReference.objects.exists())
        self.assertFalse(FinancialReferenceSequence.objects.exists())


class FinancialReferenceSQLiteConcurrencyTests(ReferenceFixtures, TransactionTestCase):
    """Run with the existing file-backed isolated SQLite test runner."""
    def _allocate_together(self, sources):
        self.assertEqual(connection.vendor, "sqlite", "This gate must exercise the deployed SQLite backend")
        barrier = Barrier(len(sources))
        def allocate(source):
            close_old_connections()
            try:
                barrier.wait(timeout=15)
                return ensure_financial_reference(source).reference
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            return list(pool.map(allocate, sources))

    def test_simultaneous_first_allocations_are_unique_and_sequential(self):
        sources = [self.operation("THREAD-" + str(n)) for n in range(6)]
        refs = self._allocate_together(sources)
        self.assertEqual(set(refs), {f"PAY-2027-{n:05d}" for n in range(1, 7)})
        self.assertEqual(FinancialReferenceSequence.objects.get(prefix="PAY", year=2027).last_value, 6)
        self.assertEqual(FinancialDisplayReference.objects.count(), 6)

    def test_simultaneous_repeat_requests_for_same_source_are_idempotent(self):
        source = self.operation("SHARED-THREAD-SOURCE")
        refs = self._allocate_together([source] * 6)
        self.assertEqual(set(refs), {"PAY-2027-00001"})
        self.assertEqual(FinancialDisplayReference.objects.count(), 1)
        self.assertEqual(FinancialReferenceSequence.objects.get(prefix="PAY", year=2027).last_value, 1)
