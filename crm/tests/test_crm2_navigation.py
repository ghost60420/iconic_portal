"""Step 2 scoped navigation and issuance failure regression on isolated data."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import Customer, FinanceOperation, FinancialPeriod, Invoice, JournalEntry, Lead, Opportunity
from crm.services.financial_journal import resolve_open_financial_period
from crm.services.restricted_production import RESTRICTED_PRODUCTION_GROUP
from crm.tests import test_quotation_invoice_form


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True)
class CRM2NavigationTests(TestCase):
    setUpTestData = classmethod(test_quotation_invoice_form.QuotationInvoiceFormTests.setUpTestData.__func__)
    actor = test_quotation_invoice_form.QuotationInvoiceFormTests.actor
    quick = test_quotation_invoice_form.QuotationInvoiceFormTests.quick

    def invoice_for(self, sales):
        source = self.quick(sales)
        return Invoice.objects.create(
            quick_costing=source, opportunity=source.opportunity, customer=self.customer,
            invoice_number="INV-CRM2-OWN", currency="CAD", invoice_region="CA",
            subtotal=100, total_amount=100,
        )

    def test_payment_menu_reaches_only_sales_owned_invoices(self):
        sales = self.actor("Sales")
        own = self.invoice_for(sales)
        private_customer = Customer.objects.create(account_brand="CONFIDENTIAL OTHER BUYER")
        other = Invoice.objects.create(
            customer=private_customer, opportunity=Opportunity.objects.create(assigned_to=self.ceo),
            invoice_number="INV-CRM2-PRIVATE", currency="CAD", invoice_region="CA", total_amount=999,
        )
        before_flags = dict(type(sales.access).objects.filter(user=sales).values().get())
        self.client.force_login(sales)
        entry = reverse("finance_operation_create", args=["customer-payment"])
        target = self.client.get(entry + "?side=CA")
        self.assertRedirects(target, reverse("invoice_list") + "?side=CA", fetch_redirect_response=False)
        response = self.client.get(target["Location"])
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["invoice_payment_selection"])
        self.assertContains(response, own.invoice_number)
        self.assertNotContains(response, other.invoice_number)
        self.assertNotContains(response, private_customer.account_brand)
        self.assertNotContains(response, "Add invoice")
        self.assertNotContains(response, "Bangladesh received")
        self.assertContains(response, reverse("invoice_payment_add", args=[own.pk]))
        self.assertEqual(dict(type(sales.access).objects.filter(user=sales).values().get()), before_flags)
        self.assertEqual(self.client.get(reverse("invoice_view", args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("invoice_payment_add", args=[other.pk])).status_code, 403)
        for query in (f"?q={other.invoice_number}", f"?customer={private_customer.pk}"):
            filtered = self.client.get(reverse("invoice_list") + query)
            self.assertNotIn(other.pk, [invoice.pk for invoice in filtered.context["invoices"]])
            self.assertNotContains(filtered, private_customer.account_brand)

    def test_direct_payment_navigation_reuses_existing_scoped_endpoint_and_legacy_region(self):
        sales = self.actor("Sales")
        invoice = self.invoice_for(sales)
        Invoice.objects.filter(pk=invoice.pk).update(invoice_region="")
        self.client.force_login(sales)
        entry = reverse("finance_operation_create", args=["customer-payment"])
        response = self.client.get(f"{entry}?side=CA&invoice={invoice.pk}")
        self.assertRedirects(response, reverse("invoice_payment_add", args=[invoice.pk]), fetch_redirect_response=False)
        self.assertEqual(self.client.get(response["Location"]).status_code, 200)
        self.assertEqual(self.client.get(f"{entry}?side=BD&invoice={invoice.pk}").status_code, 403)

    def test_finance_and_ceo_retain_existing_list_and_verification_boundaries(self):
        for user in (self.ceo, self.actor("Finance")):
            self.client.force_login(user)
            response = self.client.get(reverse("invoice_list"))
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.context.get("invoice_payment_selection", False))
            self.assertContains(response, "Add invoice")
        sales = self.actor("Sales")
        self.client.force_login(sales)
        self.assertIn(self.client.get(reverse("finance_approval_center")).status_code, (403, 404))
        production = self.actor("Production")
        self.client.force_login(production)
        self.assertEqual(self.client.get(reverse("invoice_list")).status_code, 403)

    def test_tarango_cannot_use_invoice_or_payment_selection_routes(self):
        user = type(self.ceo).objects.create_user("Tarango", pk=16)
        user.groups.add(Group.objects.get_or_create(name=RESTRICTED_PRODUCTION_GROUP)[0])
        self.client.force_login(user)
        for url in (reverse("invoice_list"), reverse("invoice_add"), reverse("finance_operation_create", args=["customer-payment"])):
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_opportunity_invoice_action_uses_owned_approved_source_then_existing_invoice(self):
        sales = self.actor("Sales")
        source = self.quick(sales)
        self.client.force_login(sales)
        url = reverse("opportunity_detail", args=[source.opportunity_id])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["invoice_action_label"], "Create invoice")
        self.assertEqual(response.context["invoice_action_url"], f"{reverse('invoice_add')}?quick_quotation_id={source.pk}")
        invoice = Invoice.objects.create(
            quick_costing=source, opportunity=source.opportunity, customer=self.customer,
            invoice_number="INV-CRM2-EXISTING", currency="CAD", invoice_region="CA", total_amount=100,
        )
        response = self.client.get(url)
        self.assertEqual(response.context["invoice_action_label"], "Open invoice")
        self.assertEqual(response.context["invoice_action_url"], reverse("invoice_view", args=[invoice.pk]))
        self.assertEqual(Invoice.objects.filter(quick_costing=source).count(), 1)

    def test_unapproved_sources_and_non_invoice_roles_have_no_invoice_action(self):
        sales = self.actor("Sales")
        source = self.quick(sales)
        source.status = "draft"
        source.approved_at = None
        source.save(update_fields=["status", "approved_at"])
        self.client.force_login(sales)
        url = reverse("opportunity_detail", args=[source.opportunity_id])
        self.assertFalse(self.client.get(url).context["invoice_action_url"])
        manager = self.actor("Manager")
        self.client.force_login(manager)
        self.assertFalse(self.client.get(url).context["invoice_action_url"])

    def test_failed_issuance_shows_configuration_error_and_rolls_back(self):
        invoice = Invoice.objects.create(
            customer=self.customer, invoice_number="INV-CRM2-DECEMBER", currency="CAD", invoice_region="CA",
            issue_date=date(2026, 12, 19), subtotal=100, total_amount=100,
        )
        before_journals = JournalEntry.objects.count()
        self.client.force_login(self.ceo)
        response = self.client.post(reverse("invoice_approve", args=[invoice.pk]))
        self.assertRedirects(response, reverse("invoice_view", args=[invoice.pk]), fetch_redirect_response=False)
        self.assertTrue(any("Invoice was not issued" in str(item) for item in get_messages(response.wsgi_request)))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "draft")
        self.assertEqual(invoice.paid_amount, Decimal("0"))
        self.assertEqual(JournalEntry.objects.count(), before_journals)

    def test_proposed_december_configuration_preserves_closed_history(self):
        for side in ("CA", "BD"):
            FinancialPeriod.objects.create(
                name=f"Closed November {side}", side=side, state="CLOSED",
                start_date=date(2026, 11, 1), end_date=date(2026, 11, 30),
            )
        historical = list(FinancialPeriod.objects.order_by("pk").values())
        historical_ids = [row["id"] for row in historical]
        for side in ("CA", "BD"):
            period = FinancialPeriod(
                name=f"December 2026 — {side}", side=side, state="OPEN",
                start_date=date(2026, 12, 1), end_date=date(2026, 12, 31),
            )
            period.full_clean()
            period.save()  # Isolated test database only; no live configuration.
            self.assertEqual(resolve_open_financial_period(date(2026, 12, 19), side).pk, period.pk)
        self.assertEqual(list(FinancialPeriod.objects.filter(pk__in=historical_ids).order_by("pk").values()), historical)

    def test_lead_error_fallback_does_not_reveal_other_sales_record(self):
        sales = self.actor("Sales")
        other = type(self.ceo).objects.create_user("crm2-other-sales")
        other.groups.add(Group.objects.get_or_create(name="Sales")[0])
        lead = Lead.objects.create(account_brand="PRIVATE FAILSAFE BUYER", email="private-failsafe@example.test", assigned_to=other)
        self.client.force_login(sales)
        with patch("crm.views._lead_detail_impl", side_effect=RuntimeError("Synthetic display failure")):
            response = self.client.get(reverse("lead_detail", args=[lead.pk]))
        self.assertNotContains(response, lead.account_brand)
        self.assertNotContains(response, lead.email)

    def test_scoped_selection_is_bounded_without_per_invoice_queries(self):
        sales = self.actor("Sales")
        own = self.invoice_for(sales)
        self.client.force_login(sales)
        self.client.get(reverse("invoice_list"))
        with CaptureQueriesContext(connection) as first:
            self.client.get(reverse("invoice_list"))
        Invoice.objects.bulk_create([
            Invoice(invoice_number=f"INV-CRM2-MORE-{i}", opportunity=own.opportunity,
                    customer=self.customer, currency="CAD", invoice_region="CA", total_amount=100)
            for i in range(55)
        ])
        with CaptureQueriesContext(connection) as more:
            response = self.client.get(reverse("invoice_list"))
        self.assertEqual(len(more), len(first))
        self.assertEqual(len(response.context["invoices"]), 50)
        self.assertEqual(response.context["payment_next_page"], 2)
        self.assertEqual(len(self.client.get(reverse("invoice_list") + "?page=2").context["invoices"]), 6)
        self.assertFalse(FinanceOperation.objects.filter(reference__startswith="INV-CRM2").exists())
