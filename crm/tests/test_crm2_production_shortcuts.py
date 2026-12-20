"""Quick Costing hands off to the existing guarded production release flow."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from crm.models import (
    Customer, FinanceOperation, Invoice, InvoicePayment, JournalEntry,
    Opportunity, ProductionOrder, QuickCosting,
)
from crm.services.restricted_production import RESTRICTED_PRODUCTION_GROUP


class QuickProductionReadinessShortcutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.ceo = users.objects.create_superuser("step2-production-ceo", password="test")
        cls.manager = users.objects.create_user("step2-production-manager")
        cls.manager.groups.add(Group.objects.get_or_create(name="Manager")[0])
        cls.sales = users.objects.create_user("step2-production-sales")
        cls.sales.groups.add(Group.objects.get_or_create(name="Sales")[0])
        cls.production_only = users.objects.create_user("step2-production-only")
        cls.production_only.groups.add(Group.objects.get_or_create(name="Production")[0])
        cls.customer = Customer.objects.create(account_brand="Step 2 production client")

    def source(self, *, mode=QuickCosting.PRICING_FULL_PACKAGE, paid="0", invoice=True):
        opportunity = Opportunity.objects.create(customer=self.customer, assigned_to=self.sales)
        local = mode == QuickCosting.PRICING_CMT
        quick = QuickCosting.objects.create(
            opportunity=opportunity, salesperson=self.sales,
            project_name=f"Step 2 {mode}", quantity=10,
            pricing_type=mode,
            costing_purpose=QuickCosting.PURPOSE_SAMPLE if mode == QuickCosting.PRICING_SAMPLE else QuickCosting.PURPOSE_BULK,
            currency="BDT" if local else "CAD",
            selling_price_per_piece=Decimal("10"),
            sewing_charge_per_piece_bdt=Decimal("10") if local else None,
            sewing_cost_per_piece_bdt=Decimal("7") if local else None,
            status=QuickCosting.STATUS_INVOICED,
            approved_by=self.ceo, approved_at=timezone.now(),
            quotation_number=f"Q-STEP2-{opportunity.pk}",
            quoted_by=self.ceo, quoted_at=timezone.now(),
        )
        document = None
        if invoice:
            document = Invoice.objects.create(
                opportunity=opportunity, quick_costing=quick, customer=self.customer,
                invoice_number=f"INV-STEP2-{opportunity.pk}",
                currency=quick.currency, invoice_region="BD" if local else "CA",
                invoice_market="bangladesh" if local else "canada",
                invoice_type="sewing_charge" if local else "sample" if quick.is_sampling else "bulk",
                subtotal=Decimal("100"), total_amount=Decimal("100"),
                paid_amount=Decimal(paid), deposit_percentage=Decimal("30"),
            )
        return opportunity, quick, document

    def quick_detail(self, quick, user=None):
        self.client.force_login(user or self.manager)
        return self.client.get(reverse("quick_costing_detail", args=[quick.pk]))

    def assert_handoff(self, opportunity, quick, user=None):
        response = self.quick_detail(quick, user)
        self.assertEqual(response.status_code, 200)
        target = reverse("opportunity_detail", args=[opportunity.pk]) + "#opp-production-readiness"
        self.assertContains(response, f'href="{target}">Review production readiness</a>')
        self.assertNotContains(response, f'action="{reverse("quick_costing_convert_to_production", args=[quick.pk])}"')
        return response

    def test_all_payment_states_use_one_canonical_release_and_preserve_payment_records(self):
        for mode in (QuickCosting.PRICING_FULL_PACKAGE, QuickCosting.PRICING_SAMPLE, QuickCosting.PRICING_CMT):
            for paid in ("0", "40", "100"):
                with self.subTest(mode=mode, paid=paid):
                    opportunity, quick, invoice = self.source(mode=mode, paid=paid)
                    self.assert_handoff(opportunity, quick)
                    release_url = reverse("production_from_opportunity", args=[opportunity.pk])
                    response = self.client.post(release_url, {"action": "release"})
                    self.assertEqual(response.status_code, 302)
                    order = ProductionOrder.objects.get(opportunity=opportunity)
                    self.assertEqual(order.source_quick_costing_id, quick.pk)
                    self.assertEqual(order.customer_id, self.customer.pk)
                    invoice.refresh_from_db()
                    self.assertEqual(invoice.paid_amount, Decimal(paid))
                    self.assertFalse(InvoicePayment.objects.filter(invoice=invoice).exists())
                    self.assertFalse(JournalEntry.objects.exists())
                    # A repeat action reuses the existing order rather than duplicating it.
                    self.assertEqual(self.client.post(release_url, {"action": "release"}).status_code, 302)
                    self.assertEqual(ProductionOrder.objects.filter(opportunity=opportunity).count(), 1)

    def test_pending_verification_remains_pending_after_release(self):
        opportunity, quick, invoice = self.source()
        pending = FinanceOperation.objects.create(
            operation_number="STEP2-PENDING-RECEIPT",
            operation_type=FinanceOperation.TYPE_CUSTOMER_PAYMENT,
            state=FinanceOperation.STATE_PENDING, transaction_date=timezone.localdate(),
            side="CA", currency="CAD", total_amount=Decimal("100"),
            rate_to_cad=1, rate_to_bdt=100, amount_cad=100, amount_bdt=10000,
            customer=self.customer, opportunity=opportunity, invoice=invoice,
            created_by=self.sales, modified_by=self.sales,
        )
        self.assert_handoff(opportunity, quick)
        response = self.client.post(reverse("production_from_opportunity", args=[opportunity.pk]), {"action": "release"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ProductionOrder.objects.filter(opportunity=opportunity).count(), 1)
        pending.refresh_from_db()
        invoice.refresh_from_db()
        self.assertEqual(pending.state, FinanceOperation.STATE_PENDING)
        self.assertEqual(invoice.paid_amount, 0)
        self.assertFalse(InvoicePayment.objects.exists())
        self.assertFalse(JournalEntry.objects.exists())

    def test_missing_invoice_or_commercial_approval_still_blocks_canonical_release(self):
        for blocker in ("invoice", "costing", "quotation"):
            with self.subTest(blocker=blocker):
                opportunity, quick, invoice = self.source(invoice=blocker != "invoice")
                if blocker == "costing":
                    QuickCosting.objects.filter(pk=quick.pk).update(status=QuickCosting.STATUS_SUBMITTED, approved_at=None)
                elif blocker == "quotation":
                    QuickCosting.objects.filter(pk=quick.pk).update(quotation_number="", quoted_at=None)
                # This is a review link, never an independent claim that release is allowed.
                self.assert_handoff(opportunity, quick)
                response = self.client.post(reverse("production_from_opportunity", args=[opportunity.pk]), {"action": "release"})
                self.assertEqual(response.status_code, 302)
                self.assertFalse(ProductionOrder.objects.filter(opportunity=opportunity).exists())

    def test_sales_without_release_permission_has_no_production_shortcut(self):
        opportunity, quick, _ = self.source()
        response = self.quick_detail(quick, self.sales)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Review production readiness</a>")
        self.assertEqual(self.client.post(reverse("production_from_opportunity", args=[opportunity.pk])).status_code, 403)
        self.assertFalse(ProductionOrder.objects.exists())

    def test_sales_with_production_access_sees_only_owned_opportunity_handoff(self):
        user = get_user_model().objects.create_user("step2-multi-role-sales")
        user.groups.add(
            Group.objects.get_or_create(name="Sales")[0],
            Group.objects.get_or_create(name="Production")[0],
        )
        opportunity, quick, _ = self.source()
        response = self.quick_detail(quick, user)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Review production readiness</a>")
        self.assertEqual(self.client.post(
            reverse("production_from_opportunity", args=[opportunity.pk]), {"action": "release"},
        ).status_code, 404)
        self.assertEqual(self.client.post(
            reverse("quick_costing_convert_to_production", args=[quick.pk]),
        ).status_code, 404)
        self.assertFalse(ProductionOrder.objects.filter(opportunity=opportunity).exists())
        Opportunity.objects.filter(pk=opportunity.pk).update(assigned_to=user)
        self.assert_handoff(opportunity, quick, user)

    def test_production_only_does_not_gain_costing_or_opportunity_permissions(self):
        opportunity, quick, _ = self.source()
        self.assertEqual(self.quick_detail(quick, self.production_only).status_code, 403)
        self.assertEqual(self.client.get(reverse("opportunity_detail", args=[opportunity.pk])).status_code, 403)

    def test_tarango_cannot_use_handoff_or_release_routes(self):
        tarango = get_user_model().objects.create_user("Tarango", pk=16)
        tarango.groups.add(Group.objects.get_or_create(name=RESTRICTED_PRODUCTION_GROUP)[0])
        opportunity, quick, _ = self.source()
        self.assertEqual(self.quick_detail(quick, tarango).status_code, 403)
        self.assertEqual(self.client.post(reverse("production_from_opportunity", args=[opportunity.pk]), {"action": "release"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("quick_costing_convert_to_production", args=[quick.pk])).status_code, 403)
        self.assertFalse(ProductionOrder.objects.exists())
