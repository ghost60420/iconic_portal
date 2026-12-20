"""Step 2D read-loading fidelity and full-request release budgets."""
from decimal import Decimal
from django.db.models import OuterRef
from django.test import TestCase
from crm.models import Customer, Invoice, QuickCosting
from crm.services.platform_tools import display_rows, display_rows_subquery


class DisplayLoadingTests(TestCase):
    def test_rows_preserve_field_types_values_order_and_related_caches(self):
        customer = Customer.objects.create(account_brand="Read-only batching fixture")
        quick = QuickCosting.objects.create(project_name="Batch fixture", quantity=7,
            selling_price_per_piece=Decimal("1234.56"))
        Invoice.objects.create(customer=customer, quick_costing=quick, invoice_number="DISPLAY-1",
            total_amount=Decimal("987654.32"), paid_amount=Decimal("123.45"))
        Invoice.objects.create(customer=customer, invoice_number="DISPLAY-2", total_amount=Decimal("0.01"))
        original = Invoice.objects.filter(customer=customer).select_related("customer", "quick_costing").order_by("-id")
        with self.assertNumQueries(1):
            parent = Customer.objects.annotate(rows=display_rows_subquery(
                Invoice.objects.filter(customer_id=OuterRef("pk")).select_related("customer", "quick_costing").order_by("-id")
            )).get(pk=customer.pk)
            loaded = display_rows(parent.rows, Invoice)
        for before, after in zip(original, loaded):
            for field in Invoice._meta.concrete_fields:
                self.assertEqual(getattr(after, field.attname), getattr(before, field.attname), field.attname)
                self.assertEqual(type(getattr(after, field.attname)), type(getattr(before, field.attname)), field.attname)
            with self.assertNumQueries(0):
                self.assertEqual(after.customer.account_brand, customer.account_brand)
                self.assertEqual(after.balance, before.balance)
                self.assertEqual(after.quick_costing.pk if after.quick_costing else None, before.quick_costing_id)
        empty = Customer.objects.create(account_brand="Empty")
        parent = Customer.objects.annotate(rows=display_rows_subquery(Invoice.objects.filter(customer_id=OuterRef("pk")))).get(pk=empty.pk)
        self.assertEqual(display_rows(parent.rows, Invoice), [])

from datetime import timedelta
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from crm.models import (CostingHeader, InvoicePayment, Opportunity, OpportunityTask,
    OrderLifecycle, ProductionOrder, ProductionStage, Shipment, RecentlyViewedRecord)
from crm.tests import test_opportunity_detail_performance as opportunity_fixture
from crm.tests import test_step2c_opening_preparation as opening_fixture


