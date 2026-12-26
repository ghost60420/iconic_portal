"""Fragments within existing dashboards/Financial Center, never another platform."""
import json
from datetime import timedelta
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from crm.services import management_workspace as service
from crm.services.restricted_production import is_restricted_production_user

@login_required
@require_http_methods(['GET','POST'])
def management_panel(request):
    if is_restricted_production_user(request.user):raise PermissionDenied
    panel=request.GET.get('modern_panel','')
    try:
        if request.method=='POST':
            return _update(request,panel)
        if panel=='health':context=service.health_context(request.user)
        elif panel=='analysis':context=service.analysis_context(request.user,request.GET)
        elif panel=='forecast':context=service.forecast_context(request.user,request.GET)
        elif panel=='trends':context=service.trend_context(request.user,request.GET)
        elif panel=='alerts':context=service.alerts_context(request.user,request.GET)
        elif panel=='transactions':context=service.transactions_context(request.user,request.GET)
        elif panel=='customer_contribution':context=service.customer_contribution_context(request.user,request.GET)
        elif panel=='work':context=_work(request)
        elif panel=='my_customers':context=service.my_customers_context(request.user)
        elif panel=='briefing':context=_briefing(request)
        elif panel=='checklist':context=_checklist(request)
        else:return HttpResponseBadRequest('Unknown section')
    except (ValueError, TypeError):return HttpResponseBadRequest("Enter a valid numeric value.")
    except ValidationError as exc:return HttpResponseBadRequest('; '.join(exc.messages))
    return render(request,'crm/modernization/_panel.html',dict(context,panel=panel))

def _work(request):
    from crm.services.operations_dashboard import workspace_task_rows
    return {'title':'My Work','today':timezone.localdate(),'explanation':'Up to 20 open and 20 completed tasks across your permitted lead and opportunity records.',
            'tasks':workspace_task_rows(request.user),'completed':workspace_task_rows(request.user,completed=True)}


def _briefing(request):
    if not service.manager(request.user):raise PermissionDenied
    from crm.models import Opportunity,ProductionOrder,AutomationNotification,Invoice
    from crm.services.operations_permissions import scope_sales_opportunities,scope_production_orders
    from crm.services.operations_notifications import visible_notifications
    from django.db.models import Q
    today=timezone.localdate()
    return {'title':'Daily CEO briefing','explanation':'Priorities are ordered from existing deadlines and notifications. This is a rules-based briefing, not invented AI advice.',
        'brief_opportunities':list(scope_sales_opportunities(Opportunity.objects.filter(is_archived=False),request.user).exclude(stage__in=('Closed Won','Closed Lost')).select_related('customer','lead').order_by('-updated_at')[:8]),
        'brief_orders':list(scope_production_orders(ProductionOrder.objects.filter(is_archived=False,bulk_deadline__lte=today+timedelta(days=14)),request.user).exclude(status__in=('done','closed_won','closed_lost','cancelled')).only('pk','title','bulk_deadline','order_code').order_by('bulk_deadline')[:8]),
        'brief_payments':list(service.scope_invoices_for_user(Invoice.objects.filter(is_archived=False,status__in=('sent','partial'),due_date__lte=today+timedelta(days=14)),request.user).order_by('due_date').only('pk','invoice_number','due_date','currency','total_amount','paid_amount')[:8]),
        'brief_alerts':list(visible_notifications(request.user).filter(is_read=False).only('pk','title','message','priority').order_by('-created_at')[:8]),'today':today}

def _checklist(request):
    if not service.finance_allowed(request.user):raise PermissionDenied
    from crm.models import UserDashboardPreference
    row=UserDashboardPreference.objects.filter(user=request.user).first()
    state=(row.workspace_state if row else {}).get('finance_checklist',{})
    today=timezone.localdate().isoformat();done=state.get(today,[])
    return {'title':'Daily financial checklist','explanation':'Personal review log only; checking an item never approves or posts a transaction.',
        'checklist':[(str(i),title,str(i) in done) for i,title in enumerate(service.CHECKLIST)],'today':today,'checklist_history':[(day,len(items)) for day,items in sorted(state.items(),reverse=True)[:30]]}

