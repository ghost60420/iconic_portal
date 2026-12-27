"""Bounded GET hydration for the existing Customer page.

Extends the established display-row batching service. The existing view keeps
all POST handlers; this helper only prepares its current template context.
"""
from collections import defaultdict
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Count, Exists, F, Max, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Cast, Coalesce, NullIf, Trim, Upper
from django.db.models import CharField
from django.shortcuts import get_object_or_404

from crm.models import (
    AccountingEntry, CRMAuditLog, Customer, CustomerEvent, CustomerNote,
    FavoriteRecord, Invoice, InvoicePayment, Lead, Opportunity, ProductionOrder,
    ProductionStage, Shipment,
)
from crm.services.costing_currency import currency_summary_rows
from crm.services.local_sewing import local_sewing_summary_query, summarize_local_sewing_orders
from crm.services.operations_permissions import can_view_local_sewing_financials
from crm.services.platform_tools import display_rows, display_rows_subquery, display_values, remember_permitted_record
from crm.services.production_operational_status import (
    OPERATIONAL_ACTIVE_STATUSES, OPERATIONAL_FINISHED_STATUSES,
    OPERATIONAL_STATUS_LABELS, OPERATIONAL_STATUS_VALUES, get_production_operational_status,
)


PAGE_SIZE = 20


def _page(request, key):
    try:
        value = int(request.GET.get(key + "_page", "1"))
    except (TypeError, ValueError):
        raise ValidationError("Choose a valid customer history page.")
    if not 1 <= value <= 10000:
        raise ValidationError("Choose a valid customer history page.")
    return value


def _stats(queryset, **extra):
    return queryset.order_by().values(_group=Value(1)).annotate(count=Count("pk"), **extra)