@override_settings(OPENAI_API_KEY="", FINANCIAL_CORE_WRITES_ENABLED=False)
class FullRequestBudgetTests(TestCase):
    setUpTestData = classmethod(opportunity_fixture.OpportunityDetailPerformanceTests.setUpTestData.__func__)

    def check_route(self, route, budget, args=(), params=None):
        cache.clear(); ContentType.objects.clear_cache()
        counts = []
        for temperature in ("cold", "warm"):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse(route, args=args), params or {})
            self.assertEqual(response.status_code, 200, route)
            self.assertLessEqual(len(queries), budget,
                f"{route} {temperature}: {len(queries)} > {budget}: " + "\n".join(q['sql'][:230] for q in queries))
            counts.append(len(queries))
        return counts

    def test_all_target_routes_cold_warm_and_after_related_row_growth(self):
        self.client.force_login(self.user)
        routes = [("opportunity_detail",8,(self.opportunity.pk,),{}),
                  ("invoice_view",8,(self.invoice.pk,),{}),
                  ("quick_costing_detail",8,(self.quick.pk,),{}),
                  ("invoice_payment_add",8,(self.invoice.pk,),{}),
                  ("invoice_list",6,(),{"q":"PERF"}),
                  ("customers_list",6,(),{"q":"performance"}),
                  ("lead_iconic_ai_brain_refresh",8,(self.lead.pk,),{}),
                  ("ai_operations_assistant",10,(),{"question":"Which customers are most profitable?"})]
        before = {route:self.check_route(route,budget,args,params) for route,budget,args,params in routes}
        for i in range(20):
            quick=QuickCosting.objects.create(opportunity=self.opportunity, project_name=f"Scaled {i}", created_by=self.user)
            Invoice.objects.create(customer=self.customer, quick_costing=quick, invoice_number=f"SCALED-{i}", total_amount=Decimal('19.99'))
            InvoicePayment.objects.create(invoice=self.invoice, payment_date=timezone.localdate(),amount=Decimal('0.01'),created_by=self.user)
            OpportunityTask.objects.create(opportunity=self.opportunity,title=f"Scaled task {i}")
            order=ProductionOrder.objects.create(opportunity=self.opportunity,title=f"Scaled order {i}",order_code=f"SCALED-{i}",bulk_deadline=timezone.localdate()-timedelta(days=2))
            ProductionStage.objects.create(order=order,stage_key='qc',planned_end=timezone.localdate()-timedelta(days=1))
            Shipment.objects.create(order=order,opportunity=self.opportunity)
        for route,budget,args,params in routes:
            with self.subTest(route=route):
                after=self.check_route(route,budget,args,params)
                self.assertLessEqual(after[1],before[route][1],route)

    def test_advanced_costing_and_lifecycle_use_same_detail_budgets(self):
        header=CostingHeader.objects.create(opportunity=self.opportunity,customer=self.customer,style_name='Advanced')
        Invoice.objects.filter(pk=self.invoice.pk).update(quick_costing=None,costing_header=header)
        OrderLifecycle.objects.create(customer=self.customer,lead=self.lead,opportunity=self.opportunity,invoice=self.invoice,costing=header,status='invoice')
        self.client.force_login(self.user)
        self.check_route('opportunity_detail',8,(self.opportunity.pk,))
        self.check_route('invoice_view',8,(self.invoice.pk,))
        self.check_route('quick_costing_detail',8,(self.quick.pk,))
        from crm.services.production_approval import _approval_snapshot
        from crm.services.order_lifecycle import build_lifecycle_profit_breakdown
        response=self.client.get(reverse('opportunity_detail',args=[self.opportunity.pk]))
        header.refresh_from_db()
        invoice=Invoice.objects.get(pk=self.invoice.pk)
        expected=_approval_snapshot(self.opportunity,header,invoice,invoice.invoice_type=='sample')
        self.assertEqual(response.context['production_readiness']['snapshot'],expected)
        expected_profit=build_lifecycle_profit_breakdown(OrderLifecycle.objects.get(invoice=self.invoice))
        response=self.client.get(reverse('invoice_view',args=[self.invoice.pk]))
        self.assertEqual(response.context['lifecycle_profit'],expected_profit)

    def test_empty_and_completed_production_records_stay_within_budget(self):
        from crm.models import ActualCostEntry, ExchangeRate, ProductReferenceImage
        from django.core.files.base import ContentFile
        from crm.tests.test_restricted_production_files import PNG
        from crm.services.order_lifecycle import build_lifecycle_profit_breakdown
        self.client.force_login(self.user)
        empty=Opportunity.objects.create(customer=self.customer)
        self.check_route('opportunity_detail',8,(empty.pk,))
        order=ProductionOrder.objects.create(opportunity=self.opportunity,customer=self.customer,title='Actual cost fixture',order_code='ACTUAL-COST')
        Invoice.objects.filter(pk=self.invoice.pk).update(order=order,currency='BDT',invoice_region='BD')
        life=OrderLifecycle.objects.create(customer=self.customer,opportunity=self.opportunity,invoice=self.invoice,production_order=order,status='production')
        Shipment.objects.create(order=order,opportunity=self.opportunity,customer=self.customer,status='delivered')
        ActualCostEntry.objects.create(production_order=order,opportunity=self.opportunity,item_name='Synthetic actual cost',actual_total_cost=Decimal('123.4567'))
        ExchangeRate.objects.create(cad_to_bdt=Decimal('87.654321'))
        for i in range(4):
            ProductReferenceImage.objects.create(opportunity=self.opportunity,caption=f'Reference {i}',image=ContentFile(PNG, name=f'image-{i}.png'),slot=i+1,uploaded_by=self.other)
        expected=build_lifecycle_profit_breakdown(OrderLifecycle.objects.select_related('invoice__quick_costing','production_order','costing','quotation','shipping_record').get(pk=life.pk))
        self.check_route('opportunity_detail',8,(self.opportunity.pk,))
        self.check_route('invoice_view',8,(self.invoice.pk,))
        response=self.client.get(reverse('invoice_view',args=[self.invoice.pk]))
        self.assertEqual(response.context['lifecycle_profit'],expected)
        # Preserve the lifecycle's explicit latest-ID tie break, independently
        # from the invoice display helper's existing rate ordering.
        ExchangeRate.objects.create(cad_to_bdt=Decimal('99.123456'))
        ExchangeRate.objects.update(updated_at=timezone.now())
        Invoice.objects.filter(pk=self.invoice.pk).update(currency='CAD')
        expected=build_lifecycle_profit_breakdown(OrderLifecycle.objects.get(pk=life.pk))
        response=self.client.get(reverse('invoice_view',args=[self.invoice.pk]))
        self.assertEqual(response.context['lifecycle_profit'],expected)
        # A linked shipment also renders its existing order label without a lazy read.
        life.shipping_record=Shipment.objects.get(order=order);life.save(update_fields=['shipping_record'])
        self.check_route('invoice_view',8,(self.invoice.pk,))

    def test_recent_history_upsert_retention_and_user_isolation(self):
        from crm.services.platform_tools import track_recent_record
        from django.test import RequestFactory
        request=RequestFactory().get('/');request.user=self.user
        # Drive the normal detail view, including a first visit and an update.
        self.client.force_login(self.user)
        self.check_route('opportunity_detail',8,(self.opportunity.pk,))
        self.assertEqual(RecentlyViewedRecord.objects.filter(user=self.user,object_id=self.opportunity.pk,record_type='Opportunity').count(),1)
        for i in range(23):
            obj=Opportunity.objects.create(customer=self.customer,lead=self.lead)
            self.client.get(reverse('opportunity_detail',args=[obj.pk]))
        self.assertEqual(RecentlyViewedRecord.objects.filter(user=self.user).count(),20)
        self.client.force_login(self.other)
        self.client.get(reverse('opportunity_detail',args=[self.opportunity.pk]))
        self.assertEqual(RecentlyViewedRecord.objects.filter(user=self.other).count(),1)
        self.assertEqual(RecentlyViewedRecord.objects.filter(user=self.user).count(),20)


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False)
class OpeningBudgetTests(TestCase):
    setUpTestData=classmethod(opening_fixture.OpeningPreparationTests.setUpTestData.__func__)
    setUp=opening_fixture.OpeningPreparationTests.setUp
    user=opening_fixture.OpeningPreparationTests.user
    exception=opening_fixture.OpeningPreparationTests.exception
    evidence=opening_fixture.OpeningPreparationTests.evidence
    check_route=FullRequestBudgetTests.check_route

    def test_opening_screen_cold_warm_for_finance_and_ceo(self):
        for user in (self.ceo,self.finance):
            self.client.force_login(user)
            self.check_route('financial_exception_detail',8,(self.exception_record.pk,),{'opening':'bank'})
            self.check_route('financial_exception_detail',8,(self.exception_record.pk,))

