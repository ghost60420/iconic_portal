"""Three presentations; existing permissions, money and production stay intact."""
import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from crm.models import (FinancialAccount, FinancialPeriod, Invoice, JournalEntry, JournalLine, Lead, LeadTask,
                        Opportunity, OpportunityTask, ProductionOrder, UserDashboardPreference,
                        FavoriteRecord)
from crm.tests import test_invoice_payment_live_fix as fixture


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
                   FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
                   FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False)
class CRMViewsTests(TestCase):
    setUpTestData = classmethod(fixture.InvoicePaymentLiveFixTests.setUpTestData.__func__)
    invoice = fixture.InvoicePaymentLiveFixTests.invoice

    def setUp(self):
        self.sales = self.employee
        self.sales.groups.add(Group.objects.get_or_create(name="Sales")[0])
        self.finance = get_user_model().objects.create_user(username="step4-finance")
        self.finance.groups.add(Group.objects.get_or_create(name="Finance")[0])
        self.finance.access.role = "CA"
        self.finance.access.can_accounting_ca = True
        self.finance.access.can_accounting_bd = False
        self.finance.access.save()
        self.today = timezone.localdate()
        self.client.force_login(self.ceo)

    def select(self, view):
        response = self.client.get(reverse("main_dashboard"), {"view": view})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("main_dashboard"))

    def budget(self, params=None, limit=10):
        cache.clear(); ContentType.objects.clear_cache()
        counts = []
        for mode in ("cold", "warm"):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse("main_dashboard"), params or {})
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(queries), limit, (params, mode, [q["sql"][:200] for q in queries]))
            counts.append(len(queries))
        return response, counts

    def test_three_views_switch_and_remember_without_changing_grants(self):
        original = list(self.ceo.groups.values_list("pk", flat=True))
        for view, heading in (("ceo", "CEO View"), ("daily", "Daily Operations"), ("classic", "CRM Dashboard")):
            self.select(view)
            response, _ = self.budget()
            self.assertContains(response, heading)
            self.assertEqual(response.context["view"], view)
            self.assertEqual(self.client.session["crm_selected_view"], view)
            self.assertContains(response, 'id="step4-view-select"')
        self.assertEqual(list(self.ceo.groups.values_list("pk", flat=True)), original)
        self.assertEqual(self.client.get(reverse("main_dashboard"), {"view": "https://example.com"}).status_code, 403)
        self.assertEqual(self.client.session["crm_selected_view"], "classic")

    def test_sales_and_finance_cannot_request_ceo_or_unpermitted_widgets(self):
        for user in (self.sales, self.finance):
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("main_dashboard"), {"view": "ceo"}).status_code, 403)
            self.assertEqual(self.client.get(reverse("main_dashboard"), {"widget": "team"}).status_code, 403)
            self.select("daily")
            response, _ = self.budget()
            self.assertNotContains(response, '<option value="ceo"')
        self.client.force_login(self.sales)
        self.assertEqual(self.client.get(reverse("main_dashboard"), {"widget": "finance"}).status_code, 403)
        self.assertEqual(self.client.get(reverse("main_dashboard"), {"widget": "../finance"}).status_code, 403)
        response = self.client.get(reverse("main_dashboard"))
        self.assertNotContains(response, 'data-action="shipping"')
        self.assertNotContains(response, 'data-action="release"')
        self.assertContains(response, 'data-action="payment"')

    def test_revoked_ceo_permission_is_checked_on_next_request(self):
        self.sales.groups.add(Group.objects.get_or_create(name="CEO")[0])
        self.client.force_login(self.sales); self.select("ceo")
        self.sales.groups.remove(Group.objects.get(name="CEO"))
        response = self.client.get(reverse("main_dashboard"))
        self.assertEqual(response.context["view"], "classic")
        self.assertNotContains(response, "Posted revenue")
        self.assertEqual(self.client.get(reverse("main_dashboard"), {"view": "ceo"}).status_code, 403)

    def test_superuser_read_only_membership_preserves_authorized_shortcuts(self):
        # ReadOnlyRoleMiddleware exempts superusers. Cards must follow that rule
        # without changing the user's membership or any endpoint permission.
        readonly = Group.objects.get_or_create(name="Read Only")[0]
        self.ceo.groups.add(readonly)
        self.select("daily")
        response, _ = self.budget()
        for key in ("lead", "quotation", "invoice", "payment", "release"):
            self.assertContains(response, f'data-action="{key}"')
        self.assertTrue(self.ceo.groups.filter(pk=readonly.pk).exists())

    def test_read_only_and_restricted_users_keep_their_boundaries(self):
        self.sales.groups.add(Group.objects.get_or_create(name="Read Only")[0])
        self.client.force_login(self.sales); self.select("daily")
        response = self.client.get(reverse("main_dashboard"))
        for action in ("lead", "invoice", "quotation", "payment", "release"):
            self.assertNotContains(response, f'data-action="{action}"')
        user = get_user_model().objects.create_user(pk=16, username="step4-tarango")
        user.groups.add(Group.objects.get_or_create(name="Assigned Production Only")[0])
        user.access.can_production = True; user.access.save()
        self.client.force_login(user)
        for params in ({"view": "ceo"}, {"view": "daily"}, {"widget": "finance"}, {}):
            response = self.client.get(reverse("main_dashboard"), params)
            self.assertRedirects(response, reverse("production_list"), fetch_redirect_response=False)
        for route in ("ceo_dashboard", "customers_list", "finance_operations_center", "shipment_list"):
            self.assertEqual(self.client.get(reverse(route)).status_code, 403)

    def test_daily_tasks_and_followups_are_scoped_and_bounded(self):
        lead = Lead.objects.create(account_brand="My due lead", assigned_to=self.sales, next_followup=self.today)
        foreign = Lead.objects.create(account_brand="Private other lead", assigned_to=self.finance, next_followup=self.today)
        LeadTask.objects.create(lead=lead, title="Assigned task", assigned_to=self.sales.username)
        LeadTask.objects.create(lead=foreign, title="Foreign task", assigned_to=self.sales.username)
        LeadTask.objects.create(lead=lead, title="Someone else's task", assigned_to=self.finance.username)
        self.client.force_login(self.sales); self.select("daily")
        response, before = self.budget()
        self.assertContains(response, "My due lead"); self.assertContains(response, "Assigned task")
        for text in ("Private other lead", "Foreign task", "Someone else's task"):
            self.assertNotContains(response, text)
        for index in range(30):
            item = Lead.objects.create(account_brand=f"Own {index}", assigned_to=self.sales, next_followup=self.today)
            LeadTask.objects.create(lead=item, title=f"Task {index}", assigned_to=self.sales.username)
        response, after = self.budget()
        self.assertEqual(before, after)
        self.assertLessEqual(len(response.context["followups"]), 8)
        self.assertLessEqual(len(response.context["tasks"]), 12)

    def test_native_financial_summary_excludes_funding_and_preserves_records(self):
        for side, currency, amount in (("CA", "CAD", 100), ("CA", "USD", 200), ("BD", "BDT", 3000), ("", "CAD", 7)):
            invoice = self.invoice(f"STEP4-{side}-{currency}", total=str(amount))
            Invoice.objects.filter(pk=invoice.pk).update(invoice_region=side, currency=currency,
                invoice_date=self.today, status="sent", paid_amount=Decimal("1"))
        revenue = FinancialAccount.objects.filter(account_type="REVENUE").first()
        expense = FinancialAccount.objects.filter(account_type="OPERATING_EXPENSE").first()
        for label, account, amount in (("revenue", revenue, 60), ("expense", expense, 10), ("funding", self.bd_bank.gl_account, 9000)):
            journal = JournalEntry.objects.create(journal_date=self.today, reference="STEP4-"+label, source_key="step4:"+label,
                description="Synthetic dashboard test", period=FinancialPeriod.objects.first(), state="DRAFT", side="CA", currency="CAD", rate_to_cad=1, rate_to_bdt=100)
            debit_account, credit_account = (self.ca_bank.gl_account, account) if label == "revenue" else (account, self.ca_bank.gl_account)
            JournalLine.objects.create(journal=journal, line_number=1, account=debit_account, native_debit=amount, cad_debit=amount, bdt_debit=amount*100)
            JournalLine.objects.create(journal=journal, line_number=2, account=credit_account, native_credit=amount, cad_credit=amount, bdt_credit=amount*100)
            from crm.services.financial_journal import post_journal
            post_journal(journal, actor=self.ceo)
        before = list(Invoice.objects.values()), list(JournalLine.objects.values())
        self.select("ceo"); response, counts = self.budget()
        countries = {row["side"]: {r["currency"]: r for r in row["rows"]} for row in response.context["countries"]}
        self.assertEqual(countries["CA"]["CAD"]["sales"], 100)
        self.assertEqual(countries["CA"]["CAD"]["outstanding"], 99)
        self.assertEqual(countries["CA"]["CAD"]["revenue"], 60)
        self.assertEqual(countries["CA"]["CAD"]["expenses"], 10)
        self.assertEqual(countries["BD"]["BDT"]["sales"], 3000)
        self.assertEqual(countries[""]["CAD"]["sales"], 7)
        self.assertContains(response, "Not verified")
        self.assertEqual(before, (list(Invoice.objects.values()), list(JournalLine.objects.values())))
        for journal in JournalEntry.objects.all():
            for currency in ("native", "cad", "bdt"):
                totals = journal.lines.aggregate(debit=Sum(currency+"_debit"), credit=Sum(currency+"_credit"))
                self.assertEqual(totals["debit"], totals["credit"])

    def test_classic_widgets_are_lazy_budgeted_and_preferences_are_reused(self):
        self.select("classic")
        response, _ = self.budget()
        self.assertContains(response, 'class="step4-panel step4-lazy"', count=5)
        self.assertNotContains(response, "Posted revenue")
        for widget in ("sales", "production", "finance", "team", "personal"):
            self.budget({"widget": widget}, 8)
        self.client.force_login(self.sales)
        response = self.client.post(reverse("dashboard_preferences"), json.dumps({"hidden":["sales"], "order":["personal", "sales"]}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.select("classic")
        response, _ = self.budget()
        self.assertEqual(UserDashboardPreference.objects.get(user=self.sales).hidden_widgets, ["sales"])
        self.assertEqual(response.context["widgets"][0]["key"], "personal")

    def test_favorites_use_existing_scope_with_constant_query_growth(self):
        owned = Lead.objects.create(account_brand="Visible favorite", assigned_to=self.sales)
        foreign = Lead.objects.create(account_brand="Hidden favorite", assigned_to=self.finance)
        for lead in (owned, foreign):
            FavoriteRecord.objects.create(user=self.sales, content_type=ContentType.objects.get_for_model(Lead),
                object_id=lead.pk, record_type="Lead", record_label=lead.account_brand, target_url=reverse("lead_detail", args=[lead.pk]))
        self.client.force_login(self.sales)
        response, counts = self.budget({"widget": "personal", "records": "favorites"}, 8)
        self.assertContains(response, "Visible favorite"); self.assertNotContains(response, "Hidden favorite")
        for index in range(20):
            lead = Lead.objects.create(account_brand=f"Favorite {index}", assigned_to=self.sales)
            FavoriteRecord.objects.create(user=self.sales, content_type=ContentType.objects.get_for_model(Lead),
                object_id=lead.pk, record_type="Lead", record_label=lead.account_brand, target_url=reverse("lead_detail", args=[lead.pk]))
        _, after = self.budget({"widget": "personal", "records": "favorites"}, 8)
        self.assertEqual(counts, after)

    def test_finance_widget_cannot_override_country_scope(self):
        invoice = self.invoice("STEP4-PRIVATE-BD", total="987654")
        Invoice.objects.filter(pk=invoice.pk).update(invoice_region="BD", currency="BDT", status="sent", invoice_date=self.today)
        self.client.force_login(self.finance)
        response, _ = self.budget({"widget":"finance", "side":"BD"}, 8)
        self.assertEqual([row["side"] for row in response.context["countries"]], ["CA"])
        self.assertNotContains(response, "987,654")

    def test_dashboard_finance_and_production_growth_does_not_add_queries(self):
        self.select("ceo"); _, before = self.budget()
        for index in range(25):
            inv = self.invoice("STEP4-GROWTH-" + str(index), total="11")
            Invoice.objects.filter(pk=inv.pk).update(invoice_region="CA", status="sent", invoice_date=self.today)
            ProductionOrder.objects.create(title=f"Growth {index}", assigned_production_manager=self.ceo, operational_status="sewing")
        _, after = self.budget()
        self.assertEqual(before, after)

    def test_period_filter_uses_existing_date_rules_and_does_not_load_widgets(self):
        self.select("classic")
        response, _ = self.budget({"date_from":"2026-01-01", "date_to":"2026-01-31"})
        self.assertIn("2026-01-01", response.context["widget_range_query"])
        self.assertNotContains(response, "Posted revenue")
        response, _ = self.budget({"widget":"finance", "date_from":"2026-01-01", "date_to":"2026-01-31"}, 8)
        self.assertEqual(response.context["month_start"].isoformat(), "2026-01-01")
        self.assertEqual(response.context["period_end"].isoformat(), "2026-01-31")
