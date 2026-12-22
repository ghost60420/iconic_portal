"""Focused Step 8 tests: no production fixtures or activation."""
from datetime import date
from decimal import Decimal as D
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from crm.models import FinancialAdjustmentRequest, FinanceOperation, JournalEntry, JournalLine
from crm.forms_financial_core import HistoricalBalanceProposalForm
from crm.services.chart_of_accounts import account_by_key
from crm.services.financial_adjustments import FinancialAdjustmentError, submit_adjustment_request, decide_adjustment_request, post_approved_adjustment
from crm.services.financial_currency import resolve_currency_snapshot
from crm.services.financial_journal import create_draft_journal, post_journal, reverse_journal, JournalLineSpec
from crm.services.financial_reporting import bangladesh_center_summary, bangladesh_center_panel, profit_and_loss
from crm.tests import test_step6_themes_bd as bd_fixture
from crm.tests.test_step6_themes_bd import DAY, FILTERS, PANELS
from crm.tests import test_step2c_opening_preparation as opening_fixture

@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
 FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
 FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class FundingClassificationTests(TestCase):
    setUpTestData=classmethod(bd_fixture.Step6BangladeshTests.setUpTestData.__func__)
    setUp=bd_fixture.Step6BangladeshTests.setUp
    journal=bd_fixture.Step6BangladeshTests.journal
    operation=bd_fixture.Step6BangladeshTests.operation
    populated=bd_fixture.Step6BangladeshTests.populated
    measure=bd_fixture.Step6BangladeshTests.measure

    def leg(self,op,suffix,key,amount,*,fee=False,revenue=False):
        snapshot=resolve_currency_snapshot(native_amount=str(amount),currency='BDT',transaction_date=DAY,
            rate_to_cad='.01',rate_to_bdt='1',actor=self.ceo)
        lines=(JournalLineSpec(key,debit=0 if revenue else D(amount),credit=D(amount) if revenue else 0,production_order=self.order),
            JournalLineSpec('FX_CLEARING',debit=D(amount) if revenue else 0,credit=0 if revenue else D(amount)))
        j=create_draft_journal(journal_date=DAY,reference='STEP8-'+str(op.pk)+'-'+suffix,
            description='Transfer service fee' if fee else 'Transfer in through foreign exchange clearing',side='BD',
            snapshot=snapshot,source_key='FINANCE-OPERATION:'+str(op.pk)+':'+suffix,source_record=op,actor=self.ceo,lines=lines)
        return post_journal(j,actor=self.ceo)

    def test_secondary_principal_and_reversal_excluded_fees_and_real_expenses_once(self):
        self.populated()
        primary=self.journal('PRIMARY','CANADIAN_BANK','10',side='CA',currency='CAD')
        op=self.operation('SECONDARY',journal=primary)
        secondary=self.leg(op,'2','COGS_PRODUCTION_SHIPPING','1000')
        fee=self.leg(op,'3','BANK_FEES','5',fee=True)
        before=list(JournalLine.objects.order_by('id').values())
        cards={r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}
        self.assertEqual(cards['Total production expenses'],D('3000'))
        self.assertEqual(cards['Total operating expenses'],D('3005'))
        self.assertEqual(cards['Local sales revenue'],D('10000'))
        self.assertEqual(bangladesh_center_panel('production',FILTERS,'BDT')['rows'][0]['actual'],D('3005'))
        self.assertEqual(list(JournalLine.objects.order_by('id').values()),before)
        # Formal ledger stays faithful to recorded history until approved correction.
        raw=profit_and_loss(start_date=FILTERS.start_date,end_date=FILTERS.end_date,side='BD')
        self.assertEqual(raw['cogs'],D('40'))
        reverse_journal(secondary,actor=self.ceo,reason='Isolated reversal',reversal_date=DAY)
        reverse_journal(fee,actor=self.ceo,reason='Isolated fee reversal',reversal_date=DAY)
        cards={r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}
        self.assertEqual(cards['Total production expenses'],D('3000'))
        self.assertEqual(cards['Total operating expenses'],D('3000'))

    def test_secondary_revenue_and_null_primary_relation_are_not_local_sales(self):
        self.populated();op=self.operation('NO-PRIMARY')
        self.leg(op,'2','PRODUCT_SALES','700',revenue=True)
        self.assertEqual({r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}['Local sales revenue'],D('10000'))

    def test_source_type_collision_does_not_hide_an_unrelated_expense(self):
        self.populated();op=self.operation('COLLISION')
        unrelated=self.journal('UNRELATED','FACTORY_RENT','7')
        # Same numeric object id from a different model is not a transfer source.
        JournalEntry.objects.filter(pk=unrelated.pk).update(source_object_id=op.pk)
        self.assertEqual({r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}['Total operating expenses'],D('3007'))

    def test_populated_growth_has_bounded_queries_for_all_finance_sections(self):
        self.populated();baseline={p:self.measure(p,8 if p else 10) for p in ('',)+PANELS}
        for i in range(40):
            op=self.operation('GROW8-'+str(i));self.leg(op,'2','COGS_PRODUCTION_SHIPPING','1000')
        for p in ('',)+PANELS:self.assertEqual(self.measure(p,8 if p else 10),baseline[p])
        self.assertEqual({r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}['Total production expenses'],D('3000'))

