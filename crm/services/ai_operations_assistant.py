from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum, Window
from django.db.models.functions import RowNumber
from django.db.utils import OperationalError, ProgrammingError
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from crm.models import (
    AutomationNotification,
    CostingHeader,
    InventoryItem,
    Invoice,
    ProductionOrder,
    ProductionStage,
    Shipment,
)
from crm.permissions import get_access
from crm.services.costing_currency import currency_summary_rows, format_finance_money
from crm.services.financial_permissions import scope_invoices_for_user
from crm.services.production_operational_status import (
    OPERATIONAL_FINISHED_STATUSES,
    get_production_operational_status,
)


def _decimal(value):
    if value in (None, ""):
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _money(value, currency="CAD"):
    rendered = format_finance_money(value, currency)
    return f"BDT {rendered}" if currency == "BDT" else rendered


def _native_summary(rows, key):
    totals = {row["currency"]: {"amount": row[key] or Decimal("0")} for row in rows}
    return " · ".join(_money(row["amount"], row["currency"]) for row in currency_summary_rows(totals)) or "No invoiced amount"


def _invoice_source(invoice_qs):
    return invoice_qs if invoice_qs is not None else Invoice.objects.exclude(status="cancelled")


def _safe_reverse(name, *args):
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return ""


def _customer_label(customer):
    if not customer:
        return "No customer"
    return getattr(customer, "account_brand", "") or getattr(customer, "contact_name", "") or str(customer)


def _invoice_label(invoice):
    return f"{invoice.invoice_number} - {_customer_label(getattr(invoice, 'customer', None))}"


def _production_label(order):
    return getattr(order, "purchase_order_number", "") or getattr(order, "title", "") or f"Production {order.pk}"


def _costing_label(costing):
    quote = getattr(costing, "quotation_number", "") or f"Costing {costing.pk}"
    style = getattr(costing, "style_name", "") or getattr(costing, "product_type", "")
    return f"{quote}{' - ' + style if style else ''}"


def _inventory_label(item):
    return getattr(item, "name", "") or f"Inventory {item.pk}"


def _tone_for_count(value, warning=1, bad=3):
    value = int(value or 0)
    if value >= bad:
        return "bad"
    if value >= warning:
        return "warn"
    return "good"


def _access_flags(user):
    flags = {
        "can_view_page": False,
        "can_view_ceo_tools": False,
        "can_view_financials": False,
        "can_view_profit": False,
        "can_view_quotations": False,
        "can_view_production": False,
        "can_view_shipping": False,
        "can_view_inventory": False,
        "can_view_lifecycle": False,
    }
    if not user or not getattr(user, "is_authenticated", False):
        return flags
    if getattr(user, "is_superuser", False):
        return {key: True for key in flags}

    try:
        access = get_access(user)
    except (OperationalError, ProgrammingError):
        return flags

    can_ceo = bool(getattr(access, "can_view_ceo_tools", False))
    can_internal_costing = bool(getattr(access, "can_view_internal_costing", False))
    can_accounting = bool(getattr(access, "can_accounting_ca", False) or getattr(access, "can_accounting_bd", False))
    can_production = bool(getattr(access, "can_production", False))
    can_shipping = bool(getattr(access, "can_shipping", False))
    can_inventory = bool(getattr(access, "can_inventory", False))
    can_costing = bool(getattr(access, "can_costing", False))
    can_ai = bool(getattr(access, "can_ai", False))

    flags["can_view_page"] = bool(can_ai or can_ceo)
    flags["can_view_ceo_tools"] = can_ceo
    flags["can_view_financials"] = bool(can_accounting or can_ceo)
    flags["can_view_profit"] = bool(can_internal_costing)
    flags["can_view_quotations"] = bool(can_ceo or (can_costing and can_internal_costing))
    flags["can_view_production"] = bool(can_ceo or can_production)
    flags["can_view_shipping"] = bool(can_ceo or can_shipping or can_production)
    flags["can_view_inventory"] = bool(can_ceo or can_inventory)
    flags["can_view_lifecycle"] = bool(can_ceo or can_accounting or can_production or can_shipping or can_internal_costing)
    return flags


