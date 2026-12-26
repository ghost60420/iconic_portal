from datetime import timedelta

from django.db.models import Count, F, Q, Window
from django.urls import reverse
from django.utils import timezone

from crm.models import CRMAuditLog, CostingHeader, Invoice, Lead, ProductionOrder, Shipment
from crm.services.operations_formatting import activity_time_label, initials_for_name
from crm.services.employee_profiles import employee_display_name
from crm.services.operations_notifications import visible_notifications
from crm.services.operations_permissions import (
    ROLE_CEO,
    can_access_operations_module,
    has_operations_role,
    scope_sales_leads,
)


def operations_dashboard_context(user, *, today=None):
    today = today or timezone.localdate()
    allowed_modules = [
        module
        for module in ("leads", "opportunities", "quotations", "production", "invoices", "payments", "finance", "quick_costing")
        if can_access_operations_module(user, "invoices" if module == "payments" else module)
    ]
    activity_rows = list(
        CRMAuditLog.objects.filter(module__in=allowed_modules)
        .select_related("actor", "actor__employee_profile")
        .order_by("-created_at", "-id")[:25]
    )
    module_labels = {
        "leads": "Lead",
        "opportunities": "Opportunity",
        "quotations": "Quotation",
        "production": "Production Order",
        "invoices": "Invoice",
        "payments": "Payment",
        "finance": "Finance Entry",
        "quick_costing": "Quick Costing",
    }
    recent_activity = []
    for row in activity_rows:
        actor_name = employee_display_name(row.actor)
        record_label = row.record_label or row.record_id
        action_label = row.get_action_type_display().lower()
        recent_activity.append(
            {
                "actor_name": actor_name,
                "actor_initials": initials_for_name(actor_name),
                "sentence": f"{actor_name} {action_label} {module_labels.get(row.module, row.module.title())} {record_label}",
                "module": module_labels.get(row.module, row.module.title()),
                "target_url": row.target_url,
                "time_label": activity_time_label(row.created_at),
            }
        )

    today_tasks = []
    upcoming_deliveries = []
    pending_approvals = []
    metric_cards = []

    if can_access_operations_module(user, "leads"):
        followups = scope_sales_leads(
            Lead.objects.filter(is_archived=False).filter(
                Q(next_followup=today) | Q(next_follow_up_date=today)
            ),
            user,
        ).only("id", "lead_id", "account_brand", "contact_name")[:8]
        for lead in followups:
            today_tasks.append(
                {
                    "type": "Follow up",
                    "title": lead.account_brand or lead.contact_name or lead.lead_id,
                    "detail": lead.lead_id,
                    "url": reverse("lead_detail", args=[lead.pk]),
                    "tone": "normal",
                }
            )

    if can_access_operations_module(user, "quotations"):
        quotations = CostingHeader.objects.select_related("customer", "opportunity", "quoted_by").filter(
            quotation_status=CostingHeader.QUOTATION_STATUS_DRAFT,
        ).exclude(quotation_number="")
        if has_operations_role(user, "Sales") and not has_operations_role(user, ROLE_CEO):
            quotations = quotations.filter(quoted_by=user)
        quotation_rows = list(
            quotations.annotate(operations_total=Window(expression=Count("id")))
            .order_by("quoted_at", "id")[:8]
        )
        pending_quote_count = quotation_rows[0].operations_total if quotation_rows else 0
        for quote in quotation_rows:
            row = {
                "type": "CEO approval",
                "title": quote.quotation_number,
                "detail": (quote.customer.account_brand if quote.customer else "") or quote.style_name,
                "url": reverse("cost_sheet_client_quotation", args=[quote.pk]),
                "tone": "high",
            }
            pending_approvals.append(row)
            today_tasks.append(row)
        metric_cards.append(
            {
                "label": "Pending CEO Approvals",
                "count": pending_quote_count,
                "url": reverse("operations_queue", args=["pending-ceo-approvals"]),
                "tone": "gold",
            }
        )

    if can_access_operations_module(user, "production"):
        unfinished = ~Q(operational_status__in=["shipped", "cancelled"])
        production_counts = ProductionOrder.objects.filter(is_archived=False).aggregate(
            due_today=Count("id", filter=Q(bulk_deadline=today) & unfinished),
            late=Count("id", filter=Q(bulk_deadline__lt=today) & unfinished),
            ready=Count("id", filter=Q(operational_status="ready_to_ship")),
        )
        metric_cards.extend(
            [
                {
                    "label": "Production Due Today",
                    "count": production_counts["due_today"],
                    "url": reverse("operations_queue", args=["production-due-today"]),
                    "tone": "blue",
                },
                {
                    "label": "Late Production Orders",
                    "count": production_counts["late"],
                    "url": reverse("operations_queue", args=["late-production"]),
                    "tone": "red",
                },
                {
                    "label": "Ready to Ship",
                    "count": production_counts["ready"],
                    "url": f'{reverse("production_list")}?status=ready_to_ship',
                    "tone": "green",
                },
            ]
        )
        orders = list(
            ProductionOrder.objects.select_related("customer", "assigned_production_manager")
            .filter(is_archived=False, bulk_deadline__range=(today, today + timedelta(days=14)))
            .exclude(operational_status__in=["shipped", "cancelled"])
            .order_by("bulk_deadline", "id")[:12]
        )
        for order in orders:
            row = {
                "type": "Delivery",
                "title": order.purchase_order_number or order.title,
                "detail": f"Due {order.bulk_deadline:%b %d, %Y} | {order.get_operational_status_display()}",
                "url": reverse("production_detail", args=[order.pk]),
                "tone": "high" if order.bulk_deadline <= today + timedelta(days=3) else "normal",
            }
            upcoming_deliveries.append(row)
            if order.bulk_deadline <= today + timedelta(days=3):
                today_tasks.append(row)

        ready_orders = ProductionOrder.objects.filter(
            is_archived=False,
            operational_status="ready_to_ship",
        ).only("id", "order_code", "title")[:6]
        for order in ready_orders:
            today_tasks.append(
                {
                    "type": "Shipment",
                    "title": order.purchase_order_number or order.title,
                    "detail": "Ready to ship",
                    "url": reverse("production_detail", args=[order.pk]),
                    "tone": "high",
                }
            )

        shipments = (
            Shipment.objects.select_related("order")
            .filter(ship_date__range=(today, today + timedelta(days=3)))
            .exclude(status__in=["shipped", "out_for_delivery", "delivered", "cancelled"])
            .order_by("ship_date", "id")[:6]
        )
        for shipment in shipments:
            today_tasks.append(
                {
                    "type": "Shipment",
                    "title": shipment.order.purchase_order_number if shipment.order else f"Shipment {shipment.pk}",
                    "detail": f"Ships {shipment.ship_date:%b %d, %Y}",
                    "url": reverse("shipment_detail", args=[shipment.pk]),
                    "tone": "high",
                }
            )

    if can_access_operations_module(user, "invoices"):
        overdue_queryset = (
            Invoice.objects.select_related("customer").filter(is_archived=False)
            .exclude(status__in=["paid", "cancelled"])
            .filter(due_date__lt=today, total_amount__gt=F("paid_amount"))
        )
        overdue_count = overdue_queryset.count()
        for invoice in overdue_queryset.order_by("due_date", "id")[:8]:
            today_tasks.append(
                {
                    "type": "Overdue invoice",
                    "title": invoice.invoice_number,
                    "detail": f"Due {invoice.due_date:%b %d, %Y}",
                    "url": reverse("invoice_view", args=[invoice.pk]),
                    "tone": "urgent",
                }
            )
        metric_cards.append(
            {
                "label": "Invoices Overdue",
                "count": overdue_count,
                "url": reverse("operations_queue", args=["invoices-overdue"]),
                "tone": "red",
            }
        )

        drafts = Invoice.objects.filter(is_archived=False, invoice_status="DRAFT").only("id", "invoice_number", "issue_date")[:8]
        for invoice in drafts:
            pending_approvals.append(
                {
                    "type": "Invoice approval",
                    "title": invoice.invoice_number,
                    "detail": f"Created {invoice.issue_date:%b %d, %Y}",
                    "url": reverse("invoice_view", args=[invoice.pk]),
                    "tone": "normal",
                }
            )

    unread_count = visible_notifications(user).filter(is_read=False).count()
    metric_cards.append(
        {
            "label": "Unread Notifications",
            "count": unread_count,
            "url": f'{reverse("notification_list")}?status=unread',
            "tone": "gold",
        }
    )

    tone_rank = {"urgent": 0, "high": 1, "normal": 2}
    today_tasks.sort(key=lambda row: tone_rank.get(row["tone"], 3))
    return {
        "operations_recent_activity": recent_activity,
        "operations_today_tasks": today_tasks[:20],
        "operations_upcoming_deliveries": upcoming_deliveries[:12],
        "operations_pending_approvals": pending_approvals[:12],
        "operations_metric_cards": metric_cards,
    }


