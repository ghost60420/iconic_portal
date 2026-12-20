"""Step 2C financial safety checks: synthetic instruments, never live mappings."""
from datetime import date
from decimal import Decimal

from django.db.models import Sum
from django.test import TestCase, override_settings
from django.urls import reverse

from crm.forms import InvoicePaymentForm
from crm.models import CashBankAccount, FinanceOperation, FinancialAccount, HistoricalExchangeRate, InvoicePayment, JournalEntry, JournalLine
from crm.services.finance_operations import FinanceOperationError, build_posting_preview, post_operation, review_operation, submit_operation
from crm.services.receivable_accounting import ReceivableAccountingError, invoice_outstanding, issue_invoice_to_financial_core, validate_customer_payment_account
from crm.tests import test_finance_operations as operations
from crm.tests import test_invoice_payment_live_fix as payments


def synthetic_asset(key):
    return FinancialAccount.objects.create(
        code=key, name=f"SYNTHETIC TEST ONLY {key}", system_key=key,
        account_type=FinancialAccount.TYPE_ASSET, normal_balance="DEBIT",
    )


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True)
class Step2CReceiptTests(TestCase):
    setUpTestData = classmethod(payments.InvoicePaymentLiveFixTests.setUpTestData.__func__)
    setUp = payments.InvoicePaymentLiveFixTests.setUp
    invoice = payments.InvoicePaymentLiveFixTests.invoice
    issued_invoice = payments.InvoicePaymentLiveFixTests.issued_invoice
    payment_data = payments.InvoicePaymentLiveFixTests.payment_data
    post_payment = payments.InvoicePaymentLiveFixTests.post_payment
    revenue_credit_total = payments.InvoicePaymentLiveFixTests.revenue_credit_total

    def bank_two(self):
        return CashBankAccount.objects.create(
            name="Synthetic separate Canadian bank", side="CA", currency="CAD", kind="BANK",
            gl_account=synthetic_asset("TEST_BANK_TWO"),
        )

    def test_two_separate_banks_partial_full_pending_and_statement(self):
        bank_two = self.bank_two()
        invoice = self.issued_invoice("STEP2C-TWO-BANKS", total="100")
        revenue = self.revenue_credit_total()
        original_invoice = self.issued_invoice("STEP2C-HISTORY", total="7")
        historical = list(type(invoice).objects.filter(pk=original_invoice.pk).values())
        revenue = self.revenue_credit_total()
        url = reverse("invoice_payment_add", args=[invoice.pk])
        for bank, amount, outstanding in ((self.ca_bank, "40", "60"), (bank_two, "60", "0")):
            data = self.payment_data(invoice, amount, account=bank, reference=f"STEP2C-{bank.pk}")
            before = InvoicePayment.objects.filter(invoice=invoice).count()
            self.assertEqual(self.client.post(url, data).status_code, 302)
            invoice.refresh_from_db()
            self.assertEqual(InvoicePayment.objects.filter(invoice=invoice).count(), before)
            operation = FinanceOperation.objects.filter(invoice=invoice).latest("pk")
            self.assertEqual(operation.state, FinanceOperation.STATE_PENDING)
            review_operation(operation, actor=self.ceo, action="APPROVE", notes="Synthetic bank evidence", confirm_self_approval=True)
            invoice.refresh_from_db()
            self.assertEqual(invoice_outstanding(invoice), Decimal(outstanding))
            self.assertEqual(invoice.balance, Decimal(outstanding))
            counts = (InvoicePayment.objects.count(), JournalEntry.objects.count())
            self.client.post(url, data)
            with self.assertRaises(FinanceOperationError):
                review_operation(operation, actor=self.ceo, action="APPROVE", notes="Replay", confirm_self_approval=True)
            self.assertEqual((InvoicePayment.objects.count(), JournalEntry.objects.count()), counts)
        for bank, amount in ((self.ca_bank, "40"), (bank_two, "60")):
            self.assertEqual(JournalLine.objects.filter(account=bank.gl_account).aggregate(total=Sum("native_debit"))["total"], Decimal(amount))
        self.assertEqual(self.revenue_credit_total(), revenue)
        self.assertEqual(list(type(invoice).objects.filter(pk=original_invoice.pk).values()), historical)
        response = self.client.get(reverse("customer_detail", args=[self.customer.pk]))
        self.assertEqual(response.status_code, 200)
        rows = response.context["invoice_currency_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["currency"], "CAD")
        self.assertEqual(rows[0]["paid"], Decimal("100"))
        self.assertEqual(rows[0]["outstanding"], Decimal("7"))
        for journal in JournalEntry.objects.prefetch_related("lines"):
            for currency in ("native", "cad", "bdt"):
                self.assertEqual(sum(getattr(line, f"{currency}_debit") for line in journal.lines.all()), sum(getattr(line, f"{currency}_credit") for line in journal.lines.all()))

    def test_all_approved_methods_and_three_currencies_post_separately(self):
        for target, rate in (("CAD", "1.4"), ("BDT", "140")):
            HistoricalExchangeRate.objects.create(rate_date=date(2026, 8, 31), source_currency="USD", target_currency=target, rate=rate, source_name="Synthetic approved test rate", evidence_reference="TEST-ONLY", is_approved=True)
        bd_cash = CashBankAccount.objects.create(name="Synthetic BD cash", kind="CASH", side="BD", currency="BDT", gl_account=synthetic_asset("TEST_BD_CASH"))
        usd_bank = CashBankAccount.objects.create(name="Synthetic USD bank", kind="BANK", side="CA", currency="USD", gl_account=synthetic_asset("TEST_USD_BANK"))
        cases = (("e_transfer", self.ca_bank), ("bank_transfer", self.ca_bank), ("cash", self.cash), ("paypal", self.paypal), ("bank_transfer", self.bd_bank), ("cash", bd_cash), ("bank_transfer", usd_bank))
        for index, (method, account) in enumerate(cases):
            with self.subTest(method=method, currency=account.currency):
                invoice = self.invoice(f"STEP2C-METHOD-{index}", total="10", status="sent", side=account.side, currency=account.currency)
                # Explicit synthetic rates are test evidence, never proposed live rates.
                rates = {"CAD": ("1", "100"), "BDT": ("0.01", "1"), "USD": ("1.4", "140")}[account.currency]
                issue_invoice_to_financial_core(invoice, actor=self.ceo, rate_to_cad=Decimal(rates[0]), rate_to_bdt=Decimal(rates[1]))
                data = self.payment_data(invoice, "10", method=method, account=account, reference=f"BANK-RECEIPT-{index}")
                data.update(rate_to_cad=rates[0], rate_to_bdt=rates[1])
                response = self.client.post(reverse("invoice_payment_add", args=[invoice.pk]), data)
                self.assertEqual(response.status_code, 302, response.context["payment_form"].errors.as_json() if response.status_code == 200 else "")
                operation = FinanceOperation.objects.get(invoice=invoice)
                review_operation(operation, actor=self.ceo, action="APPROVE", notes="Synthetic rates verified", confirm_self_approval=True)
                invoice.refresh_from_db()
                self.assertEqual(invoice.balance, Decimal("0"))
                self.assertEqual(invoice_outstanding(invoice), Decimal("0"))
        response = self.client.get(reverse("customer_detail", args=[self.customer.pk]))
        rows = {row["currency"]: row for row in response.context["invoice_currency_rows"]}
        self.assertEqual(set(rows), {"CAD", "USD", "BDT"})
        self.assertEqual({currency: row["paid"] for currency, row in rows.items()}, {"CAD": Decimal("40"), "BDT": Decimal("20"), "USD": Decimal("10")})

    def test_taptap_is_not_customer_revenue_even_with_asset_mapping(self):
        taptap = CashBankAccount.objects.create(name="Taptap", kind="BANK", side="CA", currency="CAD", gl_account=synthetic_asset("TEST_TAPTAP"))
        with self.assertRaisesRegex(ReceivableAccountingError, "factory-funding"):
            validate_customer_payment_account(payment_account=taptap, side="CA", currency="CAD", payment_method="bank_transfer")
        invoice = self.issued_invoice("STEP2C-TAPTAP", total="10")
        form = InvoicePaymentForm(invoice=invoice)
        self.assertNotIn(taptap, form.fields["payment_account"].queryset)
        self.assertNotIn(self.invalid_expense_account, form.fields["payment_account"].queryset)
        data = self.payment_data(invoice, "10", account=taptap, method="bank_transfer")
        self.assertEqual(self.client.post(reverse("invoice_payment_add", args=[invoice.pk]), data).status_code, 200)
        self.assertFalse(FinanceOperation.objects.filter(invoice=invoice).exists())

    def test_unmapped_instruments_and_unapproved_method_country_are_unavailable(self):
        account = self.bank_two()
        account.gl_account.system_key = ""
        account.gl_account.save(update_fields=["system_key"])
        invoice = self.invoice("STEP2C-UNMAPPED", total="10")
        self.assertNotIn(account, InvoicePaymentForm(invoice=invoice).fields["payment_account"].queryset)
        bd_invoice = self.invoice("STEP2C-BD-METHOD", total="10", side="BD", currency="BDT")
        choices = dict(InvoicePaymentForm(invoice=bd_invoice).fields["payment_method"].choices)
        self.assertEqual(set(choices), {"bank_transfer"})
        with self.assertRaisesRegex(ReceivableAccountingError, "not approved"):
            validate_customer_payment_account(payment_account=self.bd_bank, side="BD", currency="BDT", payment_method="e_transfer")


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True)
class Step2CTransferTests(TestCase):
    setUpTestData = classmethod(operations.FinanceOperationsTests.setUpTestData.__func__)
    transfer_form = operations.FinanceOperationsTests.transfer_form
    operation = operations.FinanceOperationsTests.operation
    evidence = operations.FinanceOperationsTests.evidence
    approve = operations.FinanceOperationsTests.approve

    def test_taptap_wrong_direction_or_purpose_rejected_at_form_and_service(self):
        form = self.transfer_form(direction=operations.TRANSFER_TYPE_BD_TO_CA, source=self.bd_bank, destination=self.bank, amount_sent="1000", amount_received="10")
        form.data["transfer_service"] = "TAPTAP_SEND"
        self.assertFalse(form.is_valid())
        self.assertIn("transfer_service", form.errors)
        form = self.transfer_form(direction=operations.TRANSFER_TYPE_CA_TO_BD, source=self.bank, destination=self.bd_bank, amount_sent="10", amount_received="880")
        form.data["business_purpose"] = "OTHER"
        self.assertFalse(form.is_valid())
        self.assertIn("transfer_service", form.errors)
        operation = FinanceOperation(operation_type=FinanceOperation.TYPE_ACCOUNT_TRANSFER, side="BD", currency="BDT", total_amount=1000, from_account=self.bd_bank, to_account=self.bank, details={"transfer_service": "TAPTAP_SEND", "purpose_code": "FACTORY_FUNDING"})
        with self.assertRaisesRegex(FinanceOperationError, "Canada-to-Bangladesh"):
            build_posting_preview(operation)

    def test_transfer_rejects_expense_mappings_and_source_currency_mismatch(self):
        form = self.transfer_form(direction=operations.TRANSFER_TYPE_CA_TO_BD, source=self.bank, destination=self.bd_bank, amount_sent="10", amount_received="880")
        self.assertTrue(form.is_valid(), form.errors.as_json())
        operation = form.build_operation()
        operation.from_account.gl_account.account_type = FinancialAccount.TYPE_OPERATING_EXPENSE
        with self.assertRaisesRegex(FinanceOperationError, "asset GL"):
            build_posting_preview(operation)
        operation.from_account.gl_account.refresh_from_db()
        operation.currency = "USD"
        with self.assertRaisesRegex(FinanceOperationError, "source country and currency"):
            build_posting_preview(operation)
        self.bank.gl_account.system_key = ""
        self.bank.gl_account.save(update_fields=["system_key"])
        unavailable = self.transfer_form(direction=operations.TRANSFER_TYPE_CA_TO_BD, source=self.bank, destination=self.bd_bank, amount_sent="10", amount_received="880")
        self.assertFalse(unavailable.is_valid())
        self.assertIn("from_account", unavailable.errors)

    def test_both_separate_canadian_banks_can_pay_existing_expenses(self):
        second = CashBankAccount.objects.create(name="Synthetic expense bank two", side="CA", currency="CAD", kind="BANK", gl_account=synthetic_asset("TEST_EXP_BANK2"))
        for bank in (self.bank, second):
            operation = self.operation(FinanceOperation.TYPE_COMPANY_EXPENSE, "10", amount_before_tax=Decimal("10"), from_account=bank, expense_category=self.office_rent, details={"payment_status": "PAID"})
            posted = post_operation(self.approve(operation), actor=self.approver)
            self.assertEqual(posted.state, FinanceOperation.STATE_POSTED)
            self.assertEqual(JournalLine.objects.filter(journal=posted.primary_journal, account=bank.gl_account).get().native_credit, Decimal("10"))