@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False)
class HistoricalBalanceTests(TestCase):
    setUpTestData=classmethod(opening_fixture.OpeningPreparationTests.setUpTestData.__func__)
    setUp=opening_fixture.OpeningPreparationTests.setUp
    user=opening_fixture.OpeningPreparationTests.user
    exception=opening_fixture.OpeningPreparationTests.exception
    evidence=opening_fixture.OpeningPreparationTests.evidence

    def values(self,kind='LIABILITY',**changes):
        keys={'BANK_CASH':'CASH_IN_HAND','RECEIVABLE':'ACCOUNTS_RECEIVABLE','PAYABLE':'ACCOUNTS_PAYABLE','LIABILITY':'LOANS_PAYABLE','OWNER':'OWNER_INVESTMENT'}
        data=dict(proposal_kind='historical_balance',balance_kind=kind,journal_date='2026-12-20',side='CA',currency='CAD',
            native_amount='12.34',balance_account=account_by_key(keys[kind]).pk,balance_direction='DEBIT',
            offset_account=account_by_key('RETAINED_EARNINGS').pk,source_reference='Synthetic source '+kind,
            rate_to_cad='1',rate_to_bdt='100',reason='Isolated verified opening schedule',evidence_documents=[self.document.pk])
        data.update(changes);return data

    def test_all_balance_kinds_preview_then_submit_without_posting_or_duplicate(self):
        self.client.force_login(self.finance)
        url=reverse('financial_exception_propose_adjustment',args=[self.exception_record.pk])
        for kind in ('BANK_CASH','RECEIVABLE','PAYABLE','LIABILITY','OWNER'):
            response=self.client.post(url,self.values(kind));self.assertEqual(response.status_code,200)
            self.assertContains(response,'Effective date');self.assertContains(response,'Credit account')
            count=FinancialAdjustmentRequest.objects.count();token=response.context['confirmation_token']
            self.client.post(url,{'confirmation_token':token});self.assertEqual(FinancialAdjustmentRequest.objects.count(),count+1)
            self.client.post(url,{'confirmation_token':token});self.assertEqual(FinancialAdjustmentRequest.objects.count(),count+1)
            proposal=FinancialAdjustmentRequest.objects.latest('id')
            with self.assertRaises(FinancialAdjustmentError):decide_adjustment_request(proposal,actor=self.finance,approve=True,notes='Self approval')
            proposal=decide_adjustment_request(proposal,actor=self.ceo,approve=True,notes='Evidence reviewed only')
            with self.assertRaisesRegex(FinancialAdjustmentError,'Historical balance posting is disabled'):post_approved_adjustment(proposal,actor=self.ceo)
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_missing_evidence_wrong_currency_country_or_control_account_rejected(self):
        for change in ({'native_amount':''},{'evidence_documents':[]},{'side':'BD'},{'rate_to_cad':'2'},
                       {'balance_account':account_by_key('FACTORY_RENT').pk},{'source_reference':''}):
            form=HistoricalBalanceProposalForm(self.values(**change),exception=self.exception_record,user=self.finance)
            self.assertFalse(form.is_valid(),change)
        empty=HistoricalBalanceProposalForm(exception=self.exception_record,user=self.finance)
        self.assertNotIn('native_amount',empty.initial)
        self.assertNotIn('journal_date',empty.initial)

    def test_simple_entry_has_bounded_cold_warm_queries_and_no_permission_grant(self):
        import json, time
        self.client.force_login(self.finance);url=reverse('financial_exception_detail',args=[self.exception_record.pk])
        cache.clear();ContentType.objects.clear_cache()
        metrics=[]
        for mode in ('cold','warm'):
            with CaptureQueriesContext(connection) as q:
                start=time.perf_counter();r=self.client.get(url,{'opening':'balance'})
                elapsed=(time.perf_counter()-start)*1000
            self.assertContains(r,'Prepare Historical Balance');self.assertLessEqual(len(q),8,(mode,len(q)))
            metrics.append(dict(mode=mode,queries=len(q),ms=round(elapsed,2)))
        print('STEP8_HISTORICAL_METRICS',json.dumps(metrics))
        for role in ('Sales','Production Manager','Assigned Production Only'):
            u=self.user('step8-denied-'+role.replace(' ','-'),role,ca=False,bd=False)
            self.client.force_login(u);self.assertEqual(self.client.get(url,{'opening':'balance'}).status_code,403)

    def submit(self, data):
        form=HistoricalBalanceProposalForm(data,exception=self.exception_record,user=self.finance)
        self.assertTrue(form.is_valid(),form.errors.as_json())
        fields=('adjustment_type','journal_date','side','currency','native_amount','rate_to_cad','rate_to_bdt',
                'debit_account','credit_account','source_journal','reason','before_values','after_values')
        return submit_adjustment_request(actor=self.finance,exception=self.exception_record,
            evidence_documents=[self.document],**{k:form.cleaned_data[k] for k in fields})

    def test_duplicate_balance_identity_survives_changed_amount_date_and_reference_case(self):
        self.submit(self.values('BANK_CASH'))
        with self.assertRaisesRegex(FinancialAdjustmentError,'already exists'):
            self.submit(self.values('BANK_CASH',source_reference='A different statement',native_amount='999',journal_date='2027-01-01'))
        first=self.submit(self.values('RECEIVABLE'))
        with self.assertRaisesRegex(FinancialAdjustmentError,'already exists'):
            self.submit(self.values('RECEIVABLE',source_reference='  SYNTHETIC SOURCE RECEIVABLE  ',native_amount='888'))
        decide_adjustment_request(first,actor=self.ceo,approve=False,notes='Synthetic replacement evidence needed')
        replacement=self.submit(self.values('RECEIVABLE'))
        self.assertNotEqual(first.request_id,replacement.request_id)
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_bangladesh_balance_requires_matching_country_evidence_and_keeps_posting_disabled(self):
        self.exception_record=self.exception(identifier='STEP8-BD',side='BD')
        self.document=self.evidence(self.exception_record)
        self.finance=self.user('step8-bd-finance','Finance',side='BD',ca=False,bd=True)
        data=self.values('PAYABLE',side='BD',currency='BDT',rate_to_cad='.01',rate_to_bdt='1')
        proposal=self.submit(data)
        proposal=decide_adjustment_request(proposal,actor=self.ceo,approve=True,notes='Synthetic review')
        with self.assertRaisesRegex(FinancialAdjustmentError,'Historical balance posting is disabled'):
            post_approved_adjustment(proposal,actor=self.ceo)
        self.assertEqual(JournalEntry.objects.count(),0)