def _invoice_metric_queries(invoice_qs, today):
    month_start = today.replace(day=1)
    open_filter = Q(total_amount__gt=F("paid_amount")) & ~Q(status="paid")
    totals = invoice_qs.order_by().values("currency").annotate(
        invoiced=Sum("total_amount", filter=Q(issue_date__gte=month_start)),
        outstanding=Sum(
            ExpressionWrapper(F("total_amount") - F("paid_amount"), output_field=DecimalField(max_digits=14, decimal_places=2)),
            filter=open_filter,
        ),
        overdue_count=Count("pk", filter=open_filter & Q(due_date__lt=today)),
    )
    overdue = invoice_qs.filter(total_amount__gt=F("paid_amount")).exclude(status="paid").filter(due_date__lt=today).select_related("customer").order_by("due_date", "-total_amount")[:8]
    return totals, overdue


def _invoice_metrics(flags, today, *, invoice_qs=None, display=None):
    if not flags["can_view_financials"]:
        return {
            "revenue_label": "Restricted",
            "outstanding_label": "Restricted",
            "overdue_count": 0,
            "overdue_rows": [],
        }
    month_start = today.replace(day=1)
    try:
        invoice_qs = _invoice_source(invoice_qs)
        open_filter = Q(total_amount__gt=F("paid_amount")) & ~Q(status="paid")
        totals_qs, overdue_qs = _invoice_metric_queries(invoice_qs, today)
        totals = list(totals_qs) if display is None else display["totals"]
        overdue_qs = overdue_qs if display is None else display["overdue"]
        rows = [
            {
                "label": _invoice_label(invoice),
                "metric": _money(invoice.balance, invoice.currency or "CAD"),
                "detail": f"Due {invoice.due_date:%b %d, %Y}" if invoice.due_date else "No due date",
                "url": _safe_reverse("invoice_view", invoice.pk),
                "tone": "bad",
            }
            for invoice in overdue_qs[:8]
        ]
        return {
            "revenue_label": _native_summary(totals, "invoiced"),
            "outstanding_label": _native_summary(totals, "outstanding"),
            "overdue_count": sum(row["overdue_count"] for row in totals),
            "overdue_rows": rows,
        }
    except (OperationalError, ProgrammingError):
        return {
            "revenue_label": "Unavailable",
            "outstanding_label": "Unavailable",
            "overdue_count": 0,
            "overdue_rows": [],
        }


def _quotation_rows(flags, today, limit=8):
    if not flags["can_view_quotations"]:
        return []
    stale_date = today - timedelta(days=3)
    try:
        qs = (
            CostingHeader.objects.select_related("customer", "opportunity")
            .exclude(quotation_number="")
            .filter(Q(quoted_at__date__lte=stale_date) | Q(updated_at__date__lte=stale_date))
            .filter(invoices__isnull=True)
            .distinct()
            .order_by("quoted_at", "updated_at")[:limit]
        )
        return [
            {
                "label": _costing_label(costing),
                "metric": "Waiting approval",
                "detail": _customer_label(costing.customer),
                "url": _safe_reverse("cost_sheet_detail", costing.pk),
                "tone": "warn",
            }
            for costing in qs
        ]
    except (OperationalError, ProgrammingError):
        return []


