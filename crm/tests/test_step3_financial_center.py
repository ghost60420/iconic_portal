"""Local Step 3 UI contracts, permission scopes and payment draft safety."""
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
from crm.models import FinanceOperation, InvoicePayment, JournalEntry, JournalLine, Opportunity, Invoice
from crm.tests import test_invoice_payment_live_fix as payment_fixture
from crm.services.finance_operations import review_operation, FinanceOperationError
from crm.services.chart_of_accounts import prepare_prospective_canadian_banks


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
                   FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False,
                   FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class FinancialCenterStep3Tests(TestCase):
    setUpTestData=classmethod(payment_fixture.InvoicePaymentLiveFixTests.setUpTestData.__func__)
    invoice=payment_fixture.InvoicePaymentLiveFixTests.invoice
    issued_invoice=payment_fixture.InvoicePaymentLiveFixTests.issued_invoice
    payment_data=payment_fixture.InvoicePaymentLiveFixTests.payment_data

    def setUp(self):
        self.sales=self.employee
        self.sales.groups.add(Group.objects.get_or_create(name='Sales')[0])
        self.sales.access.role='CA';self.sales.access.save()
        self.finance=get_user_model().objects.create_user(username='step3-finance')
        self.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        self.finance.access.role='CA';self.finance.access.can_accounting_ca=True;self.finance.access.can_accounting_bd=False;self.finance.access.save()
        self.owned=self.invoice('STEP3-PAYMENT',total='100')
        self.owned.opportunity=Opportunity.objects.create(assigned_to=self.sales,customer=self.customer)
        self.owned.customer_po_number='CUSTOMER-PO-STEP3';self.owned.save()
        self.client.force_login(self.ceo)

    def budget(self,route,budget,args=(),params=None):
        cache.clear();ContentType.objects.clear_cache();counts=[]
        for label in ('cold','warm'):
            with CaptureQueriesContext(connection) as queries:
                response=self.client.get(reverse(route,args=args),params or {})
            self.assertEqual(response.status_code,200,(route,response.status_code))
            self.assertLessEqual(len(queries),budget,(route,label,len(queries),[q['sql'][:100] for q in queries]))
            counts.append(len(queries))
        return counts

    def test_current_actions_and_existing_permission_filtered_navigation(self):
        prepare_prospective_canadian_banks(actor=self.ceo,dry_run=False)
        response=self.client.get(reverse('finance_operations_center'))
        self.assertEqual([a['key'] for a in response.context['primary_actions']],
            ['receive', 'supplier', 'expense', 'bank', 'payroll', 'approvals',
             'reports', 'outstanding', 'transfer', 'opening'])
        self.assertContains(response,'RBC Royal Bank');self.assertContains(response,'GL1021');self.assertContains(response,'GL1022')
        self.assertContains(response,'Inactive — verification required');self.assertNotContains(response,'Bank Ledger Balance')
        self.assertEqual([r['currency'] for r in response.context['currency_rows']],['CAD','USD','BDT'])
        for action in response.context['primary_actions']:
            with self.subTest(action=action['key']):
                if action['url'].startswith('#'):
                    self.assertContains(response,'id="'+action['url'][1:]+'"')
                else:
                    target=self.client.get(action['url'],follow=True)
                    self.assertEqual(target.status_code,200,action)
        self.client.force_login(self.finance)
        response=self.client.get(reverse('finance_operations_center'))
        self.assertEqual([a['key'] for a in response.context['primary_actions']],
            ['receive', 'supplier', 'expense', 'bank', 'payroll', 'approvals',
             'reports', 'outstanding', 'transfer', 'opening'])
        self.client.force_login(self.sales)
        response=self.client.get(reverse('finance_operations_center'))
        self.assertEqual([r['key'] for r in response.context['primary_actions']],['receive'])
        self.assertNotContains(response,'GL1021');self.assertNotContains(response,'id="finance-advanced"')
        self.assertEqual(self.client.get(reverse('finance_operations_center')+'?side=BD').status_code,403)
        self.assertEqual(self.client.get(reverse('invoice_add')).status_code,403)

    def test_restricted_user_cannot_open_financial_center_or_payment(self):
        user=get_user_model().objects.create_user(pk=16,username='step3-restricted')
        user.groups.add(Group.objects.get_or_create(name='Assigned Production Only')[0])
        user.access.can_production=True;user.access.save()
        self.client.force_login(user)
        for route,args in [('finance_operations_center',()),('invoice_payment_add',(self.owned.pk,)),('invoice_add',()),('finance_operation_create',('expense',))]:
            self.assertEqual(self.client.get(reverse(route,args=args)).status_code,403)

    def test_draft_without_receipt_can_resume_submit_and_verify_once(self):
        self.client.force_login(self.sales)
        initial_journals=JournalEntry.objects.count()
        data=self.payment_data(self.owned,'30',reference='STEP3-DRAFT');data['action']='draft'
        response=self.client.post(reverse('invoice_payment_add',args=[self.owned.pk]),data)
        self.assertEqual(response.status_code,302,getattr(response,'context',None) and response.context['payment_form'].errors)
        draft=FinanceOperation.objects.get(invoice=self.owned)
        self.assertEqual(draft.state,FinanceOperation.STATE_DRAFT)
        self.assertEqual(response.url,reverse('invoice_payment_add',args=[self.owned.pk])+f'?draft={draft.pk}')
        edit=self.client.get(reverse('finance_operation_create',args=['customer-payment']),{'draft':draft.pk})
        self.assertEqual(edit.url,response.url)
        self.assertFalse(InvoicePayment.objects.filter(invoice=self.owned).exists())
        self.assertEqual(JournalEntry.objects.count(),initial_journals)
        self.owned.refresh_from_db();self.assertEqual(self.owned.paid_amount,0)
        self.budget('invoice_payment_add',8,(self.owned.pk,),{'draft':draft.pk})
        response=self.client.get(reverse('invoice_payment_add',args=[self.owned.pk]),{'draft':draft.pk})
        self.assertEqual(response.context['payment_form'].initial['reference'],'STEP3-DRAFT')
        self.assertEqual(response.context['payment_form'].initial['amount'],Decimal('30'))
        data=self.payment_data(self.owned,'70',reference='STEP3-DRAFT');data.update(action='draft',draft_id=str(draft.pk))
        self.assertEqual(self.client.post(reverse('invoice_payment_add',args=[self.owned.pk]),data).status_code,302)
        draft.refresh_from_db();self.assertEqual(draft.total_amount,70);self.assertEqual(FinanceOperation.objects.filter(invoice=self.owned).count(),1)
        data['action']='submit'
        self.assertEqual(self.client.post(reverse('invoice_payment_add',args=[self.owned.pk]),data).status_code,302)
        draft.refresh_from_db();self.assertEqual(draft.state,FinanceOperation.STATE_PENDING)
        self.assertEqual(self.client.post(reverse('invoice_payment_add',args=[self.owned.pk]),data).status_code,404)
        review_operation(draft,actor=self.finance,action='APPROVE',notes='Synthetic receipt independently verified.')
        self.owned.refresh_from_db();self.assertEqual(self.owned.paid_amount,70);self.assertEqual(self.owned.balance,30)
        count=JournalEntry.objects.count()
        with self.assertRaises(FinanceOperationError):review_operation(draft,actor=self.finance,action='APPROVE',notes='Duplicate verification blocked.')
        self.assertEqual(JournalEntry.objects.count(),count)
        self.assertEqual(InvoicePayment.objects.filter(invoice=self.owned).count(),1)
        for journal in JournalEntry.objects.filter(state='POSTED'):
            totals=journal.lines.aggregate(debit=Sum('native_debit'),credit=Sum('native_credit'))
            self.assertEqual(totals['debit'],totals['credit'])

    def test_repeated_draft_token_and_invalid_action_do_not_duplicate_records(self):
        self.client.force_login(self.sales)
        data=self.payment_data(self.owned,'100',reference='');data['action']='draft'
        url=reverse('invoice_payment_add',args=[self.owned.pk])
        self.assertEqual(self.client.post(url,data).status_code,302)
        self.assertEqual(self.client.post(url,data).status_code,200)
        self.assertEqual(FinanceOperation.objects.filter(invoice=self.owned).count(),1)
        data=self.payment_data(self.owned,'100',reference='OTHER');data['action']='post'
        self.assertEqual(self.client.post(url,data).status_code,200)
        self.assertEqual(FinanceOperation.objects.filter(invoice=self.owned).count(),1)
        self.assertFalse(InvoicePayment.objects.exists())

    def test_native_currency_summary_excludes_pending_and_factory_funding(self):
        for currency,amount in [('CAD','10'),('USD','20'),('BDT','3000')]:
            FinanceOperation.objects.create(transaction_date=self.owned.issue_date,rate_to_cad=1,rate_to_bdt=100,amount_cad=0,amount_bdt=0,operation_type='CUSTOMER_PAYMENT',operation_number='STEP3-'+currency,state='POSTED',side='CA',currency=currency,total_amount=Decimal(amount),customer=self.customer,invoice=self.owned,created_by=self.sales)
        FinanceOperation.objects.create(transaction_date=self.owned.issue_date,rate_to_cad=1,rate_to_bdt=100,amount_cad=0,amount_bdt=0,operation_type='CUSTOMER_PAYMENT',operation_number='STEP3-PENDING',state='PENDING',side='CA',currency='CAD',total_amount=Decimal('9000'),customer=self.customer,invoice=self.owned,created_by=self.sales)
        FinanceOperation.objects.create(transaction_date=self.owned.issue_date,rate_to_cad=1,rate_to_bdt=100,amount_cad=0,amount_bdt=0,operation_type='ACCOUNT_TRANSFER',operation_number='STEP3-FUNDING',state='DRAFT',side='CA',currency='CAD',total_amount=Decimal('7000'),from_account=self.ca_bank,to_account=self.bd_bank,created_by=self.ceo,details={'transfer_status':'PENDING'})
        response=self.client.get(reverse('finance_operations_center'))
        self.assertEqual([r['received'] for r in response.context['currency_rows']],[Decimal('10'),Decimal('20'),Decimal('3000')])
        self.assertEqual(response.context['counts']['funding_pending'],1)
        self.assertEqual(response.context['currency_rows'][0]['outstanding'],Decimal('100'))
        self.assertTrue(all(r['expenses']==0 for r in response.context['currency_rows']))
        Invoice.objects.filter(pk=self.owned.pk).update(invoice_region='')
        response = self.client.get(reverse('finance_operations_center'), {'side': 'CA'})
        self.assertEqual(response.context['currency_rows'][0]['outstanding'], Decimal('100'))

    def test_page_budgets_and_related_row_growth(self):
        for user in (self.ceo,self.finance,self.sales):
            self.client.force_login(user)
            self.budget('finance_operations_center',10)
            self.budget('invoice_payment_add',8,(self.owned.pk,))
            if user!=self.sales:
                self.budget('invoice_add',8)
                self.budget('finance_operation_create',8,('expense',))
        self.client.force_login(self.ceo)
        before=self.budget('finance_operations_center',10)
        for i in range(25):
            FinanceOperation.objects.create(transaction_date=self.owned.issue_date,rate_to_cad=1,rate_to_bdt=100,amount_cad=0,amount_bdt=0,operation_number=f'STEP3-GROWTH-{i}',operation_type='CUSTOMER_PAYMENT',state='POSTED' if i%2 else 'DRAFT',side='CA',currency='CAD',total_amount=1,customer=self.customer,invoice=self.owned,created_by=self.sales)
        after=self.budget('finance_operations_center',10)
        self.assertEqual(after,before)

    def test_approved_quotation_prefill_preserves_values_within_budget(self):
        from crm.tests import test_quotation_invoice_form
        quick = test_quotation_invoice_form.QuotationInvoiceFormTests.quick(self, self.sales)
        for user in (self.ceo, self.finance, self.sales):
            self.client.force_login(user)
            self.budget('invoice_add', 8, params={'quick_quotation_id': quick.pk})
            response = self.client.get(reverse('invoice_add'), {'quick_quotation_id': quick.pk})
            self.assertEqual(response.context['form'].initial['subtotal'], Decimal('100'))
            self.assertEqual(response.context['opportunity_prefill']['quantity'], 2)

    def test_advanced_quotation_prefill_within_budget(self):
        from django.utils import timezone
        from crm.models import CostingHeader
        quotation = CostingHeader.objects.create(
            opportunity=self.owned.opportunity, customer=self.customer, style_name='Step 3 approved sample',
            order_quantity=2, currency='CAD', manual_fob_per_piece=50, status='approved',
            quotation_number='QT-STEP3', quoted_at=timezone.now(),
            quotation_status=CostingHeader.QUOTATION_STATUS_SENT,
            quotation_approved_by=self.ceo, quotation_approved_at=timezone.now(),
        )
        for user in (self.ceo, self.sales):
            self.client.force_login(user)
            self.budget('invoice_add', 8, params={'quotation_id': quotation.pk})
        Opportunity.objects.filter(pk=quotation.opportunity_id).update(assigned_to=self.ceo)
        self.assertEqual(self.client.get(reverse('invoice_add'), {'quotation_id': quotation.pk}).status_code, 403)
        self.assertEqual(self.client.post(reverse('invoice_add'), {'source_quotation_id': quotation.pk}).status_code, 403)

    def test_draft_owner_invoice_scope_and_finance_edit_controls(self):
        data = self.payment_data(self.owned, '25', reference='STEP3-OWNER-DRAFT')
        data['action'] = 'draft'
        url = reverse('invoice_payment_add', args=[self.owned.pk])
        self.client.force_login(self.ceo)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        draft = FinanceOperation.objects.get(invoice=self.owned)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.get(url, {'draft': draft.pk}).status_code, 403)
        data['draft_id'] = draft.pk
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.finance)
        self.assertEqual(self.client.get(url, {'draft': draft.pk}).status_code, 200)
        other = self.invoice('STEP3-OTHER-DRAFT', total='100')
        other_url = reverse('invoice_payment_add', args=[other.pk])
        self.assertEqual(self.client.get(other_url, {'draft': draft.pk}).status_code, 404)
        self.assertEqual(self.client.post(other_url, data).status_code, 404)
        draft.refresh_from_db()
        self.assertEqual(draft.state, FinanceOperation.STATE_DRAFT)
        self.assertEqual(draft.total_amount, Decimal('25'))
        self.assertFalse(InvoicePayment.objects.exists())

    def test_prefill_retains_custom_and_zero_deposit_settings(self):
        from crm.models import InvoiceSettings
        from crm.tests import test_quotation_invoice_form
        quick = test_quotation_invoice_form.QuotationInvoiceFormTests.quick(self, self.sales)
        settings = InvoiceSettings.active() or InvoiceSettings(is_active=True)
        for amount in (Decimal('35.50'), Decimal('0.00')):
            settings.default_sample_deposit_percentage = amount
            settings.save()
            response = self.client.get(reverse('invoice_add'), {'quick_quotation_id': quick.pk})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['form'].initial['deposit_percentage'], amount)
            self.assertEqual(response.context['form'].initial['subtotal'], Decimal('100'))
