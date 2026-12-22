"""Step 6 read-only reporting, country/role isolation and populated query budgets."""
import json
import time
from datetime import date
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from crm.models import (CashBankAccount, FinanceOperation, ExpenseCategory, ExpenseRecord,
    FinancialAccount, JournalEntry, JournalLine, ProductionOrder, ProductionCostRecord,
    Supplier, SupplierBill, AccountingEntry)
from crm.tests import test_invoice_payment_live_fix as payment_fixture
from crm.services.chart_of_accounts import account_by_key
from crm.services.financial_currency import resolve_currency_snapshot
from crm.services.financial_journal import create_draft_journal, post_journal, reverse_journal, JournalLineSpec
from crm.services.financial_reporting import (ReportFilters, bangladesh_center_summary,
    bangladesh_center_panel, bangladesh_expense_categories)

D=Decimal
DAY=date(2026,12,10)
FILTERS=ReportFilters(start_date=date(2026,12,1),end_date=date(2026,12,31),side='BD')
PANELS=('categories','expenses','funding','production','suppliers','trend','legacy')

@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True,FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False,FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False,FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class Step6BangladeshTests(TestCase):
    setUpTestData=classmethod(payment_fixture.InvoicePaymentLiveFixTests.setUpTestData.__func__)

    def setUp(self):
        self.roles={'ceo':self.ceo}
        for key,name,side in [('sales','Sales','CA'),('finance','Finance','BD'),('production','Production Manager','BD')]:
            user=get_user_model().objects.create_user(username='step6-'+key)
            user.groups.add(Group.objects.get_or_create(name=name)[0])
            user.access.role=side;user.access.can_accounting_bd=(key=='finance');user.access.can_accounting_ca=False;user.access.save()
            self.roles[key]=user
        restricted=get_user_model().objects.create_user(pk=16,username='step6-restricted')
        restricted.groups.add(Group.objects.get_or_create(name='Assigned Production Only')[0])
        restricted.access.can_production=True;restricted.access.save();self.roles['restricted']=restricted
        self.bank=self.bd_bank
        self.supplier=Supplier.objects.create(code='STEP6-SUP',name='Isolated supplier',side='BD',default_currency='BDT',created_by=self.ceo)
        self.order=ProductionOrder.objects.create(title='Isolated Bangladesh order',customer=self.customer,factory_location='BD',qty_total=100)
        self.client.force_login(self.ceo)

    def journal(self,ref,key,amount,*,side='BD',currency='BDT',revenue=False,order=None):
        snapshot=resolve_currency_snapshot(native_amount=str(amount),currency=currency,transaction_date=DAY,
            rate_to_cad='0.01' if currency=='BDT' else '1',rate_to_bdt='1' if currency=='BDT' else '100',actor=self.ceo)
        cost=JournalLineSpec(key,credit=D(amount) if revenue else D(0),debit=D(0) if revenue else D(amount),
            supplier=None if revenue else self.supplier,production_order=order)
        balance=JournalLineSpec('BANGLADESH_BANK' if side=='BD' else 'CANADIAN_BANK',debit=D(amount) if revenue else D(0),credit=D(0) if revenue else D(amount))
        journal=create_draft_journal(journal_date=DAY,reference=ref,description='Isolated Step 6 fixture',side=side,
            snapshot=snapshot,source_key='STEP6:'+ref,source_record=self.customer,actor=self.ceo,lines=(cost,balance))
        return post_journal(journal,actor=self.ceo)

    def operation(self,ref,*,state='APPROVED',confirmed=True,status='RECEIVED',journal=None):
        return FinanceOperation.objects.create(operation_number=ref,operation_type='ACCOUNT_TRANSFER',state=state,
            transaction_date=DAY,side='CA',currency='CAD',total_amount=10,rate_to_cad=1,rate_to_bdt=100,amount_cad=10,amount_bdt=1000,
            from_account=self.ca_bank,to_account=self.bank,primary_journal=journal,created_by=self.ceo,
            details={'tracking_version':1,'transfer_status':status,'receiving_confirmed':confirmed,'destination_currency':'BDT',
                'destination_amount':'1000.00','expected_receiving_amount':'1000.00','transfer_fee':'1.00','fee_currency':'CAD'})

    def populated(self):
        revenue=self.journal('BD-SALE','PRODUCT_SALES','10000',revenue=True)
        rent=self.journal('BD-RENT','FACTORY_RENT','2000')
        self.journal('BD-PAYROLL','BANGLADESH_SALARIES','1000')
        self.journal('BD-FABRIC','COGS_FABRIC','3000',order=self.order)
        self.journal('BD-USD','FACTORY_RENT','17',currency='USD')
        self.journal('CA-EXP','FACTORY_RENT','55',side='CA',currency='CAD')
        self.operation('FUND-CONFIRMED');self.operation('FUND-DRAFT',state='DRAFT');self.operation('FUND-UNCONFIRMED',confirmed=False)
        self.operation('FUND-CANCELLED',state='REJECTED',status='CANCELLED')
        ProductionCostRecord.objects.create(production_order=self.order,category='FABRIC',estimated_amount=2500,actual_amount=3000,
            currency='BDT',rate_to_cad=D('.01'),rate_to_bdt=1,cost_date=DAY,approval_status='APPROVED',created_by=self.ceo)
        SupplierBill.objects.create(supplier=self.supplier,bill_number='BD-SUP-BILL',bill_date=DAY,due_date=DAY,currency='BDT',
            amount_before_tax=2000,total_amount=2000,rate_to_cad=D('.01'),rate_to_bdt=1,amount_cad=20,amount_bdt=2000,
            expense_account=account_by_key('FACTORY_RENT'),side='BD',approval_status='APPROVED',remaining_amount=700,paid_amount=1300,created_by=self.ceo)
        # An approved expense mirror and legacy row must not inflate the ledger.
        ExpenseRecord.objects.create(expense_number='MIRROR',expense_date=DAY,category=ExpenseCategory.objects.get(code='FACTORY_RENT'),
            side='BD',currency='BDT',amount_before_tax=2000,total_amount=2000,rate_to_cad=D('.01'),rate_to_bdt=1,
            amount_cad=20,amount_bdt=2000,description='Same rent as ledger',journal=rent,approval_status='APPROVED',created_by=self.ceo)
        AccountingEntry.objects.create(date=DAY,side='BD',direction='OUT',currency='BDT',amount_original=2000,
            rate_to_cad=D('100'),rate_to_bdt=1,description='Legacy mirror')
        return revenue,rent

    def test_summary_uses_one_ledger_and_keeps_currencies_entities_and_funding_separate(self):
        self.populated()
        cards={r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}
        expected={'Local sales revenue':D('10000'),'Funding received from Canada':D('1000'),
            'Total operating expenses':D('3000'),'Total production expenses':D('3000'),
            'Staff salaries & payroll':D('1000'),'Outstanding supplier payments':D('700'),
            'Operating profit / loss':D('4000'),'Average daily operating cost':D('96.77')}
        for key,value in expected.items():self.assertEqual(cards[key],value,key)
        self.assertIsNone(cards['Verified bank balance']);self.assertIsNone(cards['Verified cash balance'])
        usd={r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'USD')}
        self.assertEqual(usd['Total operating expenses'],D('17'))
        self.assertIsNone(usd['Funding received from Canada'])

    def test_reversals_and_misclassified_transfer_do_not_become_local_revenue(self):
        _,rent=self.populated();reverse_journal(rent,actor=self.ceo,reason='Isolated reversal')
        transfer=self.journal('WRONG-REVENUE','PRODUCT_SALES','999',revenue=True)
        self.operation('MISCLASSIFIED',journal=transfer)
        # Also exclude the corresponding reversal of a transfer journal.
        reverse_journal(transfer,actor=self.ceo,reason='Isolated correction')
        result={r['label']:r['value'] for r in bangladesh_center_summary(FILTERS,'BDT')}
        self.assertEqual(result['Local sales revenue'],D('10000'))
        self.assertEqual(result['Total operating expenses'],D('1000'))

    def test_category_aliases_do_not_duplicate_expenses_and_existing_cost_estimates_remain_separate(self):
        self.populated()
        ExpenseCategory.objects.create(code='ALIAS',name='Factory rent alias',default_account=account_by_key('FACTORY_RENT'),created_by=self.ceo)
        rows=bangladesh_expense_categories(FILTERS,'BDT')
        rent=[r for r in rows if r['code']=='6020'];self.assertEqual(len(rent),1);self.assertEqual(rent[0]['amount'],D('2000'))
        self.assertEqual(sum((r['amount'] or D(0)) for r in rows),D('6000'))
        cost=bangladesh_center_panel('production',FILTERS,'BDT')['rows'][0]
        self.assertEqual(cost['actual'],D('3000'));self.assertEqual(cost['estimate'],D('2500'))
        self.assertEqual(cost['difference'],D('500'));self.assertEqual(cost['per_garment'],D('30'))
        self.assertIsNone(cost['overhead'])

    def measure(self,panel='',limit=10):
        cache.clear();ContentType.objects.clear_cache();samples=[]
        for mode in ('cold','warm'):
            with CaptureQueriesContext(connection) as queries:
                start=time.perf_counter();response=self.client.get(reverse('finance_operations_center'),
                    {'side':'BD','bd_panel':panel,'start':'2026-12-01','end':'2026-12-31'})
                ms=round((time.perf_counter()-start)*1000,2)
            self.assertEqual(response.status_code,200,response.content[:150])
            self.assertLessEqual(len(queries),limit,(panel,mode,[q['sql'][:130] for q in queries]))
            samples.append((mode,len(queries),ms))
        print('STEP6_METRIC',json.dumps({'panel':panel or 'overview','samples':samples}),flush=True)
        return [s[1] for s in samples]

    def test_populated_cold_warm_and_growth_budgets(self):
        self.populated();baseline={p:self.measure(p,8 if p else 10) for p in ('',)+PANELS}
        # Add distinct actors, suppliers and orders plus 120 cost journals.
        for index in range(120):
            self.journal('GROW-'+str(index),'FACTORY_RENT','1',order=self.order)
        for p in ('',)+PANELS:
            self.assertEqual(self.measure(p,8 if p else 10),baseline[p],p)
        self.assertEqual(len(bangladesh_center_panel('expenses',FILTERS,'BDT')['page']),25)

    def test_five_role_boundaries_and_country_revocation(self):
        self.populated()
        for role,user in self.roles.items():
            self.client.force_login(user)
            for panel in PANELS:
                response=self.client.get(reverse('finance_operations_center'),{'side':'BD','bd_panel':panel})
                self.assertEqual(response.status_code,200 if role in ('ceo','finance') else 403,(role,panel))
                if response.status_code==200:self.assertIn('no-store',response['Cache-Control'])
        finance=self.roles['finance'];finance.access.can_accounting_bd=False;finance.access.can_accounting_ca=True;finance.access.role='CA';finance.access.save()
        self.client.force_login(finance)
        self.assertEqual(self.client.get(reverse('finance_operations_center'),{'side':'BD','bd_panel':'expenses'}).status_code,403)

    def test_gets_never_modify_financial_records_permissions_or_activation(self):
        self.populated()
        models=(JournalEntry,JournalLine,FinanceOperation,ExpenseRecord,ProductionCostRecord,SupplierBill,FinancialAccount,CashBankAccount)
        before={m: list(m.objects.order_by('pk').values()) for m in models}
        for panel in ('',)+PANELS:self.client.get(reverse('finance_operations_center'),{'side':'BD','bd_panel':panel})
        self.assertEqual(before,{m:list(m.objects.order_by('pk').values()) for m in models})
        for journal in JournalEntry.objects.filter(state__in=('POSTED','REVERSED')):
            for debit,credit in [('native_debit','native_credit'),('cad_debit','cad_credit'),('bdt_debit','bdt_credit')]:
                self.assertEqual(sum(getattr(l,debit)-getattr(l,credit) for l in journal.lines.all()),D(0))

    def test_bd_only_finance_default_link_uses_existing_country_scope(self):
        self.populated()
        self.client.force_login(self.roles['finance'])
        url=reverse('finance_operations_center')
        cache.clear();ContentType.objects.clear_cache();samples=[]
        for mode in ('cold','warm'):
            with CaptureQueriesContext(connection) as queries:
                start=time.perf_counter();response=self.client.get(url)
                elapsed=round((time.perf_counter()-start)*1000,2)
            self.assertEqual(response.status_code,200)
            self.assertTrue(response.context['bd_overview'])
            self.assertEqual(response.context['currency'],'BDT')
            self.assertLessEqual(len(queries),10)
            samples.append((mode,len(queries),elapsed))
        print('STEP6_DEFAULT_SCOPE_METRIC',json.dumps(samples),flush=True)
        explicit=self.client.get(url,{'side':'BD'})
        self.assertEqual(response.context['bd_cards'],explicit.context['bd_cards'])
        self.assertEqual(self.client.get(url,{'bd_panel':'expenses'}).status_code,200)
        self.assertEqual(self.client.get(url,{'side':'CA'}).status_code,403)
        self.client.force_login(self.ceo)
        self.assertEqual(self.client.get(url,{'bd_panel':'expenses'}).status_code,404)

    def test_theme_selector_is_independent_and_invalid_filters_fail_closed(self):
        response=self.client.get(reverse('finance_operations_center'))
        for theme in ('Iconic Luxury','Modern Corporate','Clean Professional'):self.assertContains(response,theme)
        self.assertContains(response,'iconic-theme-'+str(self.ceo.pk))
        self.assertContains(response,'Saved for your account on this browser')
        for params in ({'currency':'GBP'},{'account':'-2'},{'supplier':'x'},{'bd_panel':'unknown'},{'start':'2026-12-31','end':'2026-12-01'}):
            self.assertEqual(self.client.get(reverse('finance_operations_center'),{'side':'BD',**params}).status_code,404)
        self.assertEqual(self.client.post(reverse('finance_operations_center')+'?side=BD',{}).status_code,405)

    def test_filters_and_pagination_keep_country_and_currency(self):
        self.populated()
        for index in range(30):self.journal('PAGE-'+str(index),'FACTORY_RENT','1')
        filtered=bangladesh_center_panel('expenses',FILTERS,'BDT',supplier_id=self.supplier.pk,account_id=account_by_key('FACTORY_RENT').pk,page=2)
        self.assertGreater(len(filtered['page']),0)
        self.assertTrue(all(r.journal.side=='BD' and r.journal.currency=='BDT' and r.supplier_id==self.supplier.pk for r in filtered['page']))