class DisplayEquivalenceTests(TestCase):
    setUpTestData=classmethod(opportunity_fixture.OpportunityDetailPerformanceTests.setUpTestData.__func__)

    def test_navigation_fallback_matches_existing_resolution(self):
        from crm.services.workflow_visibility import workflow_display_annotations, build_workflow_visibility_context
        order=ProductionOrder.objects.create(opportunity=self.opportunity,customer=self.customer,title='Parity order',order_code='PARITY')
        Shipment.objects.create(opportunity=self.opportunity,order=order,customer=self.customer,status='delivered')
        CostingHeader.objects.create(opportunity=self.opportunity,customer=self.customer,style_name='Parity advanced')
        original=build_workflow_visibility_context('opportunity',user=self.user,opportunity=Opportunity.objects.select_related('lead','customer').get(pk=self.opportunity.pk))
        loaded=Opportunity.objects.select_related('lead','customer').annotate(**workflow_display_annotations()).get(pk=self.opportunity.pk)
        optimized=build_workflow_visibility_context('opportunity',user=self.user,opportunity=loaded)
        for key in ('workflow_nav_items','workflow_order_summary','workflow_timeline_steps'):
            self.assertEqual(optimized[key],original[key],key)

    def test_ai_batch_matches_original_money_and_country_helpers(self):
        from crm.services import ai_operations_assistant as ai
        flags=ai._access_flags(self.user);today=timezone.localdate()
        Invoice.objects.create(customer=self.customer,invoice_number='PARITY-BDT',invoice_region='BD',currency='BDT',total_amount=Decimal('8754321.99'),sewing_charge=Decimal('8754300.23'),paid_amount=Decimal('0.01'),issue_date=today,due_date=today-timedelta(days=1))
        qs=Invoice.objects.exclude(status='cancelled')
        display=ai._invoice_display_batch(self.user,flags,today,qs)
        for helper,args in ((ai._invoice_metrics,(flags,today)),(ai._top_customer_this_month,(flags,today)),(ai._most_profitable_invoice,(flags,))):
            self.assertEqual(helper(*args,invoice_qs=qs,display=display),helper(*args,invoice_qs=qs))
        self.assertEqual(display['low_margin'][0].ai_profit,ai._low_margin_query(qs)[0].ai_profit)

    def test_cached_profile_does_not_override_explicit_different_user(self):
        from crm.services.employee_identity import resolve_employee_identity
        selected=get_user_model().objects.select_related('employee_profile').get(pk=self.user.pk)
        self.assertEqual(resolve_employee_identity(user_id=self.other.pk,assigned_user=selected)['user_id'],self.other.pk)


class EmptySummaryTests(TestCase):
    def test_empty_local_sewing_summary_preserves_zero_and_unknown_cost(self):
        from crm.services.local_sewing import summarize_local_sewing_orders
        for queryset in (ProductionOrder.objects.all(), ProductionOrder.objects.none()):
            result = summarize_local_sewing_orders(queryset)
            self.assertEqual(result["order_count"], 0)
            self.assertEqual(result["total_sewing_revenue"], Decimal("0.00"))
            self.assertIsNone(result["total_sewing_cost"])
            self.assertIsNone(result["profit"])
