"""Opening proposals use existing review controls without bank activation."""
from decimal import Decimal
import json
import time
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from crm.forms_financial_core import BankOpeningBalanceProposalForm
from crm.models import CashBankAccount, FinancialAdjustmentRequest, FinancialDocument, JournalEntry, Invoice, InvoicePayment
from crm.services.chart_of_accounts import prepare_prospective_canadian_banks, account_by_key
from crm.services.financial_adjustments import FinancialAdjustmentError, submit_adjustment_request, decide_adjustment_request, post_approved_adjustment
from crm.tests import test_financial_readiness as readiness


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False)
class OpeningPreparationTests(TestCase):
    setUpTestData = classmethod(readiness.FinancialReadinessTests.setUpTestData.__func__)
    user = readiness.FinancialReadinessTests.user
    exception = readiness.FinancialReadinessTests.exception
    evidence = readiness.FinancialReadinessTests.evidence

    def setUp(self):
        prepare_prospective_canadian_banks(actor=self.ceo, dry_run=False)
        self.bank = CashBankAccount.objects.select_related('gl_account').get(gl_account__system_key='RBC_BANK')
        self.exception_record = self.exception()
        self.document = self.evidence(self.exception_record)
        self.finance = self.user('opening-finance','Finance')
        self.data = dict(proposal_kind='bank_opening', bank_account=self.bank.pk, journal_date='2026-12-20',
                         statement_balance='125.25', offset_account=account_by_key('OWNER_INVESTMENT').pk,
                         rate_to_bdt='100', reason='Synthetic statement for prospective opening only', evidence_documents=[self.document.pk])

    def form(self, **changes):
        return BankOpeningBalanceProposalForm({**self.data, **changes}, exception=self.exception_record, user=self.finance)

    def proposal_values(self):
        form=self.form(); self.assertTrue(form.is_valid(),form.errors.as_json())
        keys=('adjustment_type','journal_date','side','currency','native_amount','rate_to_cad','rate_to_bdt',
              'debit_account','credit_account','source_journal','reason','before_values','after_values')
        return {key:form.cleaned_data[key] for key in keys}

    def test_finance_can_prepare_inactive_bank_without_invented_values(self):
        empty=BankOpeningBalanceProposalForm(exception=self.exception_record,user=self.finance)
        self.assertNotIn('statement_balance',empty.initial)
        self.assertNotIn('offset_account',empty.initial)
        self.assertFalse(self.bank.is_active)
        form=self.form();self.assertTrue(form.is_valid(),form.errors.as_json())
        self.assertEqual(form.cleaned_data['before_values']['opening_balance'],'unverified')
        self.assertEqual(form.cleaned_data['debit_account'],self.bank.gl_account)
        scotia=CashBankAccount.objects.get(gl_account__system_key='SCOTIABANK_BANK')
        negative=self.form(bank_account=scotia.pk,statement_balance='-5')
        self.assertTrue(negative.is_valid(),negative.errors.as_json())
        self.assertEqual(negative.cleaned_data['credit_account'],scotia.gl_account)
        self.assertEqual(negative.cleaned_data['native_amount'],Decimal('5'))

    def test_unknown_zero_backdated_or_missing_evidence_is_not_journalled(self):
        for change in ({'statement_balance':''},{'statement_balance':'0'},{'journal_date':'2026-12-19'},
                       {'evidence_documents':[]},{'rate_to_bdt':''}):
            with self.subTest(change=change):self.assertFalse(self.form(**change).is_valid())
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_signed_existing_route_and_independent_approval_never_post(self):
        before=list(Invoice.objects.values())
        self.client.force_login(self.finance)
        detail=reverse('financial_exception_detail',args=[self.exception_record.pk])
        response=self.client.get(detail,{'opening':'bank'})
        self.assertContains(response,'Prepare Bank Opening Balance')
        self.assertNotContains(response,'name="before_values"')
        url=reverse('financial_exception_propose_adjustment',args=[self.exception_record.pk])
        response=self.client.post(url,self.data)
        self.assertEqual(response.status_code,200)
        token=response.context['confirmation_token']
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),0)
        self.assertEqual(self.client.post(url,{'confirmation_token':token}).status_code,302)
        proposal=FinancialAdjustmentRequest.objects.get()
        with self.assertRaises(FinancialAdjustmentError):
            decide_adjustment_request(proposal,actor=self.finance,approve=True,notes='Attempt self approval')
        proposal=decide_adjustment_request(proposal,actor=self.ceo,approve=True,notes='Synthetic statement confirmed')
        with self.assertRaisesRegex(FinancialAdjustmentError,'opening posting is disabled'):
            post_approved_adjustment(proposal,actor=self.ceo)
        self.client.post(url,{'confirmation_token':token})
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),1)
        self.assertEqual(JournalEntry.objects.count(),0)
        self.assertEqual(InvoicePayment.objects.count(),0)
        self.assertEqual(list(Invoice.objects.values()),before)
        self.bank.refresh_from_db();self.assertFalse(self.bank.is_active)

    def test_service_rejects_unscoped_actor_and_generic_opening_bypass(self):
        values=self.proposal_values()
        bd=self.user('opening-bd','Finance',side='BD',ca=False,bd=True)
        with self.assertRaises(FinancialAdjustmentError):
            submit_adjustment_request(actor=bd,evidence_documents=[self.document],request_id='BAD-SIDE',**values)
        values['after_values']={'balance':'125.25'}
        with self.assertRaisesRegex(FinancialAdjustmentError,'bank opening form'):
            submit_adjustment_request(actor=self.finance,evidence_documents=[self.document],request_id='BAD-FORM',**values)
        sales=self.user('opening-sales','Sales',ca=False,bd=False)
        self.client.force_login(sales)
        response=self.client.post(reverse('financial_exception_propose_adjustment',args=[self.exception_record.pk]),self.data)
        self.assertIn(response.status_code,(302,403,404))
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),0)

    def test_opening_screen_query_and_timing_comparison(self):
        self.client.force_login(self.ceo)
        url=reverse('financial_exception_detail',args=[self.exception_record.pk])
        results={}
        from django.core.cache import cache
        from django.contrib.contenttypes.models import ContentType
        for label,params in (('existing',{}),('opening',{'opening':'bank'})):
            cache.clear(); ContentType.objects.clear_cache()
            rows=[]
            for _ in range(3):
                with CaptureQueriesContext(connection) as q:
                    start=time.perf_counter();response=self.client.get(url,params);elapsed=(time.perf_counter()-start)*1000
                self.assertEqual(response.status_code,200)
                rows.append({'queries':len(q),'ms':round(elapsed,2)})
            results[label]=rows
        self.assertLessEqual(results['opening'][-1]['queries'],results['existing'][-1]['queries'])
        for number in range(25):
            FinancialDocument.objects.create(source_record=self.exception_record,document_type='TEST_EVIDENCE',
                description=f'Synthetic supporting document {number}',file=f'test-only/{number}.txt',created_by=self.ceo)
        with CaptureQueriesContext(connection) as scaled:
            response=self.client.get(url,{'opening':'bank'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(len(scaled),results['opening'][-1]['queries'])
        print('OPENING_SCREEN_METRICS',json.dumps(results),'N_PLUS_ONE',len(scaled))
