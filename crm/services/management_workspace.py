"""Bounded read models for existing dashboards; planning never posts accounting.

Shared by CEO/Daily Operations and Financial Center. The separate helper keeps
query/permission checks in one place instead of duplicating report calculations.
"""
from datetime import timedelta
from decimal import Decimal
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, F, Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from crm.models import CRMSetting, Invoice, SupplierBill, FactoryRunningCostDefault
from crm.services.financial_permissions import (can_view_sensitive_financials, accessible_financial_sides,
    scope_invoices_for_user, scope_supplier_bills_for_user)
from crm.templatetags.crm_groups import can_access

HEALTH_WEIGHTS = {'Financial health':30,'Sales performance':20,'Production performance':20,
                  'Customer satisfaction':10,'Employee performance':10,'Operational efficiency':10}
CHECKLIST = ('Review customer payments','Review outstanding invoices','Record daily expenses',
    'Review supplier obligations','Review bank transactions','Review payroll requirements',
    'Review pending approvals','Review factory funding','Review reconciliation status')

def reporting_period(params):
    today=timezone.localdate();period=params.get('period','monthly')
    starts={'daily':today,'weekly':today-timedelta(days=today.weekday()),'monthly':today.replace(day=1),
            'quarterly':today.replace(month=((today.month-1)//3)*3+1,day=1),'yearly':today.replace(month=1,day=1)}
    start=parse_date(params.get('start','')) if period=='custom' else starts.get(period,starts['monthly'])
    end=parse_date(params.get('end','')) if period=='custom' else today
    if not start or not end or end<start or (end-start).days>3660:raise ValidationError('Choose a valid range of at most ten years.')
    return start,end

def manager(user):
    return can_access(user,'can_view_ceo_tools')

def finance_allowed(user):
    return can_view_sensitive_financials(user) and bool(accessible_financial_sides(user))

def settings_value():
    row=CRMSetting.objects.filter(category='management_planning',key='modernization',is_active=True).first()
    return row.value if row else {}

def health_context(user):
    if not manager(user):raise PermissionDenied
    config=settings_value();config.setdefault('health_threshold',70);weights=config.get('health_weights',HEALTH_WEIGHTS)
    # No reliable customer-satisfaction series or activated openings exists.
    # A partial weighted average would misleadingly reward missing dimensions.
    sources={'Financial health':'Verified bank openings, reconciled receivables/payables and cash coverage',
        'Sales performance':'Existing assigned-lead conversion and closed-deal KPIs',
        'Production performance':'Existing order deadlines and completion timestamps',
        'Customer satisfaction':'Verified customer feedback; no supported source is configured',
        'Employee performance':'Existing role-specific KPI scorecards',
        'Operational efficiency':'Verified task completion and cycle-time measurements'}
    return {'title':'Business health · proposed methodology','health_rows':[{'name':k,'weight':weights[k],'source':sources[k]} for k in HEALTH_WEIGHTS],
        'health_score':None,'config':config,'weights':weights,'can_configure':True,
        'explanation':'Overall score withheld: important financial and customer-satisfaction inputs are insufficient. Proposed formula: sum of verified dimension scores × approved weights / 100. No missing dimension is replaced with zero.'}

def analysis_context(user,params):
    if not finance_allowed(user):raise PermissionDenied
    from crm.services.ceo_executive import modern_financial_summary
    start,end=reporting_period(params)
    context=modern_financial_summary(user,today=timezone.localdate(),start_date=start,end_date=end)
    side=params.get('side','')
    if side and side not in accessible_financial_sides(user):raise PermissionDenied
    if side:context['countries']=[c for c in context['countries'] if c['side']==side]
    for country in context['countries']:
        for row in country['rows']:
            revenue=row.get('revenue');expenses=row.get('expenses')
            row['margin']=((revenue-expenses)/revenue*100).quantize(Decimal('.01')) if revenue and expenses is not None else None
            peak=max(abs(revenue or 0),abs(expenses or 0),1)
            row['revenue_bar']=float(max(0,revenue or 0)/peak*100)
            row['expense_bar']=float(max(0,expenses or 0)/peak*100)
    context.update(title='Financial analysis',start=start,end=end,period=params.get('period','monthly'),
        explanation='Recorded native-currency activity only. Funding principal is excluded. Figures are incomplete until reconciliation; cash and final net profit are not verified.')
    return context

def forecast_context(user,params):
    if not finance_allowed(user):raise PermissionDenied
    today=timezone.localdate();sides=accessible_financial_sides(user);config=settings_value()
    receipts=scope_invoices_for_user(Invoice.objects.filter(is_archived=False,status__in=('sent','partial'),total_amount__gt=F('paid_amount')),user)
    bills=scope_supplier_bills_for_user(SupplierBill.objects.filter(approval_status='APPROVED',remaining_amount__gt=0),user)
    expressions={str(n):Sum(F('total_amount')-F('paid_amount'),filter=Q(due_date__lte=today+timedelta(days=n))) for n in (30,60,90)}
    incoming={(r['invoice_region'],r['currency']):r for r in receipts.values('invoice_region','currency').annotate(**expressions)}
    outgoing={(r['side'],r['currency']):r for r in bills.values('side','currency').annotate(**{str(n):Sum('remaining_amount',filter=Q(due_date__lte=today+timedelta(days=n))) for n in (30,60,90)})}
    factory=FactoryRunningCostDefault.objects.filter(side='BD',is_active=True,effective_from__lte=today).filter(Q(effective_to__isnull=True)|Q(effective_to__gte=today)).order_by('-effective_from','-pk').first()
    config.setdefault('collection_percent','100')
    config.setdefault('factory_daily',str(factory.daily_amount if factory and factory.currency=='BDT' else '10000'))
    collection=Decimal(str(config['collection_percent']))/100
    rows=[];scenarios=[]
    pairs=[('CA','CAD'),('CA','USD'),('BD','BDT')]
    pairs += sorted((set(incoming)|set(outgoing))-set(pairs))
    for side,currency in dict.fromkeys(pairs):
        if side not in sides or currency not in ('CAD','USD','BDT'):continue
        assumptions=config.get('forecast',{}).get(side+'_'+currency,{})
        def amount(key):
            value=assumptions.get(key)
            return Decimal(str(value)) if value not in (None,'') else None
        scenarios.append({'key':side+'_'+currency,'label':{'CA':'Canada','BD':'Bangladesh'}[side]+' · '+currency,'values':assumptions})
        cash=amount('cash');monthly_payroll=amount('additional_payroll');fixed=amount('fixed_cost');margin=amount('contribution_margin')
        for n in (30,60,90):
            received=(incoming.get((side,currency),{}).get(str(n)) or Decimal('0'))*collection
            payable=outgoing.get((side,currency),{}).get(str(n)) or Decimal('0')
            daily=Decimal(str(config.get('factory_daily',factory.daily_amount if factory and factory.currency==currency else '10000'))) if side=='BD' and currency=='BDT' else Decimal('0')
            operating=daily*n
            payroll=monthly_payroll*Decimal(n)/30 if monthly_payroll is not None else None
            closing=cash+received-payable-operating-payroll if cash is not None and payroll is not None and config.get('forecast_nonoverlap') else None
            rows.append(dict(side=side,currency=currency,days=n,receipts=received,payables=payable,factory=operating,payroll=payroll,closing=closing,funding=max(Decimal('0'),-closing) if closing is not None and side=='BD' else None,
                runway=(cash/(daily+monthly_payroll/30)).quantize(Decimal('.1')) if cash is not None and monthly_payroll is not None and config.get('forecast_nonoverlap') and daily+monthly_payroll/30>0 else None,
                breakeven=(fixed/(margin/100)).quantize(Decimal('.01')) if fixed is not None and margin and margin>0 else None))
    return {'title':'Financial forecast · planning only','forecast_rows':rows,'forecast_scenarios':scenarios,'config':config,'can_configure':manager(user),
        'explanation':'Cumulative 30/60/90-day scenarios include overdue recorded obligations. Undated invoices are excluded from timing; unassigned country records need verification before they enter a country forecast. Expected receipts = recorded outstanding due × collection assumption. Payroll means additional payroll not already included in factory daily cost; avoid overlapping assumptions. BDT 10,000/day is the fallback planning reference only. No journal entries are created. Missing cash or payroll assumptions prevent a closing-cash/runway claim.'}

def trend_context(user,params):
    if not finance_allowed(user):raise PermissionDenied
    from django.db.models.functions import TruncMonth
    from crm.services.financial_reporting import bangladesh_center_lines,ReportFilters,BD_EXPENSE_TYPES
    from crm.models import FinancialAccount
    start,end=reporting_period(params)
    lines=bangladesh_center_lines(ReportFilters(start_date=start,end_date=end)).filter(journal__side__in=accessible_financial_sides(user))
    months=list(lines.annotate(month=TruncMonth('journal__journal_date')).values('journal__side','journal__currency','month').annotate(
        revenue=Sum(F('native_credit')-F('native_debit'),filter=Q(account__account_type=FinancialAccount.TYPE_REVENUE)),
        expense=Sum(F('native_debit')-F('native_credit'),filter=Q(account__account_type__in=BD_EXPENSE_TYPES))).order_by('-month','journal__side','journal__currency')[:120])
    distribution=list(lines.filter(account__account_type__in=BD_EXPENSE_TYPES).values('journal__side','journal__currency','account__name').annotate(amount=Sum(F('native_debit')-F('native_credit'))).order_by('journal__side','journal__currency','-amount')[:100])
    for row in months:
        row['result']=(row['revenue'] or Decimal('0'))-(row['expense'] or Decimal('0'))
    return {'title':'Monthly comparisons & expense distribution','explanation':'Posted native-currency journal activity, with funding principal excluded. Maximum 120 month/currency rows and 100 account rows; the full ledger remains available.', 'months':months,'distribution':distribution,'start':start,'end':end}

def alerts_context(user,params):
    if not finance_allowed(user):raise PermissionDenied
    from crm.models import FinanceOperation
    from crm.services.financial_permissions import scope_finance_operations_for_user
    today=timezone.localdate();config=settings_value();days=int(config.get('alert_days',7))
    invoices=scope_invoices_for_user(Invoice.objects.filter(is_archived=False,status__in=('sent','partial'),total_amount__gt=F('paid_amount'),due_date__lt=today),user).select_related('customer').order_by('due_date','pk')[:15]
    bills=scope_supplier_bills_for_user(SupplierBill.objects.filter(approval_status='APPROVED',remaining_amount__gt=0,due_date__lte=today+timedelta(days=days)),user).select_related('supplier').order_by('due_date','pk')[:15]
    attention=Q(state__in=(FinanceOperation.STATE_PENDING,FinanceOperation.STATE_EVIDENCE_REQUIRED,FinanceOperation.STATE_APPROVED))
    thresholds=config.get('unusual_expense',{})
    unusual=Q(pk__in=[])
    for currency,amount in thresholds.items():
        if amount is not None:unusual|=Q(currency=currency,total_amount__gte=Decimal(str(amount)))
    attention|=unusual & Q(operation_type__in=(FinanceOperation.TYPE_COMPANY_EXPENSE,FinanceOperation.TYPE_PRODUCTION_COST,FinanceOperation.TYPE_UTILITY_BILL),state=FinanceOperation.STATE_POSTED)
    ops=scope_finance_operations_for_user(FinanceOperation.objects.filter(attention).select_related('customer','supplier').order_by('transaction_date','pk'),user)[:15]
    return {'title':'Financial alerts & priorities','explanation':'Computed from current authorized records when opened; no notification is sent or duplicated. Low-cash alerts are unavailable until bank balances are verified. Payroll/factory requirements remain planning inputs.',
        'alert_invoices':list(invoices),'alert_bills':list(bills),'alert_ops':list(ops),'alert_days':days,'config':config,'can_configure':manager(user)}


def my_customers_context(user):
    from crm.models import Customer,Lead,Opportunity
    from crm.services.operations_permissions import can_access_operations_module,scope_sales_leads,scope_sales_opportunities
    if not can_access_operations_module(user,'customers'):raise PermissionDenied
    leads=scope_sales_leads(Lead.objects.filter(assigned_to=user,is_archived=False),user)
    opportunities=scope_sales_opportunities(Opportunity.objects.filter(assigned_to=user,is_archived=False),user)
    customers=Customer.objects.filter(Q(pk__in=leads.values('customer_id'))|Q(pk__in=opportunities.values('customer_id'))).only('pk','account_brand','contact_name','country').order_by('account_brand')[:20]
    today=timezone.localdate()
    followups=leads.filter(Q(next_followup__lte=today+timedelta(days=14))|Q(next_follow_up_date__lte=today+timedelta(days=14))).only('pk','account_brand','next_followup','next_follow_up_date').order_by('next_follow_up_date','pk')[:20]
    return {'title':'My Customers, documents & follow ups','explanation':'Customers linked to your assigned leads or opportunities. Open a customer for the shared document library and journey; no duplicate uploads.',
        'my_customers':list(customers),'my_followups':list(followups),'today':today}

def transactions_context(user,params):
    """A bounded presentation of the existing operations register, not a ledger."""
    if not finance_allowed(user):raise PermissionDenied
    from crm.models import FinanceOperation
    from crm.services.financial_permissions import scope_finance_operations_for_user
    start,end=reporting_period(params)
    qs=scope_finance_operations_for_user(FinanceOperation.objects.all(),user).filter(transaction_date__range=(start,end))
    for key in ('side','currency','operation_type','state'):
        if params.get(key):qs=qs.filter(**{key:params[key][:40]})
    for key,fields in (('customer',('customer__account_brand','customer__contact_name')),('supplier',('supplier__name','party_name')),('account',('from_account__name','to_account__name')),('q',('operation_number','reference','notes'))):
        value=params.get(key,'').strip()[:100]
        if value:
            match=Q()
            for field in fields:match|=Q(**{field+'__icontains':value})
            qs=qs.filter(match)
    if params.get('posted')=='yes':qs=qs.filter(state=FinanceOperation.STATE_POSTED)
    elif params.get('posted')=='no':qs=qs.exclude(state=FinanceOperation.STATE_POSTED)
    page=max(1,min(10000,int(params.get('page','1'))))
    rows=list(qs.select_related('customer','supplier','from_account','to_account').order_by('-transaction_date','-pk')[(page-1)*30:page*30+1])
    query=params.copy();query['page']=page+1
    return {'title':'Transaction history','explanation':'The existing Financial Operations register. Draft, approval and posting states remain distinct. Open an operation to review its source documents and audit history.',
        'transactions':rows[:30],'next_query':query.urlencode() if len(rows)>30 and hasattr(query,'urlencode') else '',
        'start':start,'end':end,'filters':params,'operation_types':FinanceOperation.TYPE_CHOICES,'states':FinanceOperation.STATE_CHOICES,'sides':sorted(accessible_financial_sides(user))}

def customer_contribution_context(user,params):
    if not finance_allowed(user):raise PermissionDenied
    from crm.services.financial_reporting import bangladesh_center_lines,ReportFilters,BD_EXPENSE_TYPES
    start,end=reporting_period(params)
    lines=bangladesh_center_lines(ReportFilters(start_date=start,end_date=end)).filter(journal__side__in=accessible_financial_sides(user))
    if params.get('customer'):lines=lines.filter(customer__account_brand__icontains=params['customer'][:100])
    rows=list(lines.values('customer_id','customer__account_brand','journal__side','journal__currency').annotate(
        revenue=Sum(F('native_credit')-F('native_debit'),filter=Q(account__account_type='REVENUE')),
        expense=Sum(F('native_debit')-F('native_credit'),filter=Q(account__account_type__in=BD_EXPENSE_TYPES)))
        .filter(Q(revenue__isnull=False)|Q(expense__isnull=False)).order_by('journal__side','journal__currency','customer__account_brand')[:50])
    for row in rows:row['contribution']=row['revenue']-row['expense'] if row['revenue'] is not None and row['expense'] is not None else None
    return {'title':'Recorded customer contribution','explanation':'Native-currency journal lines linked to a customer. Missing customer attribution stays unallocated. Contribution is withheld when recorded revenue or cost is missing. No overhead allocation, estimated profit or final customer profitability is invented.',
        'contribution_rows':rows,'start':start,'end':end,'filters':params}