def _production_metrics(flags, today, *, user=None):
    if not flags["can_view_production"]:
        return {"delayed_count": 0, "attention_rows": [], "qc_delayed_count": 0}
    try:
        from django.contrib.auth import get_user_model
        from django.db.models import OuterRef, Subquery, Value
        from crm.services.platform_tools import display_rows_subquery, display_rows
        # Only past-deadline orders can contribute; retain the existing status resolver.
        orders = ProductionOrder.objects.filter(bulk_deadline__lt=today).select_related("customer").order_by("bulk_deadline", "-updated_at")
        if user is not None:
            stages = ProductionStage.objects.filter(order_id=OuterRef("pk"))
            shipments = Shipment.objects.filter(order_id=OuterRef("pk"))
            orders = orders.annotate(_display_stages=display_rows_subquery(stages), _display_shipments=display_rows_subquery(shipments))
            qc = ProductionStage.objects.filter(stage_key="qc", planned_end__lt=today).exclude(status="done").order_by().values(bucket=Value(1)).annotate(total=Count("pk")).values("total")
            widgets = get_user_model().objects.filter(pk=user.pk).annotate(orders=display_rows_subquery(orders), qc_count=Subquery(qc)).values("orders", "qc_count").get()
            orders = display_rows(widgets["orders"], ProductionOrder)
            for order in orders:
                order._prefetched_objects_cache = {"stages": display_rows(order._display_stages, ProductionStage), "shipments": display_rows(order._display_shipments, Shipment)}
            qc_delayed_count = widgets["qc_count"] or 0
        else:
            orders = orders.prefetch_related("stages", "shipments")
            qc_delayed_count = ProductionStage.objects.filter(stage_key="qc", planned_end__lt=today).exclude(status="done").count()
        production_rows = [{"order": order, "operational_status": get_production_operational_status(order)} for order in orders]
        delayed_rows = [
            row for row in production_rows
            if row["order"].bulk_deadline
            and row["order"].bulk_deadline < today
            and row["operational_status"] not in OPERATIONAL_FINISHED_STATUSES
        ]
        rows = [
            {
                "label": _production_label(order),
                "metric": "Delayed",
                "detail": f"Bulk deadline {order.bulk_deadline:%b %d, %Y}" if order.bulk_deadline else "No deadline",
                "url": _safe_reverse("production_detail", order.pk),
                "tone": "bad",
            }
            for order in [row["order"] for row in delayed_rows[:8]]
        ]
        return {"delayed_count": len(delayed_rows), "attention_rows": rows, "qc_delayed_count": qc_delayed_count}
    except (OperationalError, ProgrammingError):
        return {"delayed_count": 0, "attention_rows": [], "qc_delayed_count": 0}


def _shipment_metrics(flags, today):
    if not flags["can_view_shipping"]:
        return {"issue_count": 0, "issue_rows": []}
    try:
        issue_qs = (
            Shipment.objects.select_related("order", "customer")
            .exclude(status__in=["delivered", "cancelled"])
            .filter(Q(ship_date__lt=today) | Q(tracking_number=""))
            .order_by("ship_date", "-updated_at")
        )
        issues = list(issue_qs.annotate(_issue_count=Window(Count("pk")))[:8])
        rows = [
            {
                "label": str(shipment),
                "metric": shipment.get_status_display(),
                "detail": "Missing tracking" if not shipment.tracking_number else f"Ship date {shipment.ship_date:%b %d, %Y}" if shipment.ship_date else "Needs update",
                "url": _safe_reverse("shipment_detail", shipment.pk),
                "tone": "warn",
            }
            for shipment in issues
        ]
        return {"issue_count": issues[0]._issue_count if issues else 0, "issue_rows": rows}
    except (OperationalError, ProgrammingError):
        return {"issue_count": 0, "issue_rows": []}


def _inventory_metrics(flags, limit=8):
    if not flags["can_view_inventory"]:
        return {"low_count": 0, "critical_count": 0, "rows": []}
    try:
        active = InventoryItem.objects.filter(is_active=True)
        from django.db.models import Case, When, Value
        low = Q(quantity__lte=F("reorder_level")) | Q(reorder_level=0, quantity__lte=F("min_level"))
        critical = Q(quantity__lt=0) | Q(quantity__lte=F("minimum_stock")) | Q(minimum_stock=0, quantity__lte=F("min_level"))
        items = list(active.annotate(_is_low=Case(When(low, then=Value(1)), default=Value(0)),
            _low_count=Window(Count("pk", filter=low)), _critical_count=Window(Count("pk", filter=critical))
            ).order_by("-_is_low", "quantity", "name")[:max(1, limit)])
        rows = [
            {
                "label": _inventory_label(item),
                "metric": f"{item.quantity} {item.unit_type}",
                "detail": f"Reorder level {item.effective_reorder_level}",
                "url": _safe_reverse("inventory_detail", item.pk),
                "tone": "bad" if item.quantity <= item.effective_minimum_stock else "warn",
            }
            for item in items[:limit] if item._is_low
        ]
        return {"low_count": items[0]._low_count if items else 0, "critical_count": items[0]._critical_count if items else 0, "rows": rows}
    except (OperationalError, ProgrammingError):
        return {"low_count": 0, "critical_count": 0, "rows": []}


def _automation_alert_query(flags, limit=8):
    visible = set()
    if flags["can_view_financials"]:
        visible.add("invoice")
    if flags["can_view_production"]:
        visible.add("production")
    if flags["can_view_inventory"]:
        visible.add("inventory")
    if flags["can_view_lifecycle"]:
        visible.add("lifecycle")
    return AutomationNotification.objects.filter(is_resolved=False, rule_type__in=visible).select_related("rule").order_by("is_read", "-updated_at")[:limit]


