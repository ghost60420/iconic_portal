"""The opportunity GET display reuses exact invoice scope without another read."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import CostingHeader, Invoice, Opportunity, OrderLifecycle, QuickCosting
from crm.services.financial_permissions import can_access_invoice
from crm.tests.test_opportunity_detail_performance import OpportunityDetailPerformanceTests


@override_settings(OPENAI_API_KEY="", FINANCIAL_CORE_WRITES_ENABLED=False)
class OpportunityInvoiceScopeDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        OpportunityDetailPerformanceTests.setUpTestData.__func__(cls)
        cls.sales = get_user_model().objects.create_user("compact-scope-sales")
        cls.sales.groups.add(Group.objects.get_or_create(name="Sales")[0])
        cls.opportunity.assigned_to = cls.sales
        cls.opportunity.save(update_fields=["assigned_to"])
        cls.lead.assigned_to = cls.sales
        cls.lead.save(update_fields=["assigned_to"])
        OrderLifecycle.objects.create(
            customer=cls.customer, lead=cls.lead, opportunity=cls.opportunity,
            invoice=cls.invoice, status="invoice",
        )

    def setUp(self):
        self.client.force_login(self.sales)
        self.url = reverse("opportunity_detail", args=[self.opportunity.pk])

    def measured_get(self):
        cache.clear()
        ContentType.objects.clear_cache()
        counts = []
        for temperature in ("cold", "warm"):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(queries), 8, temperature)
            self.assertTrue(response.context["can_record_production_payment"])
            self.assertTrue(response.context["invoice_action_url"])
            counts.append(len(queries))
        return counts

    def test_sales_cold_warm_budget_and_growth_keep_invoice_values(self):
        # A separate permission query must not be needed for these hydrated GET rows.
        with patch("crm.views.can_access_invoice", side_effect=AssertionError("Unexpected extra invoice access read")):
            before = self.measured_get()
            for index in range(20):
                quick = QuickCosting.objects.create(
                    opportunity=self.opportunity, project_name=f"Scope growth {index}",
                    created_by=self.user, currency="CAD", quantity=2,
                )
                Invoice.objects.create(
                    customer=self.customer, quick_costing=quick,
                    invoice_number=f"COMPACT-SCOPE-{index}", total_amount=Decimal("12.50"),
                )
            self.assertEqual(self.measured_get(), before)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total_amount, Decimal("350"))
        self.assertEqual(self.invoice.paid_amount, Decimal("0"))

    def test_opportunity_access_does_not_replace_exact_invoice_scope(self):
        header = CostingHeader.objects.create(opportunity=self.opportunity, customer=self.customer)
        # This legacy advanced-only invoice is discoverable on the opportunity,
        # but the existing Sales invoice predicate does not grant it by header alone.
        Invoice.objects.filter(pk=self.invoice.pk).update(
            quick_costing=None, costing_header=header, opportunity=None, order=None,
        )
        self.invoice.refresh_from_db()
        self.assertFalse(can_access_invoice(self.sales, self.invoice))
        with patch("crm.views.can_access_invoice", side_effect=AssertionError("Unexpected extra invoice access read")):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_record_production_payment"])
        self.assertEqual(response.context["invoice_action_url"], "")
        # The next request must evaluate current ownership, not a cached decision.
        Invoice.objects.filter(pk=self.invoice.pk).update(opportunity=self.opportunity)
        self.invoice.refresh_from_db()
        self.assertTrue(can_access_invoice(self.sales, self.invoice))
        response = self.client.get(self.url)
        self.assertTrue(response.context["can_record_production_payment"])

    def test_post_display_retains_existing_permission_check(self):
        with patch("crm.views.can_access_invoice", wraps=can_access_invoice) as guard:
            response = self.client.post(self.url, {"action": ""})
        self.assertEqual(response.status_code, 200)
        self.assertGreater(guard.call_count, 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total_amount, Decimal("350"))
        self.assertEqual(self.invoice.paid_amount, Decimal("0"))