def _update(request,panel):
    from crm.models import CRMSetting,UserDashboardPreference,SystemActivityLog
    from decimal import Decimal,InvalidOperation
    if panel not in ('health','forecast','checklist','alerts'):raise PermissionDenied
    if panel=='checklist':
        if not service.finance_allowed(request.user):raise PermissionDenied
        selected=request.POST.getlist('completed')
        if not set(selected)<=set(map(str,range(len(service.CHECKLIST)))):raise ValidationError('Invalid checklist item')
        with transaction.atomic():
            row,_=UserDashboardPreference.objects.get_or_create(user=request.user)
            row=UserDashboardPreference.objects.select_for_update().get(pk=row.pk)
            state=row.workspace_state.copy();history=state.get('finance_checklist',{})
            history[timezone.localdate().isoformat()]=selected;state['finance_checklist']=dict(sorted(history.items())[-90:]);row.workspace_state=state;row.save(update_fields=['workspace_state','updated_at'])
            SystemActivityLog.objects.create(actor=request.user,area='finance_review',action='checklist',message='Daily checklist updated; no financial posting',meta_json=json.dumps({'date':timezone.localdate().isoformat(),'completed':selected}))
        context=_checklist(request)
    else:
        if not service.manager(request.user):raise PermissionDenied
        with transaction.atomic():
            row,_=CRMSetting.objects.get_or_create(category='management_planning',key='modernization',defaults={'label':'Management planning assumptions'})
            row=CRMSetting.objects.select_for_update().get(pk=row.pk);value=dict(row.value)
            if panel=='alerts':
                days=int(request.POST.get('alert_days','7'))
                if not 1<=days<=90:raise ValidationError('Choose a warning window of 1–90 days.')
                value['alert_days']=days
                thresholds={}
                for currency in ('CAD','USD','BDT'):
                    raw=request.POST.get('unusual_'+currency,'').strip()
                    try:amount=Decimal(raw) if raw else None
                    except InvalidOperation:raise ValidationError('Enter a valid expense review threshold.')
                    if amount is not None and (not amount.is_finite() or amount<0 or amount>1000000000):raise ValidationError('Invalid expense review threshold.')
                    thresholds[currency]=str(amount) if amount is not None else None
                value['unusual_expense']=thresholds
            elif panel=='health':
                weights={key:int(request.POST.get('weight_'+str(i),-1)) for i,key in enumerate(service.HEALTH_WEIGHTS)}
                if sum(weights.values())!=100 or any(v<0 or v>100 for v in weights.values()):raise ValidationError('Weights must be 0–100 and total 100.')
                value['health_weights']=weights
                threshold=int(request.POST.get('health_threshold','70'))
                if not 0<=threshold<=100:raise ValidationError('Threshold must be 0–100.')
                value['health_threshold']=threshold
            else:
                def number(key,maximum):
                    raw=request.POST.get(key,'').strip()
                    if not raw:return None
                    try:d=Decimal(raw)
                    except InvalidOperation:raise ValidationError('Enter a valid planning amount.')
                    if not d.is_finite() or not 0<=d<=maximum:raise ValidationError('Planning amount is outside the permitted range.')
                    return str(d)
                value['collection_percent']=number('collection_percent',100) or '100'
                value['factory_daily']=number('factory_daily',10000000) or '10000'
                forecast={}
                for currency in ('CA_CAD','CA_USD','CA_BDT','BD_CAD','BD_USD','BD_BDT'):
                    if any(key.startswith(currency+'_') for key in request.POST):
                        forecast[currency]={key:number(currency+'_'+key,100 if key=='contribution_margin' else 1000000000) for key in ('cash','additional_payroll','fixed_cost','contribution_margin')}
                    else:forecast[currency]=value.get('forecast',{}).get(currency,{})
                value['forecast']=forecast
                value['forecast_nonoverlap']=request.POST.get('forecast_nonoverlap')=='1'
            row.value=value;row.updated_by=request.user;row.save(update_fields=['value','updated_by','updated_at'])
            SystemActivityLog.objects.create(actor=request.user,area='planning',action='assumptions',message='Management planning assumptions updated; no accounting changes',meta_json=json.dumps({'panel':panel,'value':value}))
        context=service.health_context(request.user) if panel=='health' else service.alerts_context(request.user,request.GET) if panel=='alerts' else service.forecast_context(request.user,request.GET)
    return render(request,'crm/modernization/_panel.html',dict(context,panel=panel,saved=True))
