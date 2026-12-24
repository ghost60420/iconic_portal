"""Step 9 setup acceptance uses synthetic records only; never activation."""
from datetime import date
from decimal import Decimal
import json, time, uuid
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.db import connection, IntegrityError, transaction
from django.test.utils import CaptureQueriesContext
from django.core.cache import cache
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.urls import reverse
from crm.models import FinancialAdjustmentRequest, JournalEntry, CashBankAccount, FinancialDocument, FinancialAccount
from crm.forms_financial_core import OpeningBalanceSetupForm, CashBankAccountForm
from crm.services.chart_of_accounts import prepare_step9_financial_setup, account_by_key
from crm.services.financial_adjustments import (
    FinancialAdjustmentError, save_opening_setup, verify_opening_setup, decide_opening_setup,
    opening_setup_initial, post_approved_adjustment, decide_adjustment_request,
)
from crm.tests.test_financial_readiness import FinancialReadinessTests


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class Step9SetupTests(TestCase):
    setUpTestData = classmethod(FinancialReadinessTests.setUpTestData.__func__)
    user = FinancialReadinessTests.user

    def setUp(self):
        prepare_step9_financial_setup(actor=self.ceo, dry_run=False)
        self.finance = self.user('step9-finance', 'Finance')
        self.bank = CashBankAccount.objects.get(gl_account__system_key='RBC_BANK')

    def values(self, **kw):
        d = dict(balance_kind='BANK_CASH',side='CA',currency='CAD',closing_date='2026-12-31',
            balance_status='MISSING',draft_token=str(uuid.uuid4()),bank_account=self.bank.pk,
            source_reference='SYNTHETIC STATEMENT',notes='Isolated closing statement only')
        d.update(kw);return d

    def document(self, record):
        doc=FinancialDocument(source_record=record,document_type='HISTORICAL_EVIDENCE',created_by=self.finance,modified_by=self.finance)
        doc.file.save('synthetic-opening.txt',ContentFile(b'ISOLATED CLOSING STATEMENT'),save=True)
        record.evidence_documents.add(doc)

    def test_missing_and_confirmed_zero_are_distinct_no_posting(self):
        d=self.values();r=save_opening_setup(actor=self.ceo,data=d)
        self.assertIsNone(r.native_amount);self.assertIsNone(r.rate_to_bdt)
        self.assertEqual(r.state,'DRAFT');self.assertEqual(r.journal_date,date(2027,1,1))
        d.update(revision=1,balance_status='ZERO',native_amount='0',balance_direction='DEBIT',reconciliation_notes='Signed cash statement reconciled')
        r=save_opening_setup(actor=self.ceo,data=d,existing=r)
        self.assertEqual(r.native_amount,0)
        self.assertEqual(JournalEntry.objects.count(),0)
        self.bank.refresh_from_db();self.assertFalse(self.bank.is_active)
        with self.assertRaises(FinancialAdjustmentError):save_opening_setup(actor=self.ceo,data=self.values(native_amount='100'))

    def test_duplicate_identity_token_and_stale_edits(self):
        d=self.values();r=save_opening_setup(actor=self.ceo,data=d)
        for new in (d,self.values(source_reference='DIFFERENT STATEMENT',native_amount='999',balance_status='AMOUNT')):
            with self.assertRaises(FinancialAdjustmentError):save_opening_setup(actor=self.ceo,data=new)
        with self.assertRaises(FinancialAdjustmentError):save_opening_setup(actor=self.ceo,data={**d,'revision':0},existing=r)
        self.assertEqual(FinancialAdjustmentRequest.objects.filter(after_values__opening_setup=True).count(),1)

    def test_independent_accountant_then_ceo_self_approval_still_cannot_post(self):
        d=self.values(balance_status='AMOUNT',native_amount='12.34',balance_direction='DEBIT',
            offset_account=account_by_key('OWNER_INVESTMENT').pk,rate_to_cad='1',rate_to_bdt='100',
            reconciliation_notes='Verified synthetic closing statement; no duplicated ledger principal')
        r=save_opening_setup(actor=self.ceo,data=d);self.document(r)
        with self.assertRaises(FinancialAdjustmentError):verify_opening_setup(r,actor=self.ceo,notes='CEO cannot substitute accountant')
        with patch('crm.services.financial_adjustments.timezone.localdate',return_value=date(2026,12,24)):
            with self.assertRaises(FinancialAdjustmentError):verify_opening_setup(r,actor=self.finance,notes='Too early')
        with patch('crm.services.financial_adjustments.timezone.localdate',return_value=date(2027,1,1)):
            r=verify_opening_setup(r,actor=self.finance,notes='Independent accountant synthetic evidence review')
        with self.assertRaises(FinancialAdjustmentError):decide_adjustment_request(r,actor=self.ceo,approve=True,notes='Generic bypass denied')
        with self.assertRaises(FinancialAdjustmentError):decide_opening_setup(r,actor=self.ceo,approve=True,notes='Missing confirmation')
        r=decide_opening_setup(r,actor=self.ceo,approve=True,notes='CEO confirms own draft after accountant review',confirm_self_approval=True)
        self.assertEqual(r.state,'APPROVED')
        with self.assertRaises(FinancialAdjustmentError):post_approved_adjustment(r,actor=self.finance)
        self.assertEqual(JournalEntry.objects.count(),0)
        with self.assertRaises(FinancialAdjustmentError):save_opening_setup(actor=self.ceo,data={**d,'revision':1},existing=r)

    def test_configuration_is_idempotent_preserves_legacy_and_blocks_activation(self):
        before=list(CashBankAccount.objects.order_by('pk').values())
        again=prepare_step9_financial_setup(actor=self.ceo,dry_run=False)
        self.assertEqual(again['inactive_instruments_added'],0)
        self.assertEqual(again['ledger_accounts_added'],0)
        self.assertEqual(list(CashBankAccount.objects.order_by('pk').values()),before)
        data=dict(name=self.bank.name,kind=self.bank.kind,side=self.bank.side,currency=self.bank.currency,
            gl_account=self.bank.gl_account_id,is_active=True)
        f=CashBankAccountForm(data,instance=self.bank,user=self.ceo)
        self.assertFalse(f.is_valid());self.assertIn('is_active',f.errors)

    def test_ordinary_adjustment_cannot_use_incomplete_or_zero_setup_exception(self):
        r=save_opening_setup(actor=self.ceo,data=self.values())
        for changes in ({'after_values':{}},{'after_values':{'opening_setup':True}},
                        {'after_values':{'opening_setup':None,'manual_balance_proposal':True}},
                        {'state':'POSTED'},{'adjustment_type':'MANUAL'},{'native_amount':Decimal('-1')}):
            with self.assertRaises(IntegrityError),transaction.atomic():
                FinancialAdjustmentRequest.objects.filter(pk=r.pk).update(**changes)
        r.refresh_from_db();self.assertEqual(r.state,'DRAFT')

    def test_five_role_country_access_and_get_budgets(self):
        r=save_opening_setup(actor=self.ceo,data=self.values())
        self.document(r);document=r.evidence_documents.get()
        for role in ('Sales','Production Manager','Assigned Production Only'):
            user=self.user('step9-denied-'+role.replace(' ','-'),role,ca=False,bd=False)
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse('finance_operations_center'),{'setup':'opening'}).status_code,403)
            self.assertIn(self.client.get(reverse('financial_document_download',args=[document.pk])).status_code,(403,404))
        bd=self.user('step9-bd','Finance',side='BD',ca=False,bd=True)
        self.client.force_login(bd)
        self.assertEqual(self.client.get(reverse('finance_operations_center'),{'setup':'opening','draft':r.pk}).status_code,404)
        self.assertIn(self.client.get(reverse('financial_document_download',args=[document.pk])).status_code,(403,404))
        for user in (self.ceo,self.finance):
            self.client.force_login(user)
            file_response=self.client.get(reverse('financial_document_download',args=[document.pk]))
            self.assertEqual(file_response.status_code,200)
            self.assertEqual(b''.join(file_response.streaming_content), b'ISOLATED CLOSING STATEMENT')
            for params in ({'setup':'opening'},{'setup':'opening','draft':r.pk}):
                cache.clear();ContentType.objects.clear_cache();metrics=[]
                for mode in ('cold','warm'):
                    with CaptureQueriesContext(connection) as q:
                        start=time.perf_counter();response=self.client.get(reverse('finance_operations_center'),params)
                        elapsed=round((time.perf_counter()-start)*1000,2)
                    self.assertContains(response,'Opening Balance Setup')
                    metrics.append({'mode':mode,'queries':len(q),'ms':elapsed})
                    self.assertLessEqual(len(q),8 if params.get('draft') else 10,[(x['sql'][:180]) for x in q])
                print('STEP9_OPENING_METRICS',json.dumps({'selected':bool(params.get('draft')),'samples':metrics}))

    def test_financial_center_and_transfer_form_query_budgets(self):
        for user in (self.ceo,self.finance):
            self.client.force_login(user)
            for route,args,params,limit in (('finance_operations_center',(),{'side':'CA'},10),
                ('finance_operations_center',(),{'side':'BD'},10),
                ('finance_operation_create',('money-transfer',),{},8)):
                cache.clear();ContentType.objects.clear_cache()
                for mode in ('cold','warm'):
                    with CaptureQueriesContext(connection) as q:
                        t=time.perf_counter();response=self.client.get(reverse(route,args=args),params)
                        ms=round(1000*(time.perf_counter()-t),2)
                    expected=403 if user==self.finance and params.get('side')=='BD' else 200
                    self.assertEqual(response.status_code,expected)
                    self.assertLessEqual(len(q),limit,[row['sql'][:220] for row in q])
                    print('STEP9_ROUTE',json.dumps({'route':route,'params':params,'role':'ceo' if user==self.ceo else 'finance','mode':mode,'queries':len(q),'ms':ms}))

    def transfer_form(self, status='PENDING', service='TAPTAP_SEND', **changes):
        from crm.forms_finance_operations import MoneyTransferOperationForm
        from crm.services.finance_operations import workflow_definition
        destination=CashBankAccount.objects.get(gl_account__system_key='BANGLADESH_BANK')
        data=dict(transaction_date='2026-12-24',side='CA',currency='CAD',reference='SYNTHETIC-'+status+'-'+service,
            business_purpose='FACTORY_FUNDING',notes='Synthetic transfer for isolated verification',
            transfer_type='CA_TO_BD',transfer_service=service,from_account=self.bank.pk,to_account=destination.pk,
            amount='100',receiving_currency='BDT',expected_receiving_amount='10000',provider_exchange_rate='100',
            transfer_fee='2',fee_currency='CAD',rate_to_cad='1',rate_to_bdt='100',transfer_status=status)
        if status=='RECEIVED':data.update(destination_amount='9900',receiving_confirmed='on')
        if service=='CASH_TRANSFER':data['to_account']=CashBankAccount.objects.get(gl_account__system_key='FACTORY_CASH').pk
        if service=='OTHER':data['other_transfer_service']='Documented provider'
        data.update(changes)
        return MoneyTransferOperationForm(data,user=self.ceo,workflow=workflow_definition('money-transfer'),setup_tracking=True)

    def test_transfers_track_pending_received_cancelled_fees_and_difference_without_posting(self):
        from crm.services.finance_operations import save_draft_operation, submit_operation, FinanceOperationError
        for status in ('PENDING','RECEIVED','CANCELLED'):
            for service in ('TAPTAP_SEND','WISE','BANK_WIRE','CASH_TRANSFER','OTHER'):
                form=self.transfer_form(status,service);self.assertTrue(form.is_valid(),form.errors)
                draft=save_draft_operation(form.build_operation(),actor=self.ceo)
                self.assertEqual(draft.details['transfer_status'],status)
                self.assertEqual(Decimal(draft.details['transfer_fee']),2)
                self.assertEqual(Decimal(draft.details['receipt_difference']) if status=='RECEIVED' else draft.details['receipt_difference'],Decimal('-100') if status=='RECEIVED' else None)
                self.assertFalse(draft.primary_journal_id)
                with self.assertRaises(FinanceOperationError):submit_operation(draft,actor=self.ceo)
                with self.assertRaises(FinanceOperationError):save_draft_operation(form.build_operation(),actor=self.ceo)
        self.assertEqual(JournalEntry.objects.count(),0)
        for changes in ({'receiving_confirmed':''},{'destination_amount':''},{'currency':'USD'},{'fee_currency':'USD'}):
            self.assertFalse(self.transfer_form('RECEIVED',**changes).is_valid(),changes)

    def test_account_defaults_never_select_inactive_instruments_or_override_selection(self):
        from crm.services.financial_permissions import verified_payment_defaults, prepare_bank_field
        from django import forms
        instruments=list(CashBankAccount.objects.select_related('gl_account'))
        with override_settings(FINANCIAL_BANK_TRACKING_ENABLED=True):
            self.assertEqual(verified_payment_defaults(instruments,side='CA',currency='CAD'),{})
            # Isolated future activation fixture only; no production flags changed.
            for account in instruments:
                account.is_active=True;account.gl_account.is_active=True
            defaults=verified_payment_defaults(instruments,side='CA',currency='CAD')
            self.assertEqual(defaults['bank_transfer'],self.bank.pk)
            self.assertEqual(defaults['e_transfer'],self.bank.pk)
            self.assertEqual(set(defaults),{'bank_transfer','e_transfer','cash','paypal'})
            usd=verified_payment_defaults(instruments,side='CA',currency='USD')
            self.assertEqual(set(usd),{'bank_transfer','paypal'})
            for bound,initial in ((False,{'account':999}),(True,{})):
                form=forms.Form(data={'account':123} if bound else None,initial=initial)
                form.fields['account']=forms.ModelChoiceField(queryset=CashBankAccount.objects.all())
                prepare_bank_field(form,'account',transaction_date=date(2027,1,1),side='CA',currency='CAD',accounts=instruments)
                self.assertEqual(form.initial,initial)

    def test_opening_schedules_reconcile_without_double_counting_controls(self):
        from crm.services.financial_adjustments import opening_reconciliation
        for kind,amount in (('RECEIVABLE','10'),('AR_CONTROL','12')):
            save_opening_setup(actor=self.ceo,data=self.values(balance_kind=kind,bank_account='',
                balance_account=account_by_key('ACCOUNTS_RECEIVABLE').pk,balance_status='AMOUNT',native_amount=amount,
                customer=self.ca_customer.pk if kind=='RECEIVABLE' else '',balance_direction='DEBIT'))
        row=next(r for r in opening_reconciliation(self.ceo) if r['title']=='Customer receivables')
        self.assertEqual(row['details'],10);self.assertEqual(row['control'],12)
        self.assertEqual(row['difference'],-2);self.assertFalse(row['matched']);self.assertIsNone(row['recorded'])
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_optional_ceo_finance_is_scoped_bounded_and_does_not_claim_balances(self):
        from crm.models import FinanceOperation
        from crm.services.finance_operations import save_draft_operation
        for user in (self.ceo,self.finance):
            self.client.force_login(user)
            cache.clear();ContentType.objects.clear_cache()
            for mode in ('cold','warm'):
                with CaptureQueriesContext(connection) as q:
                    started=time.perf_counter();response=self.client.get(reverse('main_dashboard'),{'widget':'finance','details':'setup'})
                    elapsed=round(1000*(time.perf_counter()-started),2)
                self.assertContains(response,'Balance unavailable');self.assertLessEqual(len(q),8)
                print('STEP9_FINANCE_WIDGET',json.dumps({'mode':mode,'queries':len(q),'ms':elapsed}))
        for i in range(40):
            form=self.transfer_form(reference='GROWTH-'+str(i));self.assertTrue(form.is_valid(),form.errors)
            save_draft_operation(form.build_operation(),actor=self.ceo)
        with CaptureQueriesContext(connection) as q:
            response=self.client.get(reverse('main_dashboard'),{'widget':'finance','details':'setup'})
        self.assertLessEqual(len(q),8);self.assertEqual(response.status_code,200)
        for role in ('Sales','Production Manager','Assigned Production Only'):
            user=self.user('setup-widget-'+role.replace(' ','-'),role,ca=False,bd=False)
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse('main_dashboard'),{'widget':'finance','details':'setup'}).status_code,403)


    def test_transfer_draft_round_trip_and_bounded_detail_with_audit_growth(self):
        from crm.models import FinanceOperation, FinancialAuditEvent
        self.client.force_login(self.ceo)
        url = reverse('finance_operation_create', args=['money-transfer'])
        response = self.client.post(url, {**dict(self.transfer_form().data), 'action': 'draft'})
        self.assertEqual(response.status_code, 302)
        draft = FinanceOperation.objects.latest('pk')
        content_type = ContentType.objects.get_for_model(draft)
        counts = []
        for size in (1, 40):
            if size == 40:
                from django.contrib.auth import get_user_model
                for index in range(39):
                    # Some actors intentionally have no employee profile.
                    actor = get_user_model().objects.create_user(username=f'audit-actor-{index}')
                    if index % 2:
                        from crm.models import EmployeeProfile
                        EmployeeProfile.objects.update_or_create(user=actor, defaults={'display_name': f'Audit colleague {index}'})
                    FinancialAuditEvent.objects.create(content_type=content_type, object_id=draft.pk,
                        actor=actor, action='DRAFT_SAVED', reason='Synthetic audit growth only')
            for route, params in ((response.url, {}), (url, {'draft': draft.pk})):
                cache.clear(); ContentType.objects.clear_cache()
                for mode in ('cold', 'warm'):
                    with CaptureQueriesContext(connection) as queries:
                        started = time.perf_counter()
                        page = self.client.get(route, params)
                        milliseconds = round((time.perf_counter() - started) * 1000, 2)
                    self.assertEqual(page.status_code, 200)
                    self.assertLessEqual(len(queries), 8)
                    counts.append(len(queries))
                    print('STEP9_TRANSFER_DETAIL', size, route, mode, len(queries), milliseconds)
        self.assertEqual(counts[:4], counts[4:])
        for user, expected in ((self.finance, 200),
            (self.user('detail-sales', 'Sales', ca=False, bd=False), 404),
            (self.user('detail-production', 'Production Manager', ca=False, bd=False), 403),
            (self.user('detail-restricted', 'Assigned Production Only', ca=False, bd=False), 403)):
            self.client.force_login(user); cache.clear(); ContentType.objects.clear_cache()
            for mode in ('cold', 'warm'):
                with CaptureQueriesContext(connection) as queries:
                    page = self.client.get(response.url)
                self.assertEqual(page.status_code, expected)
                self.assertLessEqual(len(queries), 8)
                print('STEP9_TRANSFER_ROLE', user.username, mode, len(queries), expected)
        self.client.force_login(self.ceo)
        received = {**dict(self.transfer_form('RECEIVED').data), 'reference': draft.reference,
                    'action': 'draft', 'draft_id': draft.pk}
        self.assertEqual(self.client.post(url, received).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.details['transfer_status'], 'RECEIVED')
        self.assertTrue(draft.details['receiving_confirmed'])
        self.assertEqual(draft.details['receiving_confirmed_by'], self.ceo.pk)
        self.assertContains(self.client.get(response.url), 'all posting disabled')
        duplicate = self.client.post(url, {**received, 'draft_id': ''})
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(FinanceOperation.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 0)