def dashboard_view_state(request):
    """Session preference, like notification filters; never an access grant."""
    from crm.templatetags.crm_groups import can_access
    from crm.services.restricted_production import is_restricted_production_user

    user = request.user
    if not user.is_authenticated or is_restricted_production_user(user):
        return {"crm_views": [], "crm_selected_view": "classic"}
    views = []
    if can_access(user, "can_view_ceo_tools"):
        views.append({"key": "ceo", "label": "CEO View"})
    views.extend([{"key": "daily", "label": "Daily Operations View"},
                  {"key": "classic", "label": "Classic View"}])
    selected = request.session.get("crm_selected_view", "classic")
    if selected not in {item["key"] for item in views}:
        selected = "classic"
    return {"crm_views": views, "crm_selected_view": selected}


def daily_action_cards(user):
    """The same flag, approval and finance rules as the linked existing views."""
    from crm.templatetags.crm_groups import can_access
    from crm.services.financial_permissions import can_submit_finance_operation
    from crm.services.invoice_state import can_manage_invoices
    from crm.services.operations_permissions import can_release_production, operations_group_names

    write = user.is_superuser or "read only" not in operations_group_names(user)
    costing = can_access(user, "can_costing") and can_access(user, "can_view_internal_costing")
    lead = can_access(user, "can_leads")
    opportunities = can_access(user, "can_opportunities")
    cards = [
        ("lead", "New Lead", "Capture a new customer enquiry.", "lead_add", (), lead and write),
        ("customers", "Customers", "Open customer records and conversations.", "customers_list", (), can_access(user, "can_customers")),
        ("opportunities", "Opportunities", "Work your active sales pipeline.", "opportunities_list", (), opportunities),
        ("quotation", "Create Quotation", "Prepare pricing in the existing costing workflow.", "cost_sheet_create", (), costing and write),
        ("invoice", "Create Invoice", "Use an approved quotation or create an invoice.", "invoice_add" if can_manage_invoices(user) else "cost_sheet_list", (), write and (can_manage_invoices(user) or (costing and has_operations_role(user, "Sales", "Sales Manager")))),
        ("payment", "Customer Payment", "Choose an invoice to record a partial or full payment.", "finance_operation_create", ("customer-payment",), write and can_submit_finance_operation(user, "CUSTOMER_PAYMENT")),
        ("release", "Move to Production", "Open an opportunity and check its production readiness.", "opportunities_list", (), opportunities and write and can_release_production(user)),
        ("production", "Production Updates", "Review and update your permitted orders.", "production_list", (), can_access(user, "can_production")),
        ("shipping", "Shipping", "Review shipments and delivery updates.", "shipment_list", (), can_access(user, "can_shipping")),
        ("tasks", "My Tasks", "Review open work on your assigned records.", "", (), lead or opportunities),
        ("followups", "Pending Follow-ups", "Contact leads that need your attention.", "", (), lead),
    ]
    return [{"key": key, "title": title, "description": description,
             "url": reverse(route, args=args) if route else "#step4-" + key}
            for key, title, description, route, args, allowed in cards if allowed]