def _automation_alerts(flags, limit=8, *, display=None):
    try:
        return display["alerts"] if display is not None else list(_automation_alert_query(flags, limit))
    except (OperationalError, ProgrammingError):
        return []


def _profit_rows(flags, limit=5, *, invoice_qs=None):
    if not flags["can_view_profit"]:
        return []
    try:
        profit_expr = ExpressionWrapper(
            F("total_amount") - F("sewing_charge") - F("other_internal_cost"),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        )
        rows = (
            _invoice_source(invoice_qs)
            .values("currency", "customer_id", "customer__account_brand", "customer__contact_name")
            .annotate(profit=Sum(profit_expr), revenue=Sum("total_amount"), invoice_count=Count("id"))
            .annotate(currency_rank=Window(
                expression=RowNumber(), partition_by=[F("currency")],
                order_by=[F("profit").desc(), F("customer_id").asc()],
            ))
            .filter(currency_rank__lte=limit)
            .order_by("currency", "-profit")
        )
        return [
            {
                "label": row.get("customer__account_brand") or row.get("customer__contact_name") or "No customer",
                "metric": _money(row.get("profit"), row["currency"]),
                "detail": f"{row.get('invoice_count') or 0} invoice(s), invoiced {_money(row.get('revenue'), row['currency'])}; ranked within {row['currency']}.",
                "url": "",
                "tone": "good",
            }
            for row in rows
        ]
    except (OperationalError, ProgrammingError):
        return []


def _best_profit_query(invoice_qs):
    profit_expr = ExpressionWrapper(
        F("total_amount") - F("sewing_charge") - F("other_internal_cost"),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )
    return (
            _invoice_source(invoice_qs)
            .select_related("customer")
            .annotate(ai_profit=profit_expr)
            .annotate(currency_rank=Window(
                expression=RowNumber(), partition_by=[F("currency")],
                order_by=[F("ai_profit").desc(), F("total_amount").desc(), F("pk").asc()],
            ))
            .filter(currency_rank=1)
            .order_by("currency")
    )


def _most_profitable_invoice(flags, *, invoice_qs=None, display=None):
    if not flags["can_view_profit"]:
        return None
    try:
        invoices = list(_best_profit_query(invoice_qs)) if display is None else display["best_profit"]
        if not invoices:
            return None
        return {
            "label": " · ".join(f"{invoice.currency}: {invoice.invoice_number}" for invoice in invoices),
            "metric": _native_summary([{"currency": invoice.currency, "profit": invoice.ai_profit} for invoice in invoices], "profit"),
            "detail": "Highest estimated invoice profit within each currency; currencies are not compared.",
            "url": _safe_reverse("invoice_view", invoices[0].pk) if len(invoices) == 1 else "",
            "tone": "good",
        }
    except (OperationalError, ProgrammingError):
        return None


def _top_customer_query(invoice_qs, today):
    month_start = today.replace(day=1)
    return (
            _invoice_source(invoice_qs)
            .filter(issue_date__gte=month_start)
            .values("currency", "customer_id", "customer__account_brand", "customer__contact_name")
            .annotate(revenue=Sum("total_amount"), invoice_count=Count("id"))
            .annotate(currency_rank=Window(
                expression=RowNumber(), partition_by=[F("currency")],
                order_by=[F("revenue").desc(), F("customer_id").asc()],
            ))
            .filter(currency_rank=1)
            .order_by("currency")
    )


def _top_customer_this_month(flags, today, *, invoice_qs=None, display=None):
    if not flags["can_view_financials"]:
        return None
    try:
        rows = list(_top_customer_query(invoice_qs, today)) if display is None else display["top_customer"]
        if not rows:
            return None
        return {
            "label": " · ".join(f"{row['currency']}: {row.get('customer__account_brand') or row.get('customer__contact_name') or 'No customer'}" for row in rows),
            "metric": _native_summary(rows, "revenue"),
            "detail": "Highest invoiced amount within each currency this month; no currency conversion.",
            "url": "",
            "tone": "blue",
        }
    except (OperationalError, ProgrammingError):
        return None


