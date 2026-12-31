"""Preparation and year rollover in isolated data; activation stays locked."""
from datetime import date
from unittest.mock import patch
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.core.cache import cache
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from crm.tests import test_step9_financial_setup as fixture
from crm.models import FinancialPeriod, FinancialAdjustmentRequest, FinancialAuditEvent, JournalEntry, CashBankAccount
from crm.services.chart_of_accounts import prepare_2027_readiness, ChartOfAccountsError
from crm.services.financial_adjustments import opening_checklist, financial_year_readiness, save_opening_setup
from crm.services.financial_journal import resolve_open_financial_period, JournalError


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class FinancialYearReadinessTests(TestCase):
    setUpTestData = classmethod(fixture.Step9SetupTests.setUpTestData.__func__)
    setUp = fixture.Step9SetupTests.setUp
    user = fixture.Step9SetupTests.user
    values = fixture.Step9SetupTests.values

    def test_preparation_is_missing_not_zero_idempotent_and_preserves_sources(self):
        banks = list(CashBankAccount.objects.order_by('pk').values())
        periods = list(FinancialPeriod.objects.order_by('pk').values())
        out = prepare_2027_readiness(actor=self.ceo, dry_run=True)
        self.assertEqual(out['missing_amount_drafts_added'],37)
        self.assertFalse(FinancialAdjustmentRequest.objects.exists())
        self.assertEqual(list(FinancialPeriod.objects.order_by('pk').values()), periods)
        out = prepare_2027_readiness(actor=self.ceo, dry_run=False)
        self.assertEqual(out['periods_added'],24)
        self.assertEqual(out['missing_amount_drafts_added'],37)
        for row in FinancialAdjustmentRequest.objects.all():
            self.assertIsNone(row.native_amount)
            self.assertIsNone(row.rate_to_cad)
            self.assertIsNone(row.rate_to_bdt)
            self.assertEqual(row.state,'DRAFT')
            self.assertEqual(row.after_values['form_values']['source_reference'],'')
            self.assertEqual(row.after_values['activation'],'DISABLED')
        audit = FinancialAuditEvent.objects.count()
        again = prepare_2027_readiness(actor=self.ceo, dry_run=False)
        self.assertEqual((again['periods_added'],again['missing_amount_drafts_added']),(0,0))
        self.assertEqual(FinancialAuditEvent.objects.count(),audit)
        self.assertEqual(list(CashBankAccount.objects.order_by('pk').values()),banks)
        self.assertFalse(JournalEntry.objects.exists())

    def test_existing_drafts_closed_periods_and_overlap_are_preserved(self):
        record = save_opening_setup(actor=self.ceo,data=self.values(balance_status='ZERO',native_amount='0'))
        original = FinancialAdjustmentRequest.objects.filter(pk=record.pk).values().get()
        closed = FinancialPeriod.objects.create(name='Existing January closed',start_date=date(2027,1,1),end_date=date(2027,1,31),side='CA',state='CLOSED')
        result=prepare_2027_readiness(actor=self.ceo,dry_run=False)
        self.assertEqual(result['periods_added'],23)
        self.assertEqual(result['missing_amount_drafts_added'],36)
        closed.refresh_from_db();self.assertEqual(closed.state,'CLOSED')
        self.assertEqual(FinancialAdjustmentRequest.objects.filter(pk=record.pk).values().get(),original)
        with self.assertRaises(JournalError):resolve_open_financial_period(date(2027,1,1),'CA')
        FinancialPeriod.objects.create(name='Overlapping',start_date=date(2027,2,10),end_date=date(2027,3,2),side='BD')
        with self.assertRaises(ChartOfAccountsError):prepare_2027_readiness(actor=self.ceo,dry_run=False)

    def test_calendar_resolution_all_months_and_readiness_do_not_activate(self):
        prepare_2027_readiness(actor=self.ceo,dry_run=False)
        banks=list(CashBankAccount.objects.select_related('gl_account'))
        checklist=opening_checklist(self.ceo,banks)
        for month in range(1,13):
            for side in ('CA','BD'):
                self.assertEqual(resolve_open_financial_period(date(2027,month,1),side).side,side)
        for day,recognized in ((date(2026,12,31),False),(date(2027,1,1),True)):
            with patch('crm.services.financial_adjustments.timezone.localdate',return_value=day):
                view=financial_year_readiness(self.ceo,checklist)
            self.assertEqual(view['year_recognized'],recognized)
            self.assertTrue(view['calendar_ready'])
            self.assertEqual((view['drafts'],view['missing_balances'],view['missing_documents']),(37,37,37))
            self.assertEqual((checklist['prepared'],checklist['verified'],checklist['approved']),(0,0,0))
        self.assertFalse(JournalEntry.objects.exists())

    def test_existing_permissions_and_country_scoping(self):
        for user in (self.finance,self.user('yr-sales','Sales',ca=False,bd=False),
            self.user('yr-prod','Production Manager',ca=False,bd=False),
            self.user('yr-restricted','Assigned Production Only',ca=False,bd=False)):
            with self.assertRaises(ChartOfAccountsError):prepare_2027_readiness(actor=user,dry_run=False)
        prepare_2027_readiness(actor=self.ceo,dry_run=False)
        bd=self.user('yr-bd','Finance',side='BD',ca=False,bd=True)
        self.client.force_login(bd)
        r=self.client.get(reverse('finance_operations_center'),{'setup':'opening'})
        self.assertEqual(r.status_code,200)
        self.assertEqual([v['side'] for v in r.context['year_readiness']['calendar_rows']],['BD'])
        self.assertEqual(r.context['year_readiness']['drafts'],19)

    def test_initial_and_optional_query_budgets_with_record_growth(self):
        import time
        prepare_2027_readiness(actor=self.ceo,dry_run=False)
        self.client.force_login(self.ceo)
        measurements=[]
        for size in (37,237):
            if size==237:
                for index in range(200):
                    save_opening_setup(actor=self.ceo,data={**self.values(),'bank_account':'','balance_kind':'OTHER_ASSET','source_reference':f'isolated schedule {index}'})
            for panel,limit in (('',10),('reconciliation',8),('history',8),('funding',8)):
                cache.clear();ContentType.objects.clear_cache()
                for state in ('cold','warm'):
                    with CaptureQueriesContext(connection) as queries:
                        start=time.perf_counter();response=self.client.get(reverse('finance_operations_center'),{'setup':'opening',**({'opening_panel':panel} if panel else {})});ms=round((time.perf_counter()-start)*1000,2)
                    self.assertEqual(response.status_code,200)
                    self.assertLessEqual(len(queries),limit,(panel,state,[q['sql'] for q in queries]))
                    measurements.append(dict(size=size,panel=panel or 'initial',state=state,queries=len(queries),ms=ms))
        for a,b in zip(measurements[:8],measurements[8:]):self.assertEqual(a['queries'],b['queries'])
        print('READINESS_PERFORMANCE',measurements)