from crm.tests import test_step8_financial_completion as funding_fixture
@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True)
class Step9ExecutiveFundingTests(TestCase):
    setUpTestData=classmethod(funding_fixture.FundingClassificationTests.setUpTestData.__func__)
    setUp=funding_fixture.FundingClassificationTests.setUp
    populated=funding_fixture.FundingClassificationTests.populated
    journal=funding_fixture.FundingClassificationTests.journal
    operation=funding_fixture.FundingClassificationTests.operation
    leg=funding_fixture.FundingClassificationTests.leg

    def test_executive_summary_excludes_funding_principal_and_keeps_fee_once(self):
        from crm.services.ceo_executive import modern_financial_summary
        self.populated();op=self.operation('CEO-SUMMARY')
        self.leg(op,'PRINCIPAL','COGS_PRODUCTION_SHIPPING','1000')
        self.leg(op,'FEE','BANK_FEES','5',fee=True)
        self.leg(op,'REVENUE','PRODUCT_SALES','900',revenue=True)
        before=list(JournalEntry.objects.values())
        with CaptureQueriesContext(connection) as q:
            summary=modern_financial_summary(self.ceo,today=funding_fixture.DAY)
        bd=next(c for c in summary['countries'] if c['side']=='BD')
        row=next(r for r in bd['rows'] if r['currency']=='BDT')
        self.assertEqual(row['revenue'],10000);self.assertEqual(row['expenses'],6005)
        self.assertEqual(row['production_cost'],3000);self.assertEqual(row['operating_cost'],3005)
        self.assertEqual(row['recorded_result'],3995)
        self.assertEqual(list(JournalEntry.objects.values()),before)
        self.assertLessEqual(len(q),3)