def _low_margin_query(invoice_qs):
    return (
                _invoice_source(invoice_qs)
                .filter(total_amount__gt=0)
                .select_related("customer")
                .annotate(
                    ai_profit=ExpressionWrapper(
                        F("total_amount") - F("sewing_charge") - F("other_internal_cost"),
                        output_field=DecimalField(max_digits=14, decimal_places=2),
                    )
                )
                .annotate(
                    ai_margin_floor=ExpressionWrapper(
                        F("total_amount") * Decimal("0.10"),
                        output_field=DecimalField(max_digits=14, decimal_places=2),
                    )
                )
                .filter(ai_profit__lt=F("ai_margin_floor"))
                .order_by("ai_profit", "-total_amount")
                [:1]
    )


def _recommendations(flags, invoice_metrics, quotation_rows, production_metrics, shipment_metrics, inventory_metrics, limit=12, *, invoice_qs=None, display=None):
    recommendations = []

    for row in invoice_metrics.get("overdue_rows", [])[:4]:
        recommendations.append({"title": f"Contact customer for overdue payment: {row['label']}", "detail": row["detail"], "priority": 100, "tone": "bad", "url": row["url"]})
    for row in inventory_metrics.get("rows", [])[:4]:
        recommendations.append({"title": f"Reorder {row['label']}", "detail": row["detail"], "priority": 92 if row["tone"] == "bad" else 82, "tone": row["tone"], "url": row["url"]})
    for row in production_metrics.get("attention_rows", [])[:4]:
        recommendations.append({"title": f"Review production order: {row['label']}", "detail": row["detail"], "priority": 88 if row["tone"] == "bad" else 72, "tone": row["tone"], "url": row["url"]})
    for row in shipment_metrics.get("issue_rows", [])[:3]:
        recommendations.append({"title": f"Update shipment: {row['label']}", "detail": row["detail"], "priority": 78, "tone": "warn", "url": row["url"]})
    for row in quotation_rows[:3]:
        recommendations.append({"title": f"Follow up quotation {row['label']}", "detail": row["detail"], "priority": 70, "tone": "warn", "url": row["url"]})

    if flags["can_view_profit"]:
        try:
            candidates = list(_low_margin_query(invoice_qs)) if display is None else display["low_margin"]
            low_margin = candidates[0] if candidates else None
            if low_margin:
                recommendations.append(
                    {
                        "title": f"Review low margin order {low_margin.invoice_number}",
                        "detail": f"Estimated gross profit {_money(getattr(low_margin, 'ai_profit', 0), low_margin.currency or 'CAD')}.",
                        "priority": 76,
                        "tone": "warn",
                        "url": _safe_reverse("invoice_view", low_margin.pk),
                    }
                )
        except (OperationalError, ProgrammingError):
            pass

    seen = set()
    unique = []
    for item in sorted(recommendations, key=lambda row: row["priority"], reverse=True):
        key = (item["title"], item.get("url", ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique[:limit]


def _risk_score(invoice_metrics, production_metrics, shipment_metrics, inventory_metrics, quotation_rows):
    raw = (
        int(invoice_metrics.get("overdue_count") or 0) * 14
        + int(production_metrics.get("delayed_count") or 0) * 12
        + int(production_metrics.get("qc_delayed_count") or 0) * 8
        + int(shipment_metrics.get("issue_count") or 0) * 8
        + int(inventory_metrics.get("critical_count") or 0) * 10
        + len(quotation_rows) * 5
    )
    return min(100, raw)


def _question_answer(question, flags, invoice_metrics, quotation_rows, production_metrics, shipment_metrics, inventory_metrics, *, invoice_qs=None):
    question_clean = (question or "").strip()
    normalized = question_clean.lower()
    if not question_clean:
        return {
            "question": "",
            "title": "Ask an operational question",
            "answer": "Choose a suggested question or type one. Answers are rule-based and use CRM data only.",
            "rows": [],
            "restricted": False,
        }

    if "profitable" in normalized or "profit" in normalized:
        if not flags["can_view_profit"]:
            return {
                "question": question_clean,
                "title": "Profit answer restricted",
                "answer": "Profit, margin, and internal cost answers require internal costing permission.",
                "rows": [],
                "restricted": True,
            }
        rows = _profit_rows(flags, invoice_qs=invoice_qs)
        return {
            "question": question_clean,
            "title": "Most profitable customers by currency",
            "answer": "Estimated invoice profit is ranked within each native currency. CAD, USD and BDT are not combined or converted.",
            "rows": rows,
            "restricted": False,
        }

    if "quotation" in normalized or "quote" in normalized:
        return {
            "question": question_clean,
            "title": "Quotations needing follow-up",
            "answer": "Quotations with no invoice conversion and older activity are listed first.",
            "rows": quotation_rows,
            "restricted": not flags["can_view_quotations"],
        }

    if "material" in normalized or "reorder" in normalized or "stock" in normalized:
        return {
            "question": question_clean,
            "title": "Materials to reorder",
            "answer": "Materials at or below reorder thresholds are prioritized.",
            "rows": inventory_metrics.get("rows", []),
            "restricted": not flags["can_view_inventory"],
        }

    if "invoice" in normalized or "overdue" in normalized or "payment" in normalized:
        return {
            "question": question_clean,
            "title": "Overdue invoices",
            "answer": "Invoices past due with open balances are listed first.",
            "rows": invoice_metrics.get("overdue_rows", []),
            "restricted": not flags["can_view_financials"],
        }

    if "shipment" in normalized or "tracking" in normalized:
        return {
            "question": question_clean,
            "title": "Shipment issues",
            "answer": "Shipments with missing tracking or past ship dates are listed first.",
            "rows": shipment_metrics.get("issue_rows", []),
            "restricted": not flags["can_view_shipping"],
        }

    if "production" in normalized or "delayed" in normalized or "orders" in normalized:
        return {
            "question": question_clean,
            "title": "Production orders needing attention",
            "answer": "Delayed and held production orders are listed first.",
            "rows": production_metrics.get("attention_rows", []),
            "restricted": not flags["can_view_production"],
        }

    return {
        "question": question_clean,
        "title": "Operational answer",
        "answer": "I can answer questions about profitable customers, quotation follow-up, delayed orders, reorder materials, overdue invoices, and production attention.",
        "rows": [],
        "restricted": False,
    }


def _invoice_display_batch(user, flags, today, invoice_qs):
    from django.contrib.auth import get_user_model
    from crm.services.platform_tools import display_rows_subquery, display_rows, display_values
    queries = {"alerts": (_automation_alert_query(flags), None)}
    if flags["can_view_financials"]:
        totals, overdue = _invoice_metric_queries(invoice_qs, today)
        queries.update(totals=(totals, ("currency", "invoiced", "outstanding", "overdue_count")),
                       overdue=(overdue, None),
                       top_customer=(_top_customer_query(invoice_qs, today), ("currency", "customer_id", "customer__account_brand", "customer__contact_name", "revenue", "invoice_count")))
    if flags["can_view_profit"]:
        queries.update(best_profit=(_best_profit_query(invoice_qs), None), low_margin=(_low_margin_query(invoice_qs), None))
    if not queries:
        return {}
    row = get_user_model().objects.filter(pk=user.pk).annotate(**{
        name: display_rows_subquery(query, values=columns) for name, (query, columns) in queries.items()
    }).values(*queries).get()
    return {name: display_values(row[name], query) if columns else display_rows(row[name], query.model, annotations=query.query.annotations)
            for name, (query, columns) in queries.items()}


def build_ai_operations_context(user, question=""):
    today = timezone.localdate()
    flags = _access_flags(user)
    invoice_qs = scope_invoices_for_user(Invoice.objects.exclude(status="cancelled"), user)
    display = _invoice_display_batch(user, flags, today, invoice_qs)
    invoice_metrics = _invoice_metrics(flags, today, invoice_qs=invoice_qs, display=display)
    quotation_rows = _quotation_rows(flags, today)
    production_metrics = _production_metrics(flags, today, user=user)
    shipment_metrics = _shipment_metrics(flags, today)
    inventory_metrics = _inventory_metrics(flags)
    automation_alerts = _automation_alerts(flags, display=display)
    recommendations = _recommendations(flags, invoice_metrics, quotation_rows, production_metrics, shipment_metrics, inventory_metrics, invoice_qs=invoice_qs, display=display)
    risk_score = _risk_score(invoice_metrics, production_metrics, shipment_metrics, inventory_metrics, quotation_rows)

    daily_summary = [
        {"label": "Invoiced this month", "value": invoice_metrics["revenue_label"], "note": "Separate native currencies; not recognized Core revenue.", "tone": "blue"},
        {"label": "Outstanding Invoices", "value": invoice_metrics["outstanding_label"], "note": f"{invoice_metrics['overdue_count']} overdue.", "tone": _tone_for_count(invoice_metrics["overdue_count"], 1, 3)},
        {"label": "Delayed Production", "value": production_metrics["delayed_count"] if flags["can_view_production"] else "Restricted", "note": "Orders past deadline.", "tone": _tone_for_count(production_metrics["delayed_count"], 1, 3)},
        {"label": "Shipment Issues", "value": shipment_metrics["issue_count"] if flags["can_view_shipping"] else "Restricted", "note": "Missing tracking or delayed.", "tone": _tone_for_count(shipment_metrics["issue_count"], 1, 3)},
        {"label": "Low Inventory", "value": inventory_metrics["low_count"] if flags["can_view_inventory"] else "Restricted", "note": f"{inventory_metrics['critical_count']} critical.", "tone": _tone_for_count(inventory_metrics["critical_count"], 1, 3)},
        {"label": "Critical Alerts", "value": len([a for a in automation_alerts if a.priority == "critical"]), "note": "Open automation alerts.", "tone": _tone_for_count(len([a for a in automation_alerts if a.priority == "critical"]), 1, 2)},
    ]

    risk_cards = []
    for row in invoice_metrics.get("overdue_rows", [])[:3]:
        risk_cards.append({"title": "Overdue invoice", **row})
    for row in production_metrics.get("attention_rows", [])[:3]:
        risk_cards.append({"title": "Production risk", **row})
    for row in inventory_metrics.get("rows", [])[:3]:
        risk_cards.append({"title": "Inventory shortage", **row})
    for row in shipment_metrics.get("issue_rows", [])[:2]:
        risk_cards.append({"title": "Shipment risk", **row})
    for row in quotation_rows[:2]:
        risk_cards.append({"title": "Quotation follow-up", **row})

    insights = []
    top_customer = _top_customer_this_month(flags, today, invoice_qs=invoice_qs, display=display)
    if top_customer:
        insights.append({"title": "Top customers by currency this month", **top_customer})
    profitable_invoice = _most_profitable_invoice(flags, invoice_qs=invoice_qs, display=display)
    if profitable_invoice:
        insights.append({"title": "Highest estimated invoice profit by currency", **profitable_invoice})
    if risk_cards:
        highest = risk_cards[0]
        insights.append({"title": "Highest risk order", "label": highest["label"], "metric": highest["metric"], "detail": highest["detail"], "url": highest["url"], "tone": highest["tone"]})
    if inventory_metrics.get("rows"):
        row = inventory_metrics["rows"][0]
        insights.append({"title": "Inventory concern", **row})
    if production_metrics.get("qc_delayed_count"):
        insights.append({"title": "Production bottleneck", "label": "QC delayed", "metric": production_metrics["qc_delayed_count"], "detail": "QC stages past planned end.", "url": "", "tone": "warn"})

    question_answer = _question_answer(question, flags, invoice_metrics, quotation_rows, production_metrics, shipment_metrics, inventory_metrics, invoice_qs=invoice_qs)

    return {
        "today": today,
        "access_flags": flags,
        "daily_summary": daily_summary,
        "recommendations": recommendations,
        "risk_score": risk_score,
        "risk_tone": "bad" if risk_score >= 70 else "warn" if risk_score >= 30 else "good",
        "risk_cards": risk_cards[:10],
        "question_answer": question_answer,
        "automation_alerts": automation_alerts,
        "executive_insights": insights[:6],
        "suggested_questions": [
            "Which customers are most profitable?",
            "Which quotations need follow up?",
            "Which orders are delayed?",
            "Which materials should be reordered?",
            "Which invoices are overdue?",
            "Which production orders need attention?",
        ],
        "operations_counts": {
            "quotation_followups": len(quotation_rows),
            "overdue_invoices": invoice_metrics.get("overdue_count") or 0,
            "delayed_production": production_metrics.get("delayed_count") or 0,
            "shipment_issues": shipment_metrics.get("issue_count") or 0,
            "low_inventory": inventory_metrics.get("low_count") or 0,
            "critical_inventory": inventory_metrics.get("critical_count") or 0,
        },
    }