def _daily_work(user, today):
    from crm.models import LeadTask, Opportunity, OpportunityTask
    from crm.services.employee_identity import employee_lead_ownership_q, employee_owner_values
    from crm.services.operations_permissions import scope_sales_opportunities, scope_production_orders
    from crm.templatetags.crm_groups import can_access

    result = {"followups": [], "tasks": [], "assigned_orders": []}
    task_owner = Q()
    for value in employee_owner_values(user):
        task_owner |= Q(assigned_to__iexact=value)
    # Empty identity must never turn into an unrestricted task query.
    task_owner = task_owner if task_owner else Q(pk__in=[])
    if can_access(user, "can_leads"):
        leads = scope_sales_leads(Lead.objects.filter(is_archived=False), user)
        personal = leads.filter(employee_lead_ownership_q(user))
        result["followups"] = list(personal.filter(
            Q(next_followup__lte=today) | Q(next_follow_up_date__lte=today)
        ).exclude(lead_status__in=("Lost", "Unqualified", "Converted"))
            .only("id", "lead_id", "account_brand", "next_followup", "next_follow_up_date")
            .order_by("next_followup", "id")[:8])
        result["tasks"].extend({"title": task.title, "date": task.due_date,
            "url": reverse("lead_detail", args=[task.lead_id])}
            for task in LeadTask.objects.filter(task_owner, lead__in=leads)
            .exclude(status="Done").only("title", "due_date", "lead_id").order_by("due_date", "id")[:8])
    if can_access(user, "can_opportunities"):
        opportunities = scope_sales_opportunities(Opportunity.objects.filter(is_archived=False), user)
        result["tasks"].extend({"title": task.title, "date": task.due_date,
            "url": reverse("opportunity_detail", args=[task.opportunity_id])}
            for task in OpportunityTask.objects.filter(task_owner, opportunity__in=opportunities)
            .exclude(status="Done").only("title", "due_date", "opportunity_id").order_by("due_date", "id")[:8])
    if can_access(user, "can_production"):
        result["assigned_orders"] = list(scope_production_orders(
            ProductionOrder.objects.filter(is_archived=False, assigned_production_manager=user), user)
            .exclude(operational_status__in=("shipped", "cancelled"))
            .only("id", "order_code", "title", "bulk_deadline", "operational_status")
            .order_by("bulk_deadline", "id")[:8])
    result["tasks"].sort(key=lambda item: (item["date"] is None, item["date"] or today, item["title"]))
    result["tasks"] = result["tasks"][:12]
    return result