def customer_detail_context(request, pk):
    # Import the existing view's rules rather than reimplementing financial or
    # opportunity eligibility calculations in a parallel service.
    from crm.views import (
        _active_opportunity_list_queryset, _can_archive_customer,
        _customer_linked_record_labels, _with_opportunity_kpi_value,
        _with_opportunity_production_flag, can_view_lifecycle_profit,
    )
    from crm.services.collaboration import initial_chatter_annotations

    internal = can_view_lifecycle_profit(request.user)
    customer_id = OuterRef("pk")
    leads = Lead.objects.filter(customer_id=customer_id).order_by("-created_date", "-id")
    opportunities = _with_opportunity_kpi_value(
        Opportunity.objects.filter(Q(customer_id=customer_id) | Q(lead__customer_id=customer_id))
        .select_related("lead", "customer", "assigned_to").order_by("-updated_at", "-id").distinct()
    )
    active_opps = _active_opportunity_list_queryset(_with_opportunity_production_flag(opportunities))
    orders = ProductionOrder.objects.filter(customer_id=customer_id).select_related("opportunity", "lead").order_by("-created_at", "-id")
    invoices = Invoice.objects.filter(Q(customer_id=customer_id) | Q(order__customer_id=customer_id)).select_related("order", "customer").order_by("-issue_date", "-created_at", "-id").distinct()
    unpaid = invoices.exclude(status__in=["paid", "cancelled"])
    shipments = Shipment.objects.filter(
        Q(customer_id=customer_id) | Q(order__customer_id=customer_id)
        | Q(opportunity__customer_id=customer_id) | Q(opportunity__lead__customer_id=customer_id)
    ).select_related("order", "opportunity").order_by("-ship_date", "-created_at", "-pk").distinct()
    payments = InvoicePayment.objects.filter(
        Q(invoice__customer_id=customer_id) | Q(invoice__order__customer_id=customer_id)
    ).select_related("invoice", "production_order").order_by("-payment_date", "-id").distinct()
    notes = CustomerNote.objects.filter(customer_id=customer_id).order_by("-created_at", "-pk")
    events = CustomerEvent.objects.filter(customer_id=customer_id).order_by("-created_at", "-pk")

    # Row-level production margins keep the same recorded actual-cost source.
    if internal:
        opportunity_costs = ProductionOrder.objects.filter(opportunity_id=OuterRef("pk")).order_by().values("opportunity_id").annotate(total=Sum("actual_total_cost_bdt"))
        opportunities = opportunities.annotate(_customer_actual_cost=Subquery(opportunity_costs.values("total")[:1]))

    # Stored valid statuses need no relationship reads. Preserve the old Python
    # fallback for legacy-invalid statuses with batched stages and shipments.
    orders = orders.annotate(
        _display_stages=display_rows_subquery(ProductionStage.objects.filter(order_id=OuterRef("pk")).order_by("pk")),
        _display_shipments=display_rows_subquery(Shipment.objects.filter(order_id=OuterRef("pk")).order_by("-ship_date", "-created_at")),
    )
    legacy_orders = orders.exclude(operational_status__in=OPERATIONAL_STATUS_VALUES)

    histories = {"leads": leads, "opportunities": opportunities, "production": orders,
                 "invoices": invoices, "shipments": shipments, "payments": payments,
                 "notes": notes, "events": events}
    pages = {key: _page(request, key) for key in histories}
    datasets = {}
    model_queries = {}
    for key, query in histories.items():
        start = (pages[key] - 1) * PAGE_SIZE
        model_queries[key] = query[start:start + PAGE_SIZE + 1]
    model_queries.update(
        active=active_opps[:PAGE_SIZE], unpaid=unpaid[:PAGE_SIZE], legacy_production=legacy_orders,
        timeline=CRMAuditLog.objects.filter(module="customers", record_id=Cast(customer_id, output_field=CharField()))
        .select_related("actor", "actor__employee_profile").order_by("-created_at", "-id")[:50],
    )

    revenue = AccountingEntry.objects.exclude(main_type="TRANSFER").exclude(status__iexact="CANCELLED").filter(
        Q(customer_id=customer_id) | Q(production_order__customer_id=customer_id),
        direction=AccountingEntry.DIR_IN, main_type="INCOME",
    ).distinct().order_by()
    # Preserve the original raw-currency grouping before its Python normalization,
    # including a confirmed zero reached by opposite mixed-case legacy groups.
    datasets["revenue"] = (revenue.values("currency").annotate(amount=Sum("amount_original"), count=Count("pk")), ("currency", "amount", "count"))
    invoice_totals = invoices.order_by().annotate(code=Trim(Upper(Coalesce(NullIf("currency", Value("")), Value("CAD"))))).values("code").annotate(
        total=Sum("total_amount"), paid=Sum("paid_amount"),
        outstanding=Sum(F("total_amount") - F("paid_amount"), filter=~Q(status__in=["paid", "cancelled"])),
    )
    datasets["invoice_totals"] = (invoice_totals, ("code", "total", "paid", "outstanding"))
    sewing = local_sewing_summary_query(ProductionOrder.objects.filter(customer_id=customer_id))
    sewing_keys = ("order_count", "in_progress_count", "completed_count", "revenue", "costed_order_count", "costed_revenue", "cost", "approved_count", "pending_approval_count", "rejected_count")
    datasets["sewing"] = (sewing, sewing_keys)
    datasets["production_status"] = (
        ProductionOrder.objects.filter(customer_id=customer_id).order_by().values("operational_status").annotate(count=Count("pk")),
        ("operational_status", "count"),
    )
    for key, query in histories.items():
        extra = {"latest": Max("updated_at")} if key in {"opportunities", "production", "invoices"} else {"latest": Max("created_at")} if key in {"notes", "events"} else {}
        datasets[key + "_stats"] = (_stats(query, **extra), ("count", *extra))
    datasets["active_stats"] = (_stats(active_opps), ("count",))
    datasets["unpaid_stats"] = (_stats(unpaid), ("count",))
    if internal:
        datasets["actual_cost"] = (_stats(ProductionOrder.objects.filter(customer_id=customer_id), total=Sum("actual_total_cost_bdt")), ("count", "total"))

    customer = get_object_or_404(Customer.objects.annotate(
        _record_content_type_id=Subquery(ContentType.objects.filter(app_label="crm", model="customer").values("pk")[:1]),
        _current_user_favorite=Exists(FavoriteRecord.objects.filter(user_id=request.user.pk,
            content_type__app_label="crm", content_type__model="customer", object_id=customer_id)),
        **{"_display_" + key: display_rows_subquery(query) for key, query in model_queries.items()},
        **{"_summary_" + key: display_rows_subquery(query.values(*names), values=names) for key, (query, names) in datasets.items()},
        **initial_chatter_annotations(request.user, "customer"),
    ), pk=pk)
    remember_permitted_record(request, "customer", customer, is_favorite=customer._current_user_favorite)

    rows = {key: display_rows(getattr(customer, "_display_" + key), query.model, annotations=query.query.annotations)
            for key, query in model_queries.items()}
    summaries = {key: display_values(getattr(customer, "_summary_" + key), query.values(*names))
                 for key, (query, names) in datasets.items()}
    counts = {key: (summaries[key + "_stats"][0]["count"] if summaries[key + "_stats"] else 0)
              for key in (*histories, "active", "unpaid")}
    history_pages = {}
    for key in histories:
        page = pages[key]
        params = request.GET.copy()
        def link(target):
            params[key + "_page"] = target
            return "?" + params.urlencode() + "#customer-history-" + key
        history_pages[key] = {"page": page, "total": counts[key],
            "previous_url": link(page - 1) if page > 1 else "",
            "next_url": link(page + 1) if len(rows[key]) > PAGE_SIZE else ""}
        rows[key] = rows[key][:PAGE_SIZE]

    def prepare_production(order):
        order._prefetched_objects_cache = {
            "stages": display_rows(order._display_stages, ProductionStage),
            "shipments": display_rows(order._display_shipments, Shipment),
        }
        status = get_production_operational_status(order)
        order.history_operational_status = status
        order.history_operational_status_label = OPERATIONAL_STATUS_LABELS.get(status, order.get_status_display())
        return status

    counts["production_active"] = sum(row["count"] for row in summaries["production_status"] if row["operational_status"] in OPERATIONAL_ACTIVE_STATUSES)
    counts["production_completed"] = sum(row["count"] for row in summaries["production_status"] if row["operational_status"] in OPERATIONAL_FINISHED_STATUSES)
    for order in rows["legacy_production"]:
        status = prepare_production(order)
        counts["production_active"] += status in OPERATIONAL_ACTIVE_STATUSES
        counts["production_completed"] += status in OPERATIONAL_FINISHED_STATUSES
    production_active, production_completed = [], []
    for order in rows["production"]:
        status = prepare_production(order)
        if status in OPERATIONAL_ACTIVE_STATUSES: production_active.append(order)
        elif status in OPERATIONAL_FINISHED_STATUSES: production_completed.append(order)

    revenue_totals = defaultdict(lambda: {"amount": Decimal("0")})
    total_orders = 0
    for row in summaries["revenue"]:
        if row["amount"]: revenue_totals[(row["currency"] or "CAD").upper()]["amount"] += row["amount"]
        total_orders += row["count"]
    revenue_currency_rows = currency_summary_rows(revenue_totals)
    invoice_totals = {row["code"]: row for row in summaries["invoice_totals"]}
    invoice_currency_rows = currency_summary_rows(invoice_totals, ("total", "paid", "outstanding"))
    total_cost_bdt = (summaries["actual_cost"][0]["total"] or Decimal("0")) if internal and summaries["actual_cost"] else (Decimal("0") if internal else None)
    profit_estimate = profit_margin = None
    if internal:
        revenue_bdt = next((row["amount"] for row in revenue_currency_rows if row["currency"] == "BDT"), Decimal("0"))
        if revenue_bdt > 0 and total_cost_bdt > 0:
            profit_estimate = revenue_bdt - total_cost_bdt
            profit_margin = profit_estimate / revenue_bdt * 100
    for opportunity in rows["opportunities"]:
        cost = getattr(opportunity, "_customer_actual_cost", None)
        opportunity.profit_margin_pct = ((opportunity.kpi_order_value - cost) / opportunity.kpi_order_value) * 100 if (
            internal and opportunity.kpi_currency == "BDT" and opportunity.kpi_order_value and cost is not None and cost > 0
        ) else None
    activity_dates = [customer.updated_at.date() if customer.updated_at else None, customer.created_date]
    for key in ("opportunities", "production", "invoices", "notes", "events"):
        latest = summaries[key + "_stats"][0].get("latest") if summaries[key + "_stats"] else None
        if latest: activity_dates.append(latest.date())
    name = customer.account_brand or customer.contact_name or "Customer"
    request._crm_record_timeline = ("customers", str(customer.pk), rows["timeline"])
    return {
        "customer": customer, "customer_display_name": name,
        "customer_initials": "".join(part[0] for part in name.replace("/", " ").replace("-", " ").split()[:2]).upper() or "C",
        "customer_status_key": "active" if customer.is_active else "inactive",
        "customer_status_label": "Active" if customer.is_active else "Inactive",
        "leads": rows["leads"], "opportunities": rows["opportunities"], "active_opps": rows["active"],
        "production_active": production_active, "production_completed": production_completed,
        "shipments": rows["shipments"], "payment_history": rows["payments"],
        "invoices": rows["invoices"], "unpaid_invoices": rows["unpaid"],
        "invoice_currency_rows": invoice_currency_rows, "revenue_currency_rows": revenue_currency_rows,
        "total_orders": total_orders, "total_cost_bdt": total_cost_bdt,
        "profit_estimate": profit_estimate, "profit_margin": profit_margin,
        "can_view_internal_financials": internal, "last_activity": max(filter(None, activity_dates), default=None),
        "notes_list": rows["notes"], "events": rows["events"], "prod_orders": rows["production"],
        "local_sewing_summary": summarize_local_sewing_orders(totals=summaries["sewing"][0] if summaries["sewing"] else {}),
        "can_view_local_sewing_financials": can_view_local_sewing_financials(request.user),
        "can_archive_customer": _can_archive_customer(request.user),
        "customer_linked_records": _customer_linked_record_labels(customer),
        "customer_counts": counts, "customer_history_pages": history_pages,
        "customer_legacy_status_count": len(rows["legacy_production"]),
    }
