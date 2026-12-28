"""Finance presentation keeps authorization, review controls and bounded reads."""
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
import json
import tempfile
import time

from django.apps import apps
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
    EmployeeProfile, FinanceOperation, FinancialAuditEvent, FinancialDocument,
    FinancialPeriod, Invoice, InvoicePayment, JournalEntry, JournalLine,
    ProductionOrder,
)
from crm.tests import test_finance_operations as fixture


class _Controls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = []
        self.textareas = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'input':
            self.inputs.append(dict(attrs))
        elif tag == 'textarea':
            self.textareas.append(dict(attrs))


@override_settings(
    OPENAI_API_KEY='', FINANCIAL_CORE_WRITES_ENABLED=False,
    FINANCIAL_CORE_REPORTING_ACTIVE=False, FINANCIAL_BANK_TRACKING_ENABLED=False,
    FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False,
    FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False,
)
class FinanceUIRegressionTests(TestCase):
    # Reuse fixture setup/helpers without inheriting its unrelated test methods.
    setUpTestData = classmethod(fixture.FinanceOperationsTests.setUpTestData.__func__)
    user = fixture.FinanceOperationsTests.user
    operation = fixture.FinanceOperationsTests.operation
    evidence = fixture.FinanceOperationsTests.evidence

    def setUp(self):
        media = tempfile.TemporaryDirectory(prefix='iconic-finance-ui-')
        self.addCleanup(media.cleanup)
        settings = override_settings(MEDIA_ROOT=media.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.ceo = self.user('finance-ui-ceo', 'CEO', ca=True, bd=True)
        self.finance = self.user('finance-ui-finance', 'Finance', ca=True, bd=True)
        self.sales = self.user('finance-ui-sales', 'Sales', ca=False, bd=False)
        self.pm = self.user('finance-ui-production', 'Production', side='BD', ca=False, bd=True)
        self.pm.groups.add(Group.objects.get_or_create(name='Production Manager')[0])
        self.restricted = get_user_model().objects.create_user(pk=16, username='finance-ui-restricted')
        self.restricted.groups.add(Group.objects.get_or_create(name='Assigned Production Only')[0])
        self.roles = {'ceo': self.ceo, 'finance': self.finance, 'sales': self.sales,
                      'production_manager': self.pm, 'restricted': self.restricted}
        self.expense = self.operation(
            FinanceOperation.TYPE_COMPANY_EXPENSE, amount='123.45', actor=self.ceo,
            amount_before_tax=Decimal('123.45'), expense_category=self.office_rent,
            department=self.department, supplier=self.supplier, from_account=self.bank,
            reference='SYNTHETIC-UI-EXPENSE',
            details={'payment_status': 'UNPAID', 'due_date': '2026-03-01'},
        )
        # Read-only page fixtures; no journal is posted for either record.
        self.sales_payment = FinanceOperation.objects.create(
            operation_number='SYNTHETIC-UI-PAYMENT', operation_type='CUSTOMER_PAYMENT',
            transaction_date=date(2026, 2, 15), side='CA', currency='CAD',
            total_amount=Decimal('25'), customer=self.customer, to_account=self.bank,
            rate_to_cad=Decimal('1'), rate_to_bdt=Decimal('100'),
            amount_cad=Decimal('25'), amount_bdt=Decimal('2500'),
            created_by=self.sales, submitted_by=self.sales, state='PENDING',
            business_purpose='Isolated payment presentation only',
        )
        self.production_cost = FinanceOperation.objects.create(
            operation_number='SYNTHETIC-UI-PRODUCTION', operation_type='PRODUCTION_COST',
            transaction_date=date(2026, 2, 15), side='BD', currency='BDT',
            total_amount=Decimal('500'), production_order=self.production_order,
            rate_to_cad=Decimal('0.01'), rate_to_bdt=Decimal('1'),
            amount_cad=Decimal('5'), amount_bdt=Decimal('500'),
            from_account=self.bd_bank, created_by=self.pm, submitted_by=self.pm,
            state='PENDING', business_purpose='Isolated cost presentation only',
        )

    def protected_rows(self):
        models = [FinanceOperation, FinancialAuditEvent, FinancialDocument,
                  FinancialPeriod, Invoice, InvoicePayment, JournalEntry,
                  JournalLine, ProductionOrder, EmployeeProfile,
                  self.ceo.access.__class__, get_user_model().groups.through,
                  get_user_model().user_permissions.through, Group.permissions.through]
        # Reference metadata must also remain untouched by presentation GETs.
        models.extend(model for model in apps.get_app_config('crm').get_models()
                      if model._meta.model_name in ('financialreferencesequence', 'financialdisplayreference'))
        return {model._meta.label: list(model.objects.order_by('pk').values()) for model in models}

    def measure(self, role, route, *, args=(), params=None, budget=8):
        self.client.force_login(self.roles[role])
        cache.clear()
        ContentType.objects.clear_cache()
        rows = []
        for mode in ('cold', 'warm'):
            with CaptureQueriesContext(connection) as queries:
                started = time.perf_counter()
                response = self.client.get(reverse(route, args=args), params or {})
                elapsed = round((time.perf_counter() - started) * 1000, 2)
            self.assertEqual(response.status_code, 200)
            rows.append({'mode': mode, 'queries': len(queries), 'ms': elapsed})
            if len(queries) > budget:
                print('FINANCE_UI_OVER_BUDGET_SQL', json.dumps({
                    'role': role, 'route': route, 'mode': mode,
                    'sql': [row['sql'] for row in queries],
                }))
        print('FINANCE_UI_PERFORMANCE', json.dumps({'role': role, 'route': route,
              'budget': budget, 'samples': rows}))
        self.assertTrue(all(row['queries'] <= budget for row in rows), rows)
        return response, [row['queries'] for row in rows]

    def test_self_approval_confirmation_stays_required_and_unconfirmed_post_is_rejected(self):
        self.client.force_login(self.ceo)
        url = reverse('finance_operation_review', args=[self.expense.pk, 'approve'])
        response = self.client.get(url)
        self.assertContains(response, 'Privileged self-approval')
        self.assertContains(response, 'permanently recorded')
        self.assertContains(response, 'ops-confirm-check')
        controls = _Controls(response.content.decode())
        checkboxes = [field for field in controls.inputs if field.get('name') == 'confirm_self_approval']
        self.assertEqual(len(checkboxes), 1)
        self.assertEqual(checkboxes[0]['type'], 'checkbox')
        self.assertEqual(checkboxes[0]['value'], 'yes')
        self.assertIn('required', checkboxes[0])
        self.assertNotIn('checked', checkboxes[0])
        self.assertNotIn('disabled', checkboxes[0])
        self.assertIn('required', next(field for field in controls.textareas if field.get('name') == 'notes'))
        before = self.protected_rows()
        response = self.client.post(url, {'notes': 'Isolated request without self-approval confirmation.'})
        self.assertContains(response, 'Second confirmation is required')
        self.assertEqual(self.protected_rows(), before)

    def test_detail_retains_all_fields_and_authorized_account_evidence_access(self):
        self.evidence(self.expense, 'synthetic-finance-ui.txt')
        self.client.force_login(self.ceo)
        response = self.client.get(reverse('finance_operation_detail', args=[self.expense.pk]))
        for label in ('Date', 'Amount', 'Department', 'Customer', 'Supplier', 'Reference',
                      'Risk', 'Created By', 'Submitted By', 'Approved By', 'Approved On',
                      'Self Approval', 'Posted By', 'Posted On', 'Payment Account', 'Supporting Document'):
            self.assertContains(response, f'<small>{label}</small>', html=True)
        self.assertContains(response, self.expense.get_side_display())
        self.assertContains(response, 'CAD 123.45')
        self.assertContains(response, self.bank.name)
        self.assertContains(response, self.department.name)
        self.assertContains(response, self.supplier.name)
        self.assertContains(response, 'SYNTHETIC-UI-EXPENSE')
        self.assertContains(response, 'Attached')
        self.assertContains(response, reverse('financial_document_download', args=[self.expense.documents.get().pk]))
        self.assertContains(response, 'Audit History')

    def test_five_role_access_and_bank_masking_remain_unchanged(self):
        expected = {
            'ceo': (200, 200, 200, 200),
            'finance': (200, 200, 200, 200),
            'sales': (200, 404, 404, 404),
            'production_manager': (200, 404, 404, 404),
            'restricted': (403, 403, 403, 403),
        }
        routes = [('finance_operations_center', ()),
                  ('finance_operation_detail', (self.expense.pk,)),
                  ('finance_operation_review', (self.expense.pk, 'approve')),
                  ('finance_approval_center', ())]
        for role, user in self.roles.items():
            self.client.force_login(user)
            before = self.protected_rows()
            for (route, args), status in zip(routes, expected[role]):
                with self.subTest(role=role, route=route):
                    response = self.client.get(reverse(route, args=args))
                    self.assertEqual(response.status_code, status)
                    if status != 200:
                        self.assertNotContains(response, 'SYNTHETIC-UI-EXPENSE', status_code=status)
            self.assertEqual(self.protected_rows(), before)
        for user, operation in ((self.sales, self.sales_payment), (self.pm, self.production_cost)):
            self.client.force_login(user)
            response = self.client.get(reverse('finance_operation_detail', args=[operation.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.context['can_view_bank_accounts'])
            self.assertContains(response, '<small>Payment Account</small><strong>Restricted</strong>', html=True)
            self.assertNotContains(response, self.bank.name)
            self.assertNotContains(response, self.bd_bank.name)
            self.assertNotContains(response, 'Confirm Self-Approval')

    def test_detail_review_center_and_filtered_lists_meet_cold_warm_budgets(self):
        cases = [('finance_operation_detail', (self.expense.pk,), {}, 8),
                 ('finance_operation_review', (self.expense.pk, 'approve'), {}, 8),
                 ('finance_posting_preview', (self.expense.pk,), {}, 8),
                 ('finance_operations_center', (), {'side': 'CA'}, 10),
                 ('finance_approval_center', (), {'side': 'CA', 'currency': 'CAD'}, 6),
                 ('finance_today_activity', (), {'side': 'CA', 'currency': 'CAD'}, 6)]
        for role in ('ceo', 'finance'):
            for route, args, params, budget in cases:
                with self.subTest(role=role, route=route):
                    self.measure(role, route, args=args, params=params, budget=budget)

    def test_distinct_audit_actors_and_missing_profiles_add_no_queries_or_get_writes(self):
        self.client.force_login(self.ceo)
        before = self.protected_rows()
        _, initial_counts = self.measure('ceo', 'finance_operation_detail', args=[self.expense.pk])
        self.assertEqual(self.protected_rows(), before)
        content_type = ContentType.objects.get_for_model(FinanceOperation, for_concrete_model=False)
        for index in range(25):
            if index % 2:
                # A legacy user without a profile: bulk_create intentionally skips profile signals in this isolated fixture.
                actor = get_user_model().objects.bulk_create([get_user_model()(username=f'finance-ui-audit-{index}', first_name=f'Actor {index}')])[0]
            else:
                actor = get_user_model().objects.create_user(username=f'finance-ui-audit-{index}', first_name=f'Actor {index}')
            FinancialAuditEvent.objects.create(
                content_type=content_type, object_id=self.expense.pk, actor=actor,
                action='EVIDENCE_REQUIRED', reason=f'Isolated audit reason {index}',
                after_value={'role': 'Finance'},
            )
        before = self.protected_rows()
        response, grown_counts = self.measure('ceo', 'finance_operation_detail', args=[self.expense.pk])
        self.assertEqual(grown_counts, initial_counts)
        self.assertContains(response, 'Isolated audit reason 24')
        self.assertEqual(self.protected_rows(), before)
        self.assertFalse(JournalEntry.objects.filter(source_key__startswith='FINANCE-OPERATION:').exists())

    def test_independent_reviewer_and_payment_controls_do_not_offer_self_approval(self):
        self.client.force_login(self.finance)
        for operation in (self.expense, self.sales_payment):
            response = self.client.get(reverse('finance_operation_review', args=[operation.pk, 'approve']))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'name="confirm_self_approval"')
            if operation.operation_type == 'CUSTOMER_PAYMENT':
                self.assertContains(response, 'Verify that the money has arrived in the receiving account.')
        self.assertEqual(JournalLine.objects.count(), 0)

    def test_display_and_original_reference_search_preserve_permissions_and_pagination(self):
        from crm.services.financial_references import ensure_financial_reference
        from datetime import timedelta
        reference = ensure_financial_reference(self.expense).reference
        original = self.expense.operation_number
        FinanceOperation.objects.filter(pk=self.expense.pk).update(created_at=timezone.now() - timedelta(days=40))
        self.client.force_login(self.ceo)
        for term in (reference, original, self.expense.reference):
            if not term:
                continue
            response = self.client.get(reverse('finance_today_activity'), {'q': term})
            self.assertContains(response, reference)
            self.assertEqual([row.pk for row in response.context['page']], [self.expense.pk])
        before = self.protected_rows()
        for role in ('sales', 'production_manager', 'restricted'):
            self.client.force_login(self.roles[role])
            response = self.client.get(reverse('finance_today_activity'), {'q': reference})
            # The search box may echo the user-supplied term; the protected result must not be returned.
            if response.status_code == 200:
                self.assertNotIn(self.expense.pk, [row.pk for row in response.context['page']])
                self.assertNotContains(response, 'href="' + reverse('finance_operation_detail', args=[self.expense.pk]) + '"')
            else:
                self.assertIn(response.status_code, (403, 404))
        self.assertEqual(self.protected_rows(), before)
        self.client.force_login(self.ceo)
        for page in ('2', '-1', 'invalid', '99999'):
            response = self.client.get(reverse('finance_today_activity'), {'q': reference, 'page': page})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, reference)

    def test_list_pagination_and_distinct_actor_growth_remain_bounded(self):
        from crm.services.financial_references import ensure_financial_reference
        from datetime import date
        # Distinct users/records exercise joins and 50-row pagination, not a repeated single actor.
        for index in range(65):
            actor = get_user_model().objects.bulk_create([get_user_model()(username=f'list-actor-{index}')])[0]
            operation = FinanceOperation.objects.create(operation_number=f'ISOLATED-GROWTH-{index}',
                operation_type='COMPANY_EXPENSE', transaction_date=date(2026, 12, 27), side='CA',
                currency='CAD', total_amount=1, rate_to_cad=1, rate_to_bdt=100, amount_cad=1, amount_bdt=100,
                created_by=actor, submitted_by=actor, state=FinanceOperation.STATE_PENDING)
            ensure_financial_reference(operation)
        for route in ('finance_approval_center', 'finance_today_activity'):
            response, _ = self.measure('ceo', route, params={'q': 'ISOLATED-GROWTH'}, budget=6)
            self.assertEqual(len(response.context['page']), 50)
            response = self.client.get(reverse(route), {'q': 'ISOLATED-GROWTH', 'page': 2})
            self.assertEqual(len(response.context['page']), 15)

    def test_legacy_reference_search_pages_meet_search_budget(self):
        for route in ('financial_expense_center', 'financial_supplier_center', 'financial_payroll', 'financial_general_ledger'):
            self.measure('ceo', route, params={'q': 'ISOLATED-MISSING-REFERENCE'}, budget=6)