def _approval_summary(user):
    from crm.models import FinanceOperation
    from crm.services.ceo_approval_queue import count_ceo_approval_queue_items
    from crm.services.financial_permissions import can_view_finance_approval_center, scope_finance_operations_for_approval
    from crm.templatetags.crm_groups import can_access

    rows = []
    if can_access(user, "can_view_ceo_tools"):
        rows.append({"title": "Quotation approvals", "count": count_ceo_approval_queue_items(),
                     "url": reverse("ceo_quotation_approval_queue")})
    if can_view_finance_approval_center(user):
        count = scope_finance_operations_for_approval(FinanceOperation.objects.all(), user).filter(
            state__in=(FinanceOperation.STATE_PENDING, FinanceOperation.STATE_EVIDENCE_REQUIRED)).count()
        rows.append({"title": "Finance review", "count": count, "url": reverse("finance_approval_center")})
    return rows


def permitted_dashboard_widgets(user):
    from crm.templatetags.crm_groups import can_access
    from crm.services.financial_permissions import can_view_financial_core

    widgets = [
        ("sales", "Sales overview", "Lead, opportunity and follow-up details", can_access(user, "can_leads") or can_access(user, "can_opportunities")),
        ("production", "Production & shipping", "Progress, deadlines and shipment status", can_access(user, "can_production") or can_access(user, "can_shipping")),
        ("finance", "Financial overview", "Separate country and currency figures", can_view_financial_core(user)),
        ("team", "Sales team KPI", "Assigned leads and conversions this month", can_access(user, "can_view_ceo_tools")),
        ("personal", "Favorites & recent work", "Your existing saved records and filters", True),
    ]
    return [{"key": key, "title": title, "description": description} for key, title, description, allowed in widgets if allowed]


def modern_dashboard_context(user, view, *, request=None):
    from crm.services.ceo_executive import build_modern_ceo_context

    today = timezone.localdate()
    context = {"today": today, "view": view, "actions": daily_action_cards(user)}
    if view != "daily":
        for action in context["actions"]:
            if action["url"].startswith("#"):
                action["url"] = reverse("main_dashboard") + "?view=daily"
    if view == "ceo":
        context.update(build_modern_ceo_context(user, today=today))
    elif view == "daily":
        context.update(_daily_work(user, today))
        # Approval details remain one click away; Classic keeps live counts visible.
    else:
        context["approvals"] = _approval_summary(user)
        context["widgets"] = permitted_dashboard_widgets(user)
        from crm.models import UserDashboardPreference
        from crm.services.operations_permissions import ROLE_CEO
        fixed = user.is_superuser or has_operations_role(user, ROLE_CEO, "Read Only")
        preference = None if fixed else UserDashboardPreference.objects.filter(user=user).first()
        hidden = preference.hidden_widgets if preference else []
        order = preference.widget_order if preference else []
        context.update(dashboard_layout_fixed=fixed, dashboard_hidden_widgets=hidden,
                       dashboard_widget_order=order)
        context["widgets"].sort(key=lambda row: order.index(row["key"]) if row["key"] in order else len(order))
        if request is not None:
            from crm.views import _dashboard_period_from_request
            from urllib.parse import urlencode
            days, start, end, _, _, label, filters = _dashboard_period_from_request(request, today)
            context.update(period_days=days, period_label=label, filter_values=filters,
                widget_range_query=urlencode({"date_from": start.isoformat(), "date_to": end.isoformat()}))
    return context


