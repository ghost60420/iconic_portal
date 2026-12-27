"""Advanced Costing GET batching: unchanged calculations, scope and bounded reads."""
from decimal import Decimal
import base64
from pathlib import Path
import tempfile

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
    CRMAuditLog, CostingAuditLog, CostingHeader, CostingLineItem, CostingSMV,
    CostingSnapshot, Customer, Invoice, JournalEntry, Lead, LeadComment,
    Opportunity, OpportunityDocument, OrderLifecycle, ProductReferenceImage,
    ProductionOrder, Shipment,
)
from crm.services.costing_engine import compute_costing


@override_settings(OPENAI_API_KEY="", FINANCIAL_CORE_WRITES_ENABLED=False)
class CostingDetailDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        media = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.enterClassContext(override_settings(MEDIA_ROOT=str(media)))
        (media / "training").mkdir()
        (media / "training/advanced.png").write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6"
            "IQAAAABJRU5ErkJggg=="))
        users = get_user_model()
        cls.ceo = users.objects.create_superuser("costing-display-ceo")
        cls.sales = users.objects.create_user("costing-display-sales")
        cls.finance = users.objects.create_user("costing-display-finance")
        cls.production = users.objects.create_user("costing-display-production")
        cls.restricted = users.objects.create_user(pk=16, username="costing-display-restricted")
        for user, role in ((cls.sales, "Sales"), (cls.finance, "Finance"), (cls.production, "Production"), (cls.restricted, "Assigned Production Only")):
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        cls.customer = Customer.objects.create(account_brand="Advanced costing training")
        cls.lead = Lead.objects.create(customer=cls.customer, account_brand="Training lead", assigned_to=cls.sales)
        cls.opportunity = Opportunity.objects.create(customer=cls.customer, lead=cls.lead, assigned_to=cls.sales)
        cls.costing = CostingHeader.objects.create(
            opportunity=cls.opportunity, customer=cls.customer, style_name="Training advanced style",
            currency="CAD", order_quantity=100, status="approved", approved_by=cls.ceo,
            approved_at=timezone.now(), quotation_number="DISPLAY-QT", quoted_by=cls.sales,
            quoted_at=timezone.now(), quotation_status=CostingHeader.QUOTATION_STATUS_APPROVED,
            finance_percent_fabric=Decimal("2"), finance_percent_trims=Decimal("3"),
            commission_percent=Decimal("4"), target_margin_percent=Decimal("30"), shipping_cost=Decimal("125.50"),
        )
        CostingLineItem.objects.create(costing=cls.costing, category="fabric", item_name="Fabric",
            unit_price=Decimal("4.25"), consumption_value=Decimal("1.25"), wastage_percent=Decimal("5"))
        CostingLineItem.objects.create(costing=cls.costing, category="sewing_trim", item_name="Thread",
            uom="cone", unit_price=Decimal("12.50"), consumption_value=Decimal("0.5"), denominator_value=Decimal("20"))
        CostingLineItem.objects.create(costing=cls.costing, category="other", item_name="Order testing",
            uom="order", unit_price=Decimal("100"), consumption_value=Decimal("1"))
        CostingSMV.objects.create(costing=cls.costing, machine_smv=Decimal("2"), finishing_smv=Decimal("1"), cpm=Decimal("0.15"), efficiency_costing=Decimal("75"))
        cls.order = ProductionOrder.objects.create(customer=cls.customer, lead=cls.lead,
            opportunity=cls.opportunity, costing_header=cls.costing, title="Earlier invoiced order", order_code="DISPLAY-OLD")
        ProductionOrder.objects.create(customer=cls.customer, opportunity=cls.opportunity,
            title="Newer opportunity order", order_code="DISPLAY-NEW")
        cls.invoice = Invoice.objects.create(customer=cls.customer, costing_header=cls.costing,
            order=cls.order, invoice_number="COSTING-DISPLAY", total_amount=Decimal("1000"), paid_amount=Decimal("0"))
        cls.shipment = Shipment.objects.create(customer=cls.customer, order=cls.order,
            opportunity=cls.opportunity, tracking_number="DISPLAY-SHIP", status="planned")
        cls.lifecycle = OrderLifecycle.objects.create(customer=cls.customer, lead=cls.lead,
            opportunity=cls.opportunity, costing=cls.costing, quotation=cls.costing,
            invoice=cls.invoice, production_order=cls.order, shipping_record=cls.shipment)
        CostingAuditLog.objects.create(costing=cls.costing, action="created", changed_by=cls.ceo, note="Original audit")
        CostingSnapshot.objects.create(costing=cls.costing, data={"original": "keep"})
        OpportunityDocument.objects.create(opportunity=cls.opportunity, costing_header=cls.costing,
            doc_type="costing_pdf", file="training/advanced.pdf", original_name="Original file.pdf")
        ProductReferenceImage.objects.create(opportunity=cls.opportunity, lead=cls.lead,
            slot=1, image="training/advanced.png", caption="Original reference")
        LeadComment.objects.create(quotation=cls.costing, content="Original costing instruction", author_user=cls.sales)

    def setUp(self):
        self.client.force_login(self.ceo)
        self.url = reverse("cost_sheet_detail", args=[self.costing.pk])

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
            self.assertLessEqual(len(queries), 8, (temperature, len(queries), [q["sql"][:240] for q in queries]))
            counts.append(len(queries))
        return response, counts

    def test_calculation_forms_workflow_and_records_match_unchanged_head(self):
        models = (CostingHeader, CostingLineItem, CostingSMV, Invoice, ProductionOrder, Shipment,
                  OrderLifecycle, CostingAuditLog, CostingSnapshot, LeadComment, JournalEntry)
        before = {model._meta.label: list(model.objects.order_by("pk").values()) for model in models}
        baseline = self.client.head(self.url)
        response, _ = self.measured()
        for key in ("calc", "grouped_lines", "margin_tone", "workflow", "workflow_nav_items",
                    "workflow_order_summary", "workflow_timeline_steps", "can_approve", "can_resubmit_quotation", "is_locked"):
            self.assertEqual(response.context[key], baseline.context[key], key)
        self.assertEqual(response.context["calc"], compute_costing(self.costing.pk))
        for key in ("documents", "audits", "snapshots", "reference_images"):
            self.assertEqual([row.pk for row in response.context[key]], [row.pk for row in baseline.context[key]], key)
        for key in ("form", "smv_form"):
            left, right = response.context[key], baseline.context[key]
            self.assertEqual(left.initial, right.initial)
            self.assertEqual(list(left.fields), list(right.fields))
            for name in left.fields:
                self.assertEqual(left.fields[name].required, right.fields[name].required)
                self.assertEqual(left.fields[name].disabled, right.fields[name].disabled)
        self.assertContains(response, "Original costing instruction")
        self.assertContains(response, "Original reference")
        self.assertEqual(before, {model._meta.label: list(model.objects.order_by("pk").values()) for model in models})

    def test_five_roles_and_sales_quotation_scope_remain_unchanged(self):
        for user, status in ((self.ceo, 200), (self.sales, 200), (self.finance, 403), (self.production, 403), (self.restricted, 403)):
            self.client.force_login(user)
            baseline = self.client.head(self.url)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, status, user.username)
            self.assertEqual(response.status_code, baseline.status_code)
            if status == 200:
                self.assertEqual(response.context["can_approve"], baseline.context["can_approve"])
                self.measured(user)
        self.client.force_login(self.sales)
        CostingHeader.objects.filter(pk=self.costing.pk).update(quoted_by=self.ceo)
        response, _ = self.measured()
        self.assertNotContains(response, "Original costing instruction")
        # The existing context processor omits this key when no scoped record
        # descriptor is available.
        self.assertTrue(all(not context.get("crm_current_record") for context in response.context))

    def test_growth_is_bounded_except_required_editable_line_items(self):
        _, before_counts = self.measured()
        for index in range(65):
            CostingLineItem.objects.create(costing=self.costing, category="other", item_name=f"Cost line {index}", unit_price=Decimal("0.10"), consumption_value=Decimal("1"), sort_order=65-index)
            if index < 45:
                OpportunityDocument.objects.create(opportunity=self.opportunity, doc_type="costing_pdf",
                    file=f"training/{index}.pdf", original_name=f"Document {index}")
            CostingAuditLog.objects.create(costing=self.costing, action="updated", changed_by=self.ceo, note=f"Audit {index}")
            CostingSnapshot.objects.create(costing=self.costing, data={"version": index})
            # Bulk creation intentionally leaves these distinct actors without profiles.
            actor = get_user_model()(username=f"costing-history-{index}")
            get_user_model().objects.bulk_create([actor])
            LeadComment.objects.create(quotation=self.costing, content=f"History {index}", author_user=actor)
            CRMAuditLog.objects.create(module="quotations", record_id=str(self.costing.pk), actor=actor,
                action_type="updated", field_name="notes", new_value=f"Audit history {index}")
        response, after_counts = self.measured()
        self.assertEqual(after_counts, before_counts)
        self.assertEqual(len(response.context["calc"]["line_rows"]), 68)
        self.assertEqual(response.context["calc"], compute_costing(self.costing.pk))
        self.assertEqual(len(response.context["audits"]), 8)
        self.assertEqual(len(response.context["snapshots"]), 6)
        self.assertEqual(len(response.context["documents"]), 20)
        self.assertEqual(len(response.context["initial_collaboration_context"]["notes"]), 20)
        self.assertEqual(response.context["grouped_lines"], self.client.head(self.url).context["grouped_lines"])
        first = {row.pk for row in response.context["documents"]}
        second, _ = self.measured(params={"documents_page": 2})
        last, _ = self.measured(params={"documents_page": 3})
        self.assertFalse(first & {row.pk for row in second.context["documents"]})
        self.assertEqual(len(last.context["documents"]), 6)
        self.assertFalse(last.context["documents_more"])

    def test_no_specific_lifecycle_preserves_broader_opportunity_fallback(self):
        OrderLifecycle.objects.filter(pk=self.lifecycle.pk).update(costing=None, quotation=None)
        baseline = self.client.head(self.url)
        response, _ = self.measured()
        self.assertIsNone(response.context["workflow"]["lifecycle"])
        self.assertEqual(response.context["workflow_lifecycle"].pk, self.lifecycle.pk)
        for key in ("workflow", "workflow_nav_items", "workflow_order_summary", "workflow_timeline_steps"):
            self.assertEqual(response.context[key], baseline.context[key], key)
        OrderLifecycle.objects.all().delete()
        response, _ = self.measured()
        self.assertIsNone(response.context["workflow_lifecycle"])

    def test_missing_smv_customer_and_lead_keep_original_display(self):
        ProductReferenceImage.objects.create(opportunity=self.opportunity, slot=2,
            image="training/advanced.png", caption="Unrelated reference with no lead")
        opportunity = Opportunity.objects.create()
        costing = CostingHeader.objects.create(opportunity=opportunity, order_quantity=0)
        self.url = reverse("cost_sheet_detail", args=[costing.pk])
        baseline = self.client.head(self.url)
        response, _ = self.measured()
        self.assertEqual(response.context["calc"], baseline.context["calc"])
        self.assertEqual(response.context["grouped_lines"], baseline.context["grouped_lines"])
        self.assertEqual(response.context["reference_images"], [])
        for value in ("bad", "0", "10001"):
            self.assertEqual(self.client.get(self.url, {"documents_page": value}).status_code, 400)
