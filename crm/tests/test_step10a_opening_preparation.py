"""Step 10A verifies preparation only; no real company transactions or activation."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch
import time
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.core.cache import cache
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from crm.tests import test_step9_financial_setup as fixture
from crm.models import CashBankAccount, FinancialAdjustmentRequest, FinancialAuditEvent, JournalEntry
from crm.services.chart_of_accounts import account_by_key
from crm.services.financial_adjustments import (
    FinancialAdjustmentError, save_opening_setup, opening_checklist, set_opening_applicability,
    submit_opening_setup, verify_opening_setup, decide_opening_setup, post_approved_adjustment,
    opening_full_reconciliation, opening_funding_preview,
)


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class OpeningPreparationTests(TestCase):
    setUpTestData = classmethod(fixture.Step9SetupTests.setUpTestData.__func__)
    setUp = fixture.Step9SetupTests.setUp
    user = fixture.Step9SetupTests.user
    values = fixture.Step9SetupTests.values
    document = fixture.Step9SetupTests.document

    def banks(self):
        return list(CashBankAccount.objects.select_related('gl_account'))

    def complete(self, **changes):
        return self.values(balance_status='AMOUNT', native_amount='100', balance_direction='DEBIT',
            offset_account=account_by_key('OWNER_INVESTMENT').pk, rate_to_cad='1', rate_to_bdt='100',
            reconciliation_notes='Synthetic source reconciliation; never a real opening', **changes)

    def test_checklist_stages_submission_editing_and_activation_hold(self):
        getrow=lambda: next(r for r in opening_checklist(self.ceo,self.banks())['rows'] if r['key']=='BANK_RBC_BANK')
        self.assertEqual(getrow()['status'],'Not Started')
        record=save_opening_setup(actor=self.ceo,data=self.values())
        self.assertEqual(getrow()['status'],'Draft Saved')
        with self.assertRaises(FinancialAdjustmentError):submit_opening_setup(record,actor=self.ceo,notes='Missing is not ready')
        record=save_opening_setup(actor=self.ceo,data={**self.complete(),'draft_token':record.request_id[6:],'revision':1},existing=record)
        submit_opening_setup(record,actor=self.ceo,notes='Please review sources')
        self.assertEqual(getrow()['status'],'Ready for Review')
        self.document(record)
        with patch('crm.services.financial_adjustments.timezone.localdate',return_value=date(2027,1,1)):
            verify_opening_setup(record,actor=self.finance,notes='Independent synthetic verification')
        self.assertEqual(getrow()['status'],'Accountant Verified')
        decide_opening_setup(record,actor=self.ceo,approve=True,notes='Preparation only',confirm_self_approval=True)
        self.assertEqual(getrow()['status'],'CEO Approved')
        with self.assertRaises(FinancialAdjustmentError):post_approved_adjustment(record,actor=self.finance)
        self.assertEqual(JournalEntry.objects.count(),0)
        self.assertNotIn('Activated',[r['status'] for r in opening_checklist(self.ceo,self.banks())['rows']])

    def test_submission_is_idempotent_and_edit_resets_ready(self):
        record=save_opening_setup(actor=self.ceo,data=self.complete())
        submit_opening_setup(record,actor=self.ceo,notes='Review requested')
        submit_opening_setup(record,actor=self.ceo,notes='Review requested')
        self.assertEqual(FinancialAuditEvent.objects.filter(action='OPENING_REVIEW_REQUESTED').count(),1)
        record=save_opening_setup(actor=self.ceo,data={**self.complete(),'draft_token':record.request_id[6:],'revision':1},existing=record)
        self.assertNotEqual(record.after_values.get('preparation_status'),'READY_FOR_REVIEW')

    def test_not_applicable_requires_reason_scope_and_audit_without_balance(self):
        values=dict(actor=self.ceo,side='CA',item='BANK_WISE_USD',not_applicable=True,version=0)
        with self.assertRaises(FinancialAdjustmentError):set_opening_applicability(**values,reason='')
        event=set_opening_applicability(**values,reason='No business Wise account confirmed; accountant to review')
        self.assertEqual(set_opening_applicability(**values,reason=event.reason).pk,event.pk)
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),0)
        rows=opening_checklist(self.ceo,self.banks());self.assertEqual(rows['not_applicable'],1)
        with self.assertRaises(FinancialAdjustmentError):set_opening_applicability(**{**values,'not_applicable':False},reason='Changed scope')
        set_opening_applicability(**{**values,'version':event.pk,'not_applicable':False},reason='Account now confirmed applicable')
        self.assertEqual(opening_checklist(self.ceo,self.banks())['not_applicable'],0)
        bd=self.user('opening-bd-reviewer','Finance',side='BD',ca=False,bd=True)
        with self.assertRaises(FinancialAdjustmentError):set_opening_applicability(**{**values,'actor':bd},reason='Tampered country')
        save_opening_setup(actor=self.ceo,data=self.values())
        with self.assertRaises(FinancialAdjustmentError):set_opening_applicability(**{**values,'item':'BANK_RBC_BANK'},reason='Cannot ignore saved balance')
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_reconciliation_separates_offsets_controls_and_currencies(self):
        save_opening_setup(actor=self.ceo,data=self.complete())
        preview=opening_full_reconciliation(self.ceo);row=preview['closing_totals'][0]
        self.assertEqual(row['debit'],100);self.assertEqual(row['credit'],0)
        self.assertEqual(row['difference'],100)  # Offset is not a second closing balance.
        self.assertEqual(row['cad_difference'],100);self.assertEqual(row['bdt_difference'],10000)
        equity={**self.values(),'balance_kind':'OWNER_INVESTMENT','bank_account':'','balance_account':account_by_key('OWNER_INVESTMENT').pk,
            'balance_status':'AMOUNT','native_amount':'100','balance_direction':'CREDIT','employee_reference':'Synthetic owner',
            'source_reference':'Synthetic equity schedule','offset_account':account_by_key('CASH_IN_HAND').pk,'rate_to_cad':'1','rate_to_bdt':'100'}
        save_opening_setup(actor=self.ceo,data=equity)
        self.assertEqual(opening_full_reconciliation(self.ceo)['closing_totals'][0]['difference'],0)
        wise=CashBankAccount.objects.get(gl_account__system_key='WISE_USD')
        save_opening_setup(actor=self.ceo,data=self.values(bank_account=wise.pk,currency='USD'))
        amounts={r['currency']:r for r in opening_full_reconciliation(self.ceo)['closing_totals']}
        self.assertIsNone(amounts['USD']['difference']);self.assertEqual(amounts['CAD']['difference'],0)
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_five_role_panels_performance_get_and_post_protection(self):
        route=reverse('finance_operations_center')
        roles=[(self.ceo,200),(self.finance,200),
            (self.user('open-sales','Sales',ca=False,bd=False),403),
            (self.user('open-production','Production Manager',ca=False,bd=False),403),
            (self.user('open-restricted','Assigned Production Only',ca=False,bd=False),403)]
        for actor,status in roles:
            self.client.force_login(actor)
            for panel in ('','reconciliation','history','funding'):
                params={'setup':'opening'}
                if panel:params['opening_panel']=panel
                cache.clear();ContentType.objects.clear_cache()
                for mode in ('cold','warm'):
                    with CaptureQueriesContext(connection) as queries:
                        started=time.perf_counter();response=self.client.get(route,params);elapsed=round(1000*(time.perf_counter()-started),2)
                    self.assertEqual(response.status_code,status)
                    self.assertLessEqual(len(queries),8 if panel else 10)
                    print('STEP10A_PERF',actor.username,panel or 'initial',mode,len(queries),elapsed)
            blocked=self.client.post(route+'?setup=opening',{'action':'activate'})
            self.assertIn(blocked.status_code,(200,403))
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),0);self.assertEqual(JournalEntry.objects.count(),0)

    def test_submit_route_and_historical_sources_prefill_identity_not_amount(self):
        self.client.force_login(self.ceo);url=reverse('finance_operations_center')+'?setup=opening'
        record=save_opening_setup(actor=self.ceo,data=self.complete())
        response=self.client.post(url,{'action':'submit_review','draft_id':record.pk,'decision_notes':'Ready for independent review'})
        self.assertEqual(response.status_code,302)
        self.assertContains(self.client.get(response.url),'Ready for Review')
        for kind in ('receivables','payables','deposits','payroll'):
            self.assertEqual(self.client.get(url+'&opening_panel=history&kind='+kind).status_code,200)
        response=self.client.get(url+'&kind=RECEIVABLE&customer='+str(self.ca_customer.pk)+'&invoice='+str(self.ca_invoice.pk))
        self.assertIsNone(response.context['opening_form'].initial.get('native_amount'))
        self.assertEqual(response.context['opening_form'].initial['balance_status'],'MISSING')
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_rounding_controls_mapping_and_growth(self):
        from copy import deepcopy
        seed=save_opening_setup(actor=self.ceo,data=self.complete())
        FinancialAdjustmentRequest.objects.filter(pk=seed.pk).delete()
        rows=[]
        for index in range(250):
            row=deepcopy(seed);row.pk=None;row._state.adding=True;row.request_id='OPEN10-TEST-'+str(index)
            row.native_amount=Decimal('0.01');row.rate_to_bdt=Decimal('1.5')
            row.after_values=dict(row.after_values,balance_kind='OTHER_ASSET',opening_identity=str(index))
            rows.append(row)
        self.client.force_login(self.ceo);route=reverse('finance_operations_center')+'?setup=opening'
        measured=[]
        for batch in (rows[:2],rows[2:]):
            FinancialAdjustmentRequest.objects.bulk_create(batch)
            cache.clear();ContentType.objects.clear_cache()
            counts=[]
            for panel in ('','reconciliation'):
                for mode in ('cold','warm'):
                    with CaptureQueriesContext(connection) as queries:
                        start=time.perf_counter();response=self.client.get(route+('&opening_panel='+panel if panel else ''))
                    self.assertEqual(response.status_code,200);self.assertLessEqual(len(queries),8 if panel else 10)
                    counts.append(len(queries));print('STEP10A_GROWTH',len(batch),panel or 'initial',mode,len(queries),round((time.perf_counter()-start)*1000,2))
            measured.append(counts)
            preview=opening_full_reconciliation(self.ceo)
            count=FinancialAdjustmentRequest.objects.count()
            self.assertEqual(preview['closing_totals'][0]['bdt_difference'],Decimal('0.02')*count)
        self.assertEqual(measured[0],measured[1])
        control=deepcopy(rows[0]);control.pk=None;control.request_id='OPEN10-AR-CONTROL'
        control.after_values=dict(control.after_values,balance_kind='AR_CONTROL');control.save()
        self.assertEqual(opening_full_reconciliation(self.ceo)['closing_totals'][0]['debit'],Decimal('2.50'))
        FinancialAdjustmentRequest.objects.filter(pk=rows[0].pk).update(after_values=dict(rows[0].after_values,balance_account_id=None))
        self.assertIsNone(opening_full_reconciliation(self.ceo)['closing_totals'][0]['difference'])

    def test_historical_country_is_not_guessed_and_panel_posts_denied(self):
        from crm.services.financial_adjustments import opening_history_preview
        self.ca_invoice.invoice_region='';self.ca_invoice.save(update_fields=['invoice_region'])
        page=opening_history_preview(self.ceo,'receivables')['history_page']
        self.assertFalse(next(row for row in page if row.pk==self.ca_invoice.pk).entry_url)
        self.client.force_login(self.ceo)
        for panel in ('history','funding','reconciliation'):
            response=self.client.post(reverse('finance_operations_center')+'?setup=opening&opening_panel='+panel,{'action':'activate'})
            self.assertEqual(response.status_code,403)
        self.assertEqual(JournalEntry.objects.count(),0)

from crm.tests import test_step8_financial_completion as funding_fixture

@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class OpeningFundingPreviewTests(TestCase):
    setUpTestData=classmethod(funding_fixture.FundingClassificationTests.setUpTestData.__func__)
    setUp=funding_fixture.FundingClassificationTests.setUp
    journal=funding_fixture.FundingClassificationTests.journal
    operation=funding_fixture.FundingClassificationTests.operation
    leg=funding_fixture.FundingClassificationTests.leg

    def test_existing_principal_fee_and_country_rules_are_reused(self):
        from crm.models import JournalLine
        from crm.services.financial_journal import reverse_journal
        op=self.operation('OPENING-FUNDING')
        principal=self.leg(op,'2','COGS_PRODUCTION_SHIPPING','1000')
        fee=self.leg(op,'3','BANK_FEES','5',fee=True)
        before=list(JournalLine.objects.order_by('pk').values())
        preview=opening_funding_preview(self.ceo)
        self.assertEqual([r['amount'] for r in preview['funding_exceptions']],[Decimal('1000')])
        self.assertEqual(len(preview['funding_page']),1)
        self.client.force_login(self.ceo)
        self.assertContains(self.client.get(reverse('finance_operations_center')+'?setup=opening&opening_panel=funding'),'Not recorded')
        self.assertEqual(list(JournalLine.objects.order_by('pk').values()),before)
        self.assertEqual(len(opening_funding_preview(self.roles['finance'])['funding_exceptions']),1)
        reverse_journal(principal,actor=self.ceo,reason='Isolated reversal',reversal_date=date(2026,12,10))
        self.assertEqual(sum(r['amount'] for r in opening_funding_preview(self.ceo)['funding_exceptions']),0)
