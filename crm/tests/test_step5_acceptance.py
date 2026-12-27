"""Step 5 read-path budgets and five-role acceptance, isolated synthetic data only."""
import json
import time
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from crm.models import (ActualCostEntry, CostingHeader, CostingLineItem, CostSheet,
    Customer, Invoice, Lead, LeadComment, Opportunity, OrderLifecycle,
    ProductionOrder, ProductionOrderLine, ProductionStage, Shipment, ProductionProgressPhoto,
    ProductionOrderAttachment)
from crm.models_access import UserAccess
from crm.services.restricted_production import RESTRICTED_PRODUCTION_GROUP


class Step5ProductionLoadingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.roles = {'ceo': users.objects.create_superuser('step5-ceo', password='test')}
        for role, group in (('sales', 'Sales'), ('finance', 'Finance'),
                            ('production_manager', 'Production'), ('restricted', RESTRICTED_PRODUCTION_GROUP)):
            user = users.objects.create_user('step5-' + role, **({'pk': 16} if role == 'restricted' else {}))
            user.groups.add(Group.objects.get_or_create(name=group)[0])
            cls.roles[role] = user
        UserAccess.objects.update_or_create(user=cls.roles['restricted'], defaults={'can_production': True})
        cls.customer = Customer.objects.create(account_brand='Synthetic Step 5 customer')
        cls.lead = Lead.objects.create(account_brand='Synthetic Step 5 lead', customer=cls.customer, assigned_to=cls.roles['sales'])
        cls.opportunity = Opportunity.objects.create(lead=cls.lead, customer=cls.customer, stage='Proposal', moq_units=100)
        cls.costing = CostingHeader.objects.create(opportunity=cls.opportunity, customer=cls.customer,
            style_name='Step 5 approved style', order_quantity=100, currency='CAD', manual_fob_per_piece=Decimal('25'), status='approved')
        CostingLineItem.objects.create(costing=cls.costing, category='fabric', item_name='Synthetic fabric',
            uom='piece', unit_price=Decimal('10'), consumption_value=Decimal('1'))
        cls.sheet = CostSheet.objects.create(opportunity=cls.opportunity, currency='CAD', target_quantity=100)
        cls.order = ProductionOrder.objects.create(title='Synthetic Step 5 order', opportunity=cls.opportunity,
            lead=cls.lead, customer=cls.customer, costing_header=cls.costing, cost_sheet_active=cls.sheet,
            assigned_production_manager=cls.roles['production_manager'], qty_total=100)
        cls.restricted_order = ProductionOrder.objects.create(title='Synthetic restricted order', assigned_production_manager=cls.roles['restricted'])
        for order in (cls.order, cls.restricted_order):
            for key, label in ProductionStage.STAGE_CHOICES:
                ProductionStage.objects.get_or_create(order=order, stage_key=key, defaults={'display_name': label})
        cls.invoice = Invoice.objects.create(order=cls.order, customer=cls.customer, costing_header=cls.costing,
            invoice_number='STEP5-TEST-001', currency='CAD', total_amount=Decimal('2500'))
        cls.lifecycle = OrderLifecycle.objects.create(production_order=cls.order, opportunity=cls.opportunity,
            customer=cls.customer, lead=cls.lead, costing=cls.costing, quotation=cls.costing, invoice=cls.invoice)
        ActualCostEntry.objects.create(production_order=cls.order, opportunity=cls.opportunity,
            cost_sheet=cls.sheet, item_name='Synthetic actual', actual_total_cost=Decimal('100'), section='fabric')
        cls.grow(1)

    @classmethod
    def grow(cls, count):
        for index in range(count):
            ProductionOrderLine.objects.create(order=cls.order, line_no=index + 1, style_name='Synthetic style ' + str(index))
            Shipment.objects.create(order=cls.order, customer=cls.customer, opportunity=cls.opportunity,
                tracking_number='STEP5-' + str(index), ship_date=timezone.localdate(), status='delivered')
            LeadComment.objects.create(production=cls.order, author_user=cls.roles['ceo'], content='Synthetic production note ' + str(index))

    def measure(self, role, panel='', order=None):
        self.client.force_login(self.roles[role])
        cache.clear()
        ContentType.objects.clear_cache()
        samples = []
        for mode in ('cold', 'warm'):
            with CaptureQueriesContext(connection) as queries:
                start = time.perf_counter()
                response = self.client.get(reverse('production_detail', args=[(order or self.order).pk]),
                                           {'production_panel': panel} if panel else {})
                duration = round((time.perf_counter() - start) * 1000, 2)
            samples.append((mode, len(queries), duration))
            self.assertEqual(response.status_code, 200, (role, panel))
            self.assertLessEqual(len(queries), 8, (role, panel, mode, [q['sql'].split(' FROM ')[-1][:130] for q in queries]))
        print('STEP5_METRIC', json.dumps({'role': role, 'panel': panel or 'initial', 'samples': samples}), flush=True)
        return response

    def test_five_roles_initial_cold_and_warm(self):
        for role in self.roles:
            with self.subTest(role=role):
                self.measure(role, order=self.restricted_order if role == 'restricted' else self.order)

    def test_optional_sections_cold_and_warm(self):
        for panel in ('order', 'materials', 'files', 'shipping', 'invoices', 'source', 'finance', 'costing', 'workflow', 'activity'):
            with self.subTest(panel=panel):
                self.measure('ceo', panel)

    def test_growth_does_not_increase_queries(self):
        self.grow(30)
        for index in range(30):
            Invoice.objects.create(order=self.order, customer=self.customer, invoice_number=f'STEP5-GROW-{index}',
                currency='CAD', total_amount=10)
            ProductionOrderAttachment.objects.create(order=self.order, file=f'production/test-{index}.pdf')
            ProductionProgressPhoto.objects.create(order=self.order, stage='sewing', image=f'production/test-{index}.jpg')
        for panel in ('', 'order', 'files', 'shipping', 'invoices', 'costing', 'workflow', 'activity'):
            with self.subTest(panel=panel):
                self.measure('ceo', panel)

    def test_audit_actor_names_missing_profiles_and_growth_are_bounded(self):
        from crm.models import CRMAuditLog, EmployeeProfile
        from crm.services.employee_profiles import employee_display_name

        actors = []
        for index in range(12):
            # Legacy users can lack profiles; bulk insertion avoids the modern
            # automatic profile signal in this isolated regression fixture.
            actor = get_user_model()(username=f'step5-audit-{index}',
                first_name='Audit', last_name=f'Actor {index}')
            get_user_model().objects.bulk_create([actor])
            if index % 3 == 0:
                EmployeeProfile.objects.create(user=actor, display_name=f'Display Actor {index}')
            elif index % 3 == 1:
                EmployeeProfile.objects.create(user=actor, display_name='')
            actors.append(actor)
        expected_names = [employee_display_name(actor) for actor in actors]
        audit_rows = [CRMAuditLog.objects.create(actor=actor, module='production',
            record_id=str(self.order.pk), action_type=CRMAuditLog.ACTION_UPDATED,
            field_name='notes', new_value=f'Audit content {index}')
            for index, actor in enumerate(actors)]
        original_rows = list(CRMAuditLog.objects.values())
        for role in ('ceo', 'sales', 'finance', 'production_manager'):
            response = self.measure(role, 'activity')
            for name in expected_names:
                self.assertContains(response, name)
            if role == 'ceo':
                # Step 10C.2 keeps the single shared note feed in the expanded
                # initial right-hand rail, not duplicated in optional history.
                self.assertNotContains(response, 'Synthetic production note 0')
                initial = self.measure(role)
                self.assertContains(initial, 'Synthetic production note 0', count=1)
                self.assertContains(initial, 'data-m10-inline="true"', count=1)
            self.assertEqual(list(CRMAuditLog.objects.values()), original_rows)

        # The existing twelve-entry timeline limit must bound both SQL and output.
        CRMAuditLog.objects.bulk_create([
            CRMAuditLog(actor=actors[index % len(actors)], module='production',
                record_id=str(self.order.pk), action_type=CRMAuditLog.ACTION_UPDATED,
                new_value=f'Older synthetic activity {index}') for index in range(120)])
        CRMAuditLog.objects.exclude(pk__in=[row.pk for row in audit_rows]).update(
            created_at=timezone.now() - timezone.timedelta(days=1))
        response = self.measure('ceo', 'activity')
        self.assertNotContains(response, 'Older synthetic activity')
        for name in expected_names:
            self.assertContains(response, name)

    def test_display_name_uses_loaded_missing_profile_without_query(self):
        from crm.services.employee_profiles import employee_display_name

        actor = get_user_model()(username='audit-no-profile', first_name='Missing', last_name='Profile')
        get_user_model().objects.bulk_create([actor])
        actor = get_user_model().objects.select_related('employee_profile').get(pk=actor.pk)
        cache.clear()
        with self.assertNumQueries(0):
            self.assertEqual(employee_display_name(actor), 'Missing Profile')
            self.assertEqual(employee_display_name(None), 'System')

    def test_sparse_linked_and_local_orders_have_no_hidden_query_growth(self):
        OrderLifecycle.objects.all().delete()
        Invoice.objects.filter(order=self.order).delete()
        Shipment.objects.filter(order=self.order).delete()
        for panel in ('', 'workflow', 'costing', 'activity'):
            with self.subTest(panel=panel):
                self.measure('ceo', panel)
        ProductionOrder.objects.filter(pk=self.order.pk).update(order_type='sewing_charge', factory_location='bd')
        self.measure('ceo')
        self.measure('ceo', 'finance')

    def test_each_role_rechecks_optional_access_and_assignment(self):
        for role in ('ceo', 'sales', 'finance', 'production_manager'):
            self.client.force_login(self.roles[role])
            for panel in ('order', 'materials', 'files', 'shipping', 'invoices', 'source', 'workflow', 'activity'):
                with self.subTest(role=role, panel=panel):
                    self.measure(role, panel)
        other = ProductionOrder.objects.create(title='Unassigned synthetic order')
        for role in ('sales', 'production_manager'):
            self.client.force_login(self.roles[role])
            for panel in ('', 'order', 'invoices', 'activity'):
                self.assertEqual(self.client.get(reverse('production_detail', args=[other.pk]), {'production_panel': panel}).status_code, 404)

    def test_initial_shipment_summary_preserves_status_and_delivery_information(self):
        from crm.services.production_operational_status import get_production_operational_status
        from crm.views import _production_lifecycle_banner
        for status in ('planned', 'booked', 'cancelled', 'shipped', 'out_for_delivery', 'delivered'):
            for kind in ('sample', 'bulk', 'remake'):
                Shipment.objects.create(order=self.order, status=status, shipment_type=kind, ship_date=timezone.localdate())
        expected_status = get_production_operational_status(ProductionOrder.objects.get(pk=self.order.pk))
        expected_banner = _production_lifecycle_banner(self.order.shipments.order_by('-ship_date', '-created_at'))
        response = self.measure('ceo')
        self.assertEqual(response.context['operational_status'], expected_status)
        self.assertEqual(response.context['production_lifecycle_banner'], expected_banner)
        self.assertLessEqual(len(response.context['shipments']), 18)

    def test_optional_reads_do_not_write_business_or_financial_records(self):
        self.client.force_login(self.roles['ceo'])
        for panel in ('order', 'materials', 'files', 'shipping', 'invoices', 'source', 'finance', 'costing', 'workflow', 'activity'):
            with CaptureQueriesContext(connection) as queries:
                self.client.get(reverse('production_detail', args=[self.order.pk]), {'production_panel': panel})
            self.assertFalse(any(q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for q in queries), panel)

    def test_restricted_assignment_and_supplemental_permissions(self):
        self.client.force_login(self.roles['restricted'])
        self.assertEqual(self.client.get(reverse('production_detail', args=[self.order.pk])).status_code, 404)
        for panel in ('order', 'materials', 'files', 'shipping', 'invoices', 'source', 'finance', 'costing', 'workflow', 'activity', 'unknown'):
            self.assertEqual(self.client.get(reverse('production_detail', args=[self.restricted_order.pk]), {'production_panel': panel}).status_code, 403)
        ProductionOrder.objects.filter(pk=self.restricted_order.pk).update(assigned_production_manager=None)
        self.assertEqual(self.client.get(reverse('production_detail', args=[self.restricted_order.pk])).status_code, 404)

    def test_read_path_preserves_variance_and_profit_formulas(self):
        from crm.services.costing import build_variance_report
        from crm.services.order_lifecycle import build_lifecycle_profit_breakdown
        expected_variance = build_variance_report(self.sheet, self.order)
        expected_profit = build_lifecycle_profit_breakdown(self.lifecycle)
        self.client.force_login(self.roles['ceo'])
        response = self.client.get(reverse('production_detail', args=[self.order.pk]), {'production_panel': 'costing'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['variance_report'], expected_variance)
        self.assertEqual(response.context['lifecycle_profit'], expected_profit)
