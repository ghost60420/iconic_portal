"""Scoped read-only AI helpers and native-currency summaries on isolated records."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from crm.models import Customer, Invoice, Lead
from crm.models_access import UserAccess
from crm.services.ai_operations_assistant import (
    _invoice_metrics,
    _most_profitable_invoice,
    _profit_rows,
    _top_customer_this_month,
    build_ai_operations_context,
)
from crm.services.restricted_production import RESTRICTED_PRODUCTION_GROUP


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=False, OPENAI_API_KEY="")
class CRM2LeadAISecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.sales = users.objects.create_user("crm2-ai-sales")
        cls.other = users.objects.create_user("crm2-ai-other")
        cls.denied = users.objects.create_user("crm2-ai-no-lead-access")
        cls.admin = users.objects.create_superuser("crm2-ai-ceo", "ceo@example.test", "test")
        cls.tarango = users.objects.create_user("Tarango", pk=16)
        cls.tarango.groups.add(Group.objects.get_or_create(name=RESTRICTED_PRODUCTION_GROUP)[0])
        cls.sales.groups.add(Group.objects.get_or_create(name="Sales")[0])
        cls.other.groups.add(Group.objects.get_or_create(name="Sales")[0])
        cls.denied.groups.add(Group.objects.get_or_create(name="HR")[0])
        flags = {field.name: False for field in UserAccess._meta.fields if field.name.startswith("can_")}
        UserAccess.objects.filter(user=cls.denied).update(**flags)
        cls.owned = Lead.objects.create(account_brand="Owned customer", email="owned@example.test", assigned_to=cls.sales)
        cls.private = Lead.objects.create(account_brand="Other employee confidential customer", email="private@example.test", assigned_to=cls.other)
        cls.available = Lead.objects.create(account_brand="Available queue customer", email="queue@example.test")

    def urls(self, lead):
        return [reverse(name, args=[lead.pk]) for name in ("lead_iconic_ai_brain_refresh", "lead_iconic_ai_brain_email_draft")]

    def test_foreign_owned_lead_is_denied_before_build_or_draft(self):
        self.client.force_login(self.sales)
        with patch("crm.views_iconic_ai_brain.build_iconic_ai_brain") as brain:
            for url in self.urls(self.private):
                with self.subTest(url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotContains(response, self.private.email, status_code=404)
        brain.assert_not_called()

    def test_owned_and_existing_available_queue_leads_remain_readable(self):
        self.client.force_login(self.sales)
        with patch("django.core.mail.send_mail") as send:
            for lead in (self.owned, self.available):
                for url in self.urls(lead):
                    with self.subTest(lead=lead.pk, url=url), CaptureQueriesContext(connection) as queries:
                        response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    writes = [q["sql"] for q in queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
                    self.assertEqual(writes, [], "AI reads/drafts must not mutate CRM records")
        send.assert_not_called()

    def test_ceo_scope_is_preserved(self):
        self.client.force_login(self.admin)
        for url in self.urls(self.private):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_module_and_tarango_denials_are_preserved(self):
        for user in (self.denied, self.tarango):
            self.client.force_login(user)
            for url in self.urls(self.owned):
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_anonymous_request_requires_login(self):
        for url in self.urls(self.owned):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response["Location"])


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=False, OPENAI_API_KEY="")
class CRM2AICurrencySummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.admin = users.objects.create_superuser("crm2-currency-ceo", "ceo@example.test", "test")
        cls.finance_ca = users.objects.create_user("crm2-currency-ca-finance")
        cls.finance_ca.groups.add(Group.objects.get_or_create(name="Finance")[0])
        flags = {field.name: False for field in UserAccess._meta.fields if field.name.startswith("can_")}
        flags.update(can_ai=True, can_accounting_ca=True, can_view_internal_costing=True)
        UserAccess.objects.filter(user=cls.finance_ca).update(role="CA", **flags)
        cls.finance_ca = users.objects.get(pk=cls.finance_ca.pk)
        cls.customer = Customer.objects.create(account_brand="Multi-currency buyer", contact_name="Buyer")
        cls.today = timezone.localdate()
        for currency, total, side in (("CAD", "100", "CA"), ("USD", "200", "CA"), ("BDT", "30000", "BD")):
            Invoice.objects.create(
                invoice_number=f"CRM2-AI-{currency}", customer=cls.customer,
                currency=currency, invoice_region=side, total_amount=Decimal(total),
                paid_amount=Decimal(total) / 10, sewing_charge=Decimal(total) / 5,
                issue_date=cls.today, due_date=cls.today - timedelta(days=1), status="partial",
            )
        cls.flags = {"can_view_financials": True, "can_view_profit": True}

    def test_invoiced_and_outstanding_totals_keep_each_native_currency(self):
        with self.assertNumQueries(2):
            metrics = _invoice_metrics(self.flags, self.today)
        for expected in ("CAD $100.00", "USD $200.00", "BDT ৳30,000.00"):
            self.assertIn(expected, metrics["revenue_label"])
        for expected in ("CAD $90.00", "USD $180.00", "BDT ৳27,000.00"):
            self.assertIn(expected, metrics["outstanding_label"])
        self.assertNotIn("30,300", metrics["revenue_label"])
        self.assertEqual(metrics["overdue_count"], 3)

    def test_profit_and_leaders_are_grouped_and_ranked_within_currency(self):
        rows = _profit_rows(self.flags)
        self.assertEqual(len(rows), 3)
        for expected in ("CAD $80.00", "USD $160.00", "BDT ৳24,000.00"):
            self.assertIn(expected, [row["metric"] for row in rows])
        best = _most_profitable_invoice(self.flags)
        top = _top_customer_this_month(self.flags, self.today)
        for currency in ("CAD", "USD", "BDT"):
            self.assertIn(currency, best["label"])
            self.assertIn(currency, top["label"])
        self.assertIn("not compared", best["detail"])
        self.assertIn("no currency conversion", top["detail"])

    def test_current_country_scope_is_shared_by_all_financial_helpers(self):
        context = build_ai_operations_context(self.finance_ca, question="Which customers are most profitable?")
        summaries = context["daily_summary"][:2]
        self.assertEqual(summaries[0]["label"], "Invoiced this month")
        for card in summaries:
            self.assertIn("CAD", card["value"])
            self.assertIn("USD", card["value"])
            self.assertNotIn("BDT", card["value"])
        self.assertNotIn("BDT", str(context["question_answer"]["rows"]))
        for insight in context["executive_insights"]:
            self.assertNotIn("BDT", str(insight))

    def test_restricted_summaries_do_not_query_invoices(self):
        with self.assertNumQueries(0):
            metrics = _invoice_metrics({"can_view_financials": False}, self.today)
        self.assertEqual(metrics["revenue_label"], "Restricted")

    def test_summary_queries_do_not_grow_with_more_invoices(self):
        Invoice.objects.bulk_create([
            Invoice(invoice_number=f"CRM2-GROWTH-{i}", customer=self.customer, currency="CAD", total_amount=1, issue_date=self.today)
            for i in range(20)
        ])
        with self.assertNumQueries(2):
            metrics = _invoice_metrics(self.flags, self.today)
        self.assertIn("CAD $120.00", metrics["revenue_label"])
