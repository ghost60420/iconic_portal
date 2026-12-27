"""Customer GET batching retains existing summaries, access and history."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from crm.models import (
    AccountingEntry, Customer, CustomerEvent, CustomerNote, Invoice, InvoicePayment,
    Lead, LeadComment, Opportunity, ProductionOrder, ProductionStage, QuickCosting, Shipment,
)


@override_settings(OPENAI_API_KEY="", FINANCIAL_CORE_WRITES_ENABLED=False)
class CustomerDetailDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.ceo = users.objects.create_superuser("customer-display-ceo")
        cls.sales = users.objects.create_user("customer-display-sales")
        cls.finance = users.objects.create_user("customer-display-finance")
        cls.production = users.objects.create_user("customer-display-production")
        cls.restricted = users.objects.create_user(pk=16, username="customer-display-restricted")
        for user, role in ((cls.sales, "Sales"), (cls.finance, "Finance"), (cls.production, "Production"), (cls.restricted, "Assigned Production Only")):
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        cls.customer = Customer.objects.create(account_brand="Customer display training")
        cls.other = Customer.objects.create(account_brand="Unrelated account")
        cls.lead = Lead.objects.create(customer=cls.customer, account_brand="Training lead", assigned_to=cls.sales)
        cls.opportunity = Opportunity.objects.create(customer=cls.customer, lead=cls.lead, assigned_to=cls.sales, order_currency="BDT", order_value=Decimal("800"))
        cls.quick = QuickCosting.objects.create(opportunity=cls.opportunity, project_name="Approved local sewing fixture",
            pricing_type=QuickCosting.PRICING_CMT, currency="BDT", quantity=10, status=QuickCosting.STATUS_APPROVED,
            sewing_charge_per_piece_bdt=Decimal("20"), sewing_cost_per_piece_bdt=Decimal("12"),
            approved_by=cls.ceo, approved_at=timezone.now())
        cls.order = ProductionOrder.objects.create(customer=cls.customer, opportunity=cls.opportunity, lead=cls.lead,
            title="Training production", order_code="CUSTOMER-DISPLAY", actual_total_cost_bdt=Decimal("120"),
            order_type="sewing_charge", factory_location="bd", qty_total=10,
            sewing_charge_per_piece_bdt=Decimal("20"), sewing_cost_per_piece_bdt=Decimal("12"), source_quick_costing=cls.quick)
        cls.invoice = Invoice.objects.create(customer=cls.customer, invoice_number="CUSTOMER-DISPLAY-CAD",
            currency="CAD", total_amount=Decimal("100.25"), paid_amount=Decimal("30.10"), status="partial")
        Invoice.objects.create(customer=cls.customer, invoice_number="CUSTOMER-DISPLAY-USD", currency="USD", total_amount=Decimal("20.50"), paid_amount=Decimal("25.75"))
        Invoice.objects.create(customer=cls.customer, order=cls.order, quick_costing=cls.quick,
            invoice_number="CUSTOMER-DISPLAY-BDT", currency="BDT", total_amount=Decimal("200"), paid_amount=Decimal("10"), status="cancelled")
        InvoicePayment.objects.create(invoice=cls.invoice, amount=Decimal("30.10"), currency="CAD", payment_date=timezone.localdate())
        Shipment.objects.create(customer=cls.customer, order=cls.order, opportunity=cls.opportunity, tracking_number="TRAIN-SHIP", status="planned")
        CustomerNote.objects.create(customer=cls.customer, author="Training employee", content="Keep this original note.")
        CustomerEvent.objects.create(customer=cls.customer, event_type="lead_created", title="Recorded lead event")
        for main_type, status, amount in (("INCOME", "", "600"), ("TRANSFER", "", "9000"), ("INCOME", "CANCELLED", "7000")):
            AccountingEntry.objects.create(customer=cls.customer, date=timezone.localdate(), side="BD", direction="IN", currency="BDT",
                amount_original=Decimal(amount), rate_to_cad=Decimal("100"), rate_to_bdt=Decimal("1"), main_type=main_type, status=status)
        for currency, amount in (("cad", "10"), ("CAD", "-10")):
            AccountingEntry.objects.create(customer=cls.customer, date=timezone.localdate(), side="CA", direction="IN", currency=currency,
                amount_original=Decimal(amount), rate_to_cad=Decimal("1"), rate_to_bdt=Decimal("100"), main_type="INCOME")
        LeadComment.objects.create(customer=cls.customer, content="Existing shared customer instruction", author_user=cls.ceo)

    def setUp(self):
        self.url = reverse("customer_detail", args=[self.customer.pk])
        self.client.force_login(self.ceo)

    def measured(self, user=None, params=None):
        if user is not None:
            self.client.force_login(user)
        cache.clear()
        ContentType.objects.clear_cache()
        counts = []
        for temperature in ("cold", "warm"):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url, params or {})
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(queries), 8, temperature)
            counts.append(len(queries))
        return response, counts

    def test_existing_financial_summaries_and_record_values_match_unchanged_head_path(self):
        models = (Customer, Lead, Opportunity, ProductionOrder, ProductionStage, Invoice, InvoicePayment, AccountingEntry, CustomerNote, CustomerEvent)
        before = {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
        # HEAD deliberately retains the unchanged existing display path, giving
        # an independent comparison for the same saved data and calculations.
        baseline = self.client.head(self.url)
        response, _ = self.measured()
        for key in ("invoice_currency_rows", "revenue_currency_rows", "local_sewing_summary", "total_orders", "total_cost_bdt", "profit_estimate", "profit_margin", "last_activity", "customer_linked_records", "can_archive_customer", "can_view_internal_financials"):
            self.assertEqual(response.context[key], baseline.context[key], key)
        self.assertEqual(response.context["revenue_currency_rows"], [{"currency": "CAD", "amount": Decimal("0")}, {"currency": "BDT", "amount": Decimal("600")}])
        self.assertEqual(response.context["customer_counts"]["unpaid"], len(baseline.context["unpaid_invoices"]))
        for key in ("leads", "opportunities", "invoices", "payment_history", "production_active", "production_completed", "shipments", "notes_list", "events"):
            self.assertEqual([row.pk for row in response.context[key]], [row.pk for row in baseline.context[key]], key)
        self.assertEqual(response.context["opportunities"][0].profit_margin_pct, baseline.context["opportunities"][0].profit_margin_pct)
        self.assertContains(response, "Existing shared customer instruction")
        self.assertEqual(before, {model._meta.label: list(model.objects.order_by("pk").values()) for model in models})

    def test_all_five_roles_preserve_access_and_financial_visibility(self):
        for user, expected in ((self.ceo, 200), (self.sales, 200), (self.finance, 200), (self.production, 403), (self.restricted, 403)):
            self.client.force_login(user)
            baseline = self.client.head(self.url)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, expected, user.username)
            self.assertEqual(response.status_code, baseline.status_code)
            if expected == 200:
                self.assertEqual(response.context["can_view_internal_financials"], baseline.context["can_view_internal_financials"])
                self.assertEqual(response.context["can_archive_customer"], baseline.context["can_archive_customer"])
                self.measured(user)

    def test_histories_are_paged_without_losing_full_summary_totals_or_query_growth(self):
        _, before_counts = self.measured()
        for index in range(45):
            lead = Lead.objects.create(customer=self.customer, account_brand=f"Historical lead {index}", assigned_to=self.sales)
            Opportunity.objects.create(customer=self.customer, lead=lead, assigned_to=self.sales, stage="Negotiation")
            ProductionOrder.objects.create(customer=self.customer, title=f"Historical order {index}", order_code=f"CUSTOMER-HISTORY-{index}")
            invoice = Invoice.objects.create(customer=self.customer, invoice_number=f"CUSTOMER-HISTORY-{index}", currency="CAD", total_amount=Decimal("1.01"), paid_amount=Decimal("0.20"))
            InvoicePayment.objects.create(invoice=invoice, amount=Decimal("0.20"), currency="CAD")
            Shipment.objects.create(customer=self.customer, tracking_number=f"HISTORY-{index}")
            CustomerNote.objects.create(customer=self.customer, content=f"Historical note {index}")
            CustomerEvent.objects.create(customer=self.customer, event_type="lead_created", title=f"Historical event {index}")
        response, after_counts = self.measured()
        self.assertEqual(before_counts, after_counts)
        for key in ("leads", "opportunities", "invoices", "shipments", "payment_history", "notes_list", "events", "prod_orders"):
            self.assertEqual(len(response.context[key]), 20, key)
        baseline = self.client.head(self.url)
        self.assertEqual(response.context["invoice_currency_rows"], baseline.context["invoice_currency_rows"])
        self.assertEqual(response.context["last_activity"], baseline.context["last_activity"])
        self.assertEqual(response.context["customer_counts"]["opportunities"], len(baseline.context["opportunities"]))
        self.assertEqual(response.context["customer_counts"]["active"], len(baseline.context["active_opps"]))
        self.assertEqual(response.context["customer_counts"]["production_active"], len(baseline.context["production_active"]))
        first_ids = {row.pk for row in response.context["invoices"]}
        second, _ = self.measured(params={"invoices_page": "2"})
        self.assertFalse(first_ids.intersection(row.pk for row in second.context["invoices"]))
        self.assertTrue(second.context["customer_history_pages"]["invoices"]["previous_url"])
        self.assertTrue(second.context["customer_history_pages"]["invoices"]["next_url"])
        self.assertEqual(second.context["invoice_currency_rows"], response.context["invoice_currency_rows"])
        final, _ = self.measured(params={"invoices_page": "3"})
        self.assertEqual(len(final.context["invoices"]), 8)
        self.assertFalse(final.context["customer_history_pages"]["invoices"]["next_url"])

    def test_legacy_invalid_status_fallback_is_batched_and_unchanged(self):
        ProductionStage.objects.create(order=self.order, stage_key="sewing", status="in_progress")
        ProductionOrder.objects.filter(pk=self.order.pk).update(operational_status="")
        # The unchanged fallback gives a planned shipment precedence over sewing.
        baseline = self.client.head(self.url)
        response, before_counts = self.measured()
        self.assertEqual(response.context["production_active"][0].history_operational_status, baseline.context["production_active"][0].history_operational_status)
        for index in range(25):
            order = ProductionOrder.objects.create(customer=self.customer, title=f"Legacy order {index}", order_code=f"LEGACY-STATUS-{index}")
            ProductionStage.objects.create(order=order, stage_key="sewing", status="in_progress")
            ProductionOrder.objects.filter(pk=order.pk).update(operational_status="")
        response, after_counts = self.measured()
        self.assertEqual(before_counts, after_counts)
        self.assertEqual(response.context["customer_legacy_status_count"], 26)
        self.assertEqual(response.context["customer_counts"]["production_active"], 26)
        self.assertEqual(len(response.context["prod_orders"]), 20)

    def test_pagination_validation_and_existing_note_post(self):
        for value in ("bad", "0", "10001"):
            self.assertEqual(self.client.get(self.url, {"invoices_page": value}).status_code, 400)
        before = CustomerNote.objects.filter(customer=self.customer).count()
        response = self.client.post(self.url, {"action": "add_note", "note_content": "Existing note handler remains available"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CustomerNote.objects.filter(customer=self.customer).count(), before + 1)
        self.assertContains(self.client.get(self.url), "Existing note handler remains available")