def classic_widget_context(user, widget, params):
    """Server-side allowlist for lazy widgets on the existing dashboard route."""
    from django.core.exceptions import PermissionDenied
    from crm.models import Opportunity, SavedFilter
    from crm.services.ceo_executive import modern_financial_summary, modern_production_summary, modern_team_summary
    from crm.services.operations_permissions import scope_sales_opportunities, scope_production_orders
    from crm.templatetags.crm_groups import can_access

    if widget not in {row["key"] for row in permitted_dashboard_widgets(user)}:
        raise PermissionDenied("This dashboard widget is not available to your account.")
    today = timezone.localdate()
    context = {"widget": widget, "today": today}
    if widget == "finance":
        from types import SimpleNamespace
        from crm.views import _dashboard_period_from_request
        _, start, end, _, _, label, _ = _dashboard_period_from_request(SimpleNamespace(GET=params), today)
        if params.get('details') == 'setup':
            from crm.services.ceo_executive import financial_setup_summary
            context.update(financial_setup_summary(user, start=start, end=end))
            context['setup_only'] = True
        else:
            context.update(modern_financial_summary(user, today=today, start_date=start, end_date=end))
        context["period_label"] = label
    elif widget == "team":
        context["team_rows"] = modern_team_summary(today)
    elif widget == "production":
        if can_access(user, "can_production"):
            context.update(modern_production_summary(scope_production_orders(ProductionOrder.objects.all(), user), today))
        if can_access(user, "can_shipping"):
            context["shipment_rows"] = list(Shipment.objects.values("status").annotate(count=Count("id")).order_by("status"))
    elif widget == "sales":
        if can_access(user, "can_leads"):
            context["lead_rows"] = list(scope_sales_leads(Lead.objects.filter(is_archived=False), user)
                .values("lead_status").annotate(count=Count("id")).order_by("lead_status"))
        if can_access(user, "can_opportunities"):
            context["opportunity_rows"] = list(scope_sales_opportunities(Opportunity.objects.filter(is_archived=False), user)
                .values("stage").annotate(count=Count("id")).order_by("stage"))
    else:
        # Existing tools resolve each record's permission before returning a link.
        from crm.models import FavoriteRecord, RecentlyViewedRecord
        from crm.services.platform_tools import visible_personal_records
        section = params.get("records", "filters")
        if section not in {"favorites", "recent", "filters"}:
            raise PermissionDenied("Unknown personal widget.")
        context["personal_section"] = section
        if section == "filters":
            context["saved_filters"] = list(SavedFilter.objects.filter(user=user)[:10])
        else:
            model = FavoriteRecord if section == "favorites" else RecentlyViewedRecord
            context["personal_records"] = visible_personal_records(user, model.objects.filter(user=user), limit=10, batch=True)
    return context


def workspace_task_rows(user, *, completed=False):
    """One bounded UNION over existing task tables; ownership rules are shared."""
    from crm.models import LeadTask,OpportunityTask,Opportunity
    from crm.services.employee_identity import employee_owner_values
    from crm.services.operations_permissions import scope_sales_opportunities
    from crm.templatetags.crm_groups import can_access
    from django.db.models import F,Value,CharField
    owner=Q(pk__in=[])
    for value in employee_owner_values(user):owner|=Q(assigned_to__iexact=value)
    queries=[]
    for model,module,field,scope in ((LeadTask,'can_leads','lead',scope_sales_leads(Lead.objects.all(),user)),
                                    (OpportunityTask,'can_opportunities','opportunity',scope_sales_opportunities(Opportunity.objects.all(),user))):
        if not can_access(user,module):continue
        qs=model.objects.filter(owner,**{field+'__in':scope})
        qs=qs.filter(status='Done') if completed else qs.exclude(status='Done')
        queries.append(qs.order_by().annotate(task_title=F('title'),task_date=F('due_date'),record_id=F(field+'_id'),record_kind=Value(field,output_field=CharField())).values('pk','task_title','task_date','record_id','record_kind'))
    if not queries:return []
    query=queries[0] if len(queries)==1 else queries[0].union(*queries[1:])
    return [dict(title=row['task_title'],date=row['task_date'],url=reverse(row['record_kind']+'_detail',args=[row['record_id']])) for row in query.order_by('task_date','pk')[:20]]
