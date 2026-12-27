from decimal import Decimal

from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.urls import NoReverseMatch, reverse

from crm.models import CostingHeader, Invoice, Opportunity, OrderLifecycle, ProductionOrder, QuickCosting, Shipment
from crm.permissions import can_view_internal_costing
from crm.services.order_lifecycle import lifecycle_timeline_steps


LIFECYCLE_SELECT_RELATED = (
    "customer",
    "lead",
    "lead__assigned_to",
    "opportunity",
    "opportunity__assigned_to",
    "opportunity__lead__assigned_to",
    "costing",
    "quotation",
    "invoice",
    "invoice__quick_costing",
    "invoice__customer",
    "production_order",
    "production_order__customer",
    "production_order__product",
    "production_order__costing_header",
    "shipping_record",
    "shipping_record__order",
)


def _safe_url(url_name, record):
    pk = getattr(record, "pk", None)
    if not pk:
        return ""
    try:
        return reverse(url_name, args=[pk])
    except NoReverseMatch:
        return ""


def _money(currency, value):
    if value in (None, ""):
        return ""
    try:
        amount = Decimal(str(value))
    except Exception:
        return ""
    prefix = f"{currency} " if currency else ""
    return f"{prefix}{amount:,.2f}"


def _display_money(currency, value):
    if value in (None, ""):
        return ""
    try:
        amount = Decimal(str(value))
    except Exception:
        return ""
    code = (currency or "CAD").upper()
    if code == "BDT":
        return f"BDT ৳{amount:,.2f}"
    if code in {"CAD", "USD"}:
        return f"{code} ${amount:,.2f}"
    return f"{code} {amount:,.2f}"


def _opportunity_sales_value_lines(opportunity):
    if not opportunity:
        return {}
    currency = (getattr(opportunity, "order_currency", "") or "CAD").upper()
    selected_amount = getattr(opportunity, "order_value_usd", None)
    converted_bdt = getattr(opportunity, "order_value", None)
    lines = {}

    if currency == "CAD":
        if selected_amount is not None:
            lines["cad"] = _display_money("CAD", selected_amount)
            if converted_bdt is not None:
                lines["bdt"] = _display_money("BDT", converted_bdt)
        elif converted_bdt is not None:
            # Preserve legacy CAD rows that predate the selected-currency field.
            lines["cad"] = _display_money("CAD", converted_bdt)
    elif currency == "BDT":
        amount = converted_bdt if converted_bdt is not None else selected_amount
        if amount is not None:
            lines["bdt"] = _display_money("BDT", amount)
    elif currency == "USD":
        if selected_amount is not None:
            lines["native"] = _display_money("USD", selected_amount)
        if converted_bdt is not None:
            lines["bdt"] = _display_money("BDT", converted_bdt)
    elif converted_bdt is not None:
        lines["native"] = _display_money(currency, converted_bdt)

    return lines


def _display_name(user):
    if not user:
        return ""
    return user.get_full_name() or user.username


def _customer_label(customer, lead=None):
    if customer:
        return (
            getattr(customer, "account_brand", "")
            or getattr(customer, "contact_name", "")
            or str(customer)
        )
    if lead:
        return (
            getattr(lead, "account_brand", "")
            or getattr(lead, "contact_name", "")
            or str(lead)
        )
    return "Customer not linked"


def _is_quotation(costing):
    if costing and hasattr(costing, "quotation_status"):
        return bool(
            getattr(costing, "quotation_number", "")
            and getattr(costing, "quoted_at", None)
            and getattr(costing, "quotation_status", "") == CostingHeader.QUOTATION_STATUS_APPROVED
        )
    return bool(
        costing
        and getattr(costing, "quotation_number", "")
        and getattr(costing, "quoted_at", None)
        and not getattr(costing, "quotation_revision_required", False)
        and getattr(costing, "status", "") in QuickCosting.ACTIVE_APPROVED_STATUSES
    )


def _is_quick_costing(costing):
    return bool(costing and getattr(costing, "costing_type", "") == "quick")


def _costing_url_name(costing):
    return "quick_costing_detail" if _is_quick_costing(costing) else "cost_sheet_detail"


def _quotation_url_name(quotation):
    return "quick_costing_client_quotation" if _is_quick_costing(quotation) else "cost_sheet_client_quotation"


def _costing_type_label(costing):
    return "Quick Costing" if _is_quick_costing(costing) else "Advanced Costing"


def _latest_by_updated_at(*records):
    records = [record for record in records if record]
    if not records:
        return None
    return max(records, key=lambda record: getattr(record, "updated_at", None) or getattr(record, "created_at", None))


def _workflow_costing_record(links):
    return _latest_by_updated_at(links.get("costing"), links.get("quick_costing"))


def _workflow_costing_count(links):
    return int(links.get("advanced_costing_count") or 0) + int(links.get("quick_costing_count") or 0)


def _workflow_costing_notes(costing, links):
    if not costing:
        return ""
    count = _workflow_costing_count(links)
    label = _costing_type_label(costing)
    if count > 1:
        return f"{label} · {count} total costings"
    return label


def _first_or_none(queryset):
    try:
        return queryset.first()
    except Exception:
        return None


def _invoice_workflow_relationships(opportunity):
    """Read invoice workflow counts without joining independent one-to-many rows."""
    if hasattr(opportunity, "_display_relationship_summary"):
        return opportunity._display_relationship_summary
    return Opportunity.objects.filter(pk=opportunity.pk).annotate(
        **workflow_relationship_annotations()
    ).values("advanced_count", "quick_count", "has_active_quick", "has_production", "has_shipment").first()


def workflow_relationship_annotations(opportunity_field="pk"):
    """Attach the existing workflow summary to a record already being loaded."""
    costings = CostingHeader.objects.filter(opportunity_id=OuterRef(opportunity_field))
    quick_costings = QuickCosting.objects.filter(opportunity_id=OuterRef(opportunity_field))
    return dict(
        advanced_count=Subquery(costings.order_by().values("opportunity_id").annotate(total=Count("pk")).values("total")),
        quick_count=Subquery(quick_costings.order_by().values("opportunity_id").annotate(total=Count("pk")).values("total")),
        has_active_quick=Exists(quick_costings.exclude(status__in=QuickCosting.INACTIVE_REPORTING_STATUSES)),
        has_production=Exists(ProductionOrder.objects.filter(opportunity_id=OuterRef(opportunity_field))),
        has_shipment=Exists(Shipment.objects.filter(opportunity_id=OuterRef(opportunity_field))),
    )


def workflow_display_annotations(opportunity_field="pk", *, include_invoices=True):
    """Load navigation fallbacks with the parent record, preserving their ordering."""
    from crm.services.platform_tools import display_rows_subquery
    invoice = Invoice.objects.select_related("order", "order__product", "customer").order_by("-created_at", "-id")
    shipments = Shipment.objects.select_related("order", "order__product", "customer").order_by("-ship_date", "-created_at", "-id")
    costing = CostingHeader.objects.filter(opportunity_id=OuterRef(opportunity_field)).select_related("customer").order_by("-updated_at", "-id")
    quick = QuickCosting.objects.filter(opportunity_id=OuterRef(opportunity_field)).exclude(status__in=QuickCosting.INACTIVE_REPORTING_STATUSES).order_by("-revision_number", "-updated_at", "-id")
    production = ProductionOrder.objects.filter(opportunity_id=OuterRef(opportunity_field)).select_related("customer", "product").order_by("-created_at", "-id")
    customer_fields = ("customer__id", "customer__account_brand", "customer__contact_name")
    production_fields = ("id", "opportunity_id", "customer_id", "product_id", "order_code", "title", "style_name", "qty_total", "bulk_deadline", "status", "created_at", "updated_at")
    order_fields = tuple("order__" + name for name in production_fields) + ("order__product__id", "order__product__name")
    invoice = invoice.only(*[field.attname for field in Invoice._meta.concrete_fields], *customer_fields, *order_fields)
    shipments = shipments.only(*[field.attname for field in Shipment._meta.concrete_fields], *customer_fields, *order_fields)
    costing = costing.only("id", "opportunity_id", "customer_id", "status", "quotation_status", "quotation_number", "quoted_at", "style_name", "style_code", "product_type", "order_quantity", "updated_at", "created_at", *customer_fields)
    quick = quick.only("id", "opportunity_id", "costing_type", "status", "quotation_number", "quoted_at", "quotation_revision_required", "revision_number", "updated_at", "created_at")
    production = production.only(*production_fields, *customer_fields, "product__id", "product__name")
    if include_invoices:
        costing = costing.annotate(_workflow_invoice=display_rows_subquery(invoice.filter(costing_header_id=OuterRef("pk"))[:1]))
        quick = quick.annotate(_workflow_invoice=display_rows_subquery(invoice.filter(quick_costing_id=OuterRef("pk"))[:1]))
        production = production.annotate(_workflow_invoice=display_rows_subquery(invoice.filter(order_id=OuterRef("pk"))[:1]))
    return {
        "_workflow_costing": display_rows_subquery(costing[:1]),
        "_workflow_quick": display_rows_subquery(quick[:1]),
        "_workflow_production": display_rows_subquery(production.annotate(
            _workflow_shipment=display_rows_subquery(shipments.filter(order_id=OuterRef("pk"))[:1]))[:1]),
        "_workflow_shipment": display_rows_subquery(shipments.filter(opportunity_id=OuterRef(opportunity_field))[:1]),
    }


def attach_workflow_display(record, opportunity):
    if opportunity is not None:
        for name in ("_workflow_costing", "_workflow_quick", "_workflow_production", "_workflow_shipment"):
            setattr(opportunity, name, getattr(record, name))


def _display_first(record, name, model, queryset):
    if record is not None and hasattr(record, name):
        from crm.services.platform_tools import display_rows
        rows = display_rows(getattr(record, name), model)
        result = rows[0] if rows else None
        if result is not None and isinstance(record, Opportunity) and hasattr(result, "opportunity_id") and result.opportunity_id == record.pk:
            result.opportunity = record
        return result
    return _first_or_none(queryset() if callable(queryset) else queryset)


def workflow_lifecycle_annotations(*, actuals=False):
    from crm.services.platform_tools import display_rows_subquery
    from crm.models import ActualCostEntry, CostingLineItem
    from django.db.models import Sum
    shipments = Shipment.objects.filter(order_id=OuterRef("production_order_id")).select_related("order", "opportunity", "customer").order_by("-ship_date", "-created_at", "-id")[:1]
    invoices = Invoice.objects.filter(order_id=OuterRef("production_order_id")).select_related(
        "customer", "order", "costing_header").order_by("-created_at", "-id")[:1]
    values = {"_display_shipments": display_rows_subquery(shipments),
              "_display_production_invoice": display_rows_subquery(invoices)}
    if actuals:
        for link in ("costing", "quotation"):
            values[f"_display_{link}_lines"] = display_rows_subquery(CostingLineItem.objects.filter(costing_id=OuterRef(f"{link}_id")))
        values["_display_actual_total"] = Subquery(ActualCostEntry.objects.filter(production_order_id=OuterRef("production_order_id")).order_by().values("production_order_id").annotate(total=Sum("actual_total_cost")).values("total"))
    return values


def prepare_workflow_lifecycle(lifecycle):
    """Feed existing prefetch-aware profit/navigation code from fresh display rows."""
    if lifecycle is None or not hasattr(lifecycle, "_display_shipments"):
        return
    from types import SimpleNamespace
    from crm.models import CostingLineItem
    from crm.services.platform_tools import display_rows
    for link in ("costing", "quotation"):
        costing = getattr(lifecycle, link)
        payload = getattr(lifecycle, f"_display_{link}_lines", None)
        if costing is not None and payload is not None:
            costing._prefetched_objects_cache = {"line_items": display_rows(payload, CostingLineItem)}
            costing._display_costing_inputs = True
    if not lifecycle.production_order_id:
        return
    order = lifecycle.production_order
    order._workflow_shipment = lifecycle._display_shipments
    order._workflow_invoice = lifecycle._display_production_invoice
    cached = getattr(order, "_prefetched_objects_cache", {})
    cached["shipments"] = display_rows(lifecycle._display_shipments, Shipment)
    if hasattr(lifecycle, "_display_actual_total"):
        cached["actual_cost_entries"] = [SimpleNamespace(actual_total_cost=lifecycle._display_actual_total or Decimal("0"))]
    order._prefetched_objects_cache = cached


def find_workflow_lifecycle(
    *,
    lead=None,
    opportunity=None,
    costing=None,
    quotation=None,
    invoice=None,
    production_order=None,
    shipment=None,
):
    query = Q()
    has_query = False

    def add(condition):
        nonlocal query, has_query
        query |= condition
        has_query = True

    if lead and getattr(lead, "pk", None):
        add(Q(lead=lead))
    if opportunity and getattr(opportunity, "pk", None):
        add(Q(opportunity=opportunity))
        if getattr(opportunity, "lead_id", None):
            add(Q(lead_id=opportunity.lead_id))
    if costing and getattr(costing, "pk", None):
        add(Q(costing=costing) | Q(quotation=costing))
        if getattr(costing, "opportunity_id", None):
            add(Q(opportunity_id=costing.opportunity_id))
    if quotation and getattr(quotation, "pk", None):
        add(Q(quotation=quotation) | Q(costing=quotation))
        if getattr(quotation, "opportunity_id", None):
            add(Q(opportunity_id=quotation.opportunity_id))
    if invoice and getattr(invoice, "pk", None):
        add(Q(invoice=invoice))
        if getattr(invoice, "order_id", None):
            add(Q(production_order_id=invoice.order_id))
        if getattr(invoice, "costing_header_id", None):
            add(Q(costing_id=invoice.costing_header_id) | Q(quotation_id=invoice.costing_header_id))
    if production_order and getattr(production_order, "pk", None):
        add(Q(production_order=production_order))
        if getattr(production_order, "opportunity_id", None):
            add(Q(opportunity_id=production_order.opportunity_id))
        if getattr(production_order, "lead_id", None):
            add(Q(lead_id=production_order.lead_id))
        if getattr(production_order, "costing_header_id", None):
            add(
                Q(costing_id=production_order.costing_header_id)
                | Q(quotation_id=production_order.costing_header_id)
            )
    if shipment and getattr(shipment, "pk", None):
        add(Q(shipping_record=shipment))
        if getattr(shipment, "order_id", None):
            add(Q(production_order_id=shipment.order_id))
        if getattr(shipment, "opportunity_id", None):
            add(Q(opportunity_id=shipment.opportunity_id))

    if not has_query:
        return None

    return (
        OrderLifecycle.objects.select_related(*LIFECYCLE_SELECT_RELATED).annotate(**workflow_lifecycle_annotations())
        .filter(query)
        .order_by("-updated_at", "-id")
        .first()
    )


def _hydrate_links(
    *,
    lifecycle=None,
    lead=None,
    opportunity=None,
    costing=None,
    quotation=None,
    quick_costing=None,
    invoice=None,
    production_order=None,
    shipment=None,
    relationship_summary=None,
):
    advanced_costing_count = 1 if costing else 0
    quick_costing_count = 1 if quick_costing else 0

    if lifecycle:
        prepare_workflow_lifecycle(lifecycle)
        lead = lead or lifecycle.lead
        opportunity = opportunity or lifecycle.opportunity
        costing = costing or lifecycle.costing or lifecycle.quotation
        quotation = quotation or lifecycle.quotation
        invoice = invoice or lifecycle.invoice
        production_order = production_order or lifecycle.production_order
        shipment = shipment or lifecycle.shipping_record

    if opportunity and not lead:
        lead = getattr(opportunity, "lead", None)
    if costing:
        opportunity = opportunity or getattr(costing, "opportunity", None)
        quotation = quotation or (costing if _is_quotation(costing) else None)
    if quick_costing:
        opportunity = opportunity or getattr(quick_costing, "opportunity", None)
        quotation = quotation or (quick_costing if _is_quotation(quick_costing) else None)
    if invoice:
        production_order = production_order or getattr(invoice, "order", None)
        costing = costing or getattr(invoice, "costing_header", None)
        quick_costing = quick_costing or getattr(invoice, "quick_costing", None)
        if quick_costing:
            opportunity = opportunity or getattr(quick_costing, "opportunity", None)
        quotation = quotation or (costing if _is_quotation(costing) else None)
        quotation = quotation or (quick_costing if _is_quotation(quick_costing) else None)
    if production_order:
        lead = lead or getattr(production_order, "lead", None)
        opportunity = opportunity or getattr(production_order, "opportunity", None)
        costing = costing or getattr(production_order, "costing_header", None)
        quotation = quotation or (costing if _is_quotation(costing) else None)
    if shipment:
        production_order = production_order or getattr(shipment, "order", None)
        opportunity = opportunity or getattr(shipment, "opportunity", None)

    if lead and not opportunity:
        opportunity = _display_first(lead, "_workflow_opportunity", Opportunity,
            lambda: lead.opportunities.order_by("-created_date", "-id"))
    # Invoice detail already has the linked records. One indexed lookup avoids
    # separate count and empty-relation queries; other screens retain their path.
    relationships = relationship_summary
    if relationships is None and invoice and opportunity:
        relationships = _invoice_workflow_relationships(opportunity)
    if opportunity and not costing and (relationships is None or relationships["advanced_count"]):
        costing = _display_first(opportunity, "_workflow_costing", CostingHeader,
            CostingHeader.objects.select_related("opportunity", "customer")
            .filter(opportunity=opportunity)
            .order_by("-updated_at", "-id")
        )
        quotation = quotation or (costing if _is_quotation(costing) else None)
    if opportunity:
        advanced_costing_count = (relationships["advanced_count"] or 0) if relationships is not None else CostingHeader.objects.filter(opportunity=opportunity).count()
        if not quick_costing and (relationships is None or relationships["has_active_quick"]):
            quick_costing = _display_first(opportunity, "_workflow_quick", QuickCosting,
                QuickCosting.objects.select_related("opportunity", "created_by")
                .filter(opportunity=opportunity)
                .exclude(status__in=QuickCosting.INACTIVE_REPORTING_STATUSES)
                .order_by("-revision_number", "-updated_at", "-id")
            )
        quick_costing_count = (relationships["quick_count"] or 0) if relationships is not None else QuickCosting.objects.filter(opportunity=opportunity).count()
        if _is_quotation(quick_costing):
            quotation = _latest_by_updated_at(quotation, quick_costing)
    if quick_costing and not invoice and not getattr(quick_costing, "_workflow_invoice_resolved", False):
        invoice = _display_first(quick_costing, "_workflow_invoice", Invoice,
            quick_costing.invoices.select_related("order", "customer", "costing_header", "quick_costing")
            .order_by("-created_at", "-id")
        )
    if costing and not invoice:
        invoice = _display_first(costing, "_workflow_invoice", Invoice,
            costing.invoices.select_related("order", "customer", "costing_header")
            .order_by("-created_at", "-id")
        )
    if opportunity and not production_order and (relationships is None or relationships["has_production"]):
        production_order = _display_first(opportunity, "_workflow_production", ProductionOrder,
            ProductionOrder.objects.select_related("lead", "opportunity", "customer", "costing_header")
            .filter(opportunity=opportunity)
            .order_by("-created_at", "-id")
        )
    if invoice and not production_order:
        production_order = getattr(invoice, "order", None)
    if production_order and not invoice:
        invoice = _display_first(production_order, "_workflow_invoice", Invoice,
            production_order.invoices.select_related("customer", "order", "costing_header")
            .order_by("-created_at", "-id")
        )
    if production_order and not shipment:
        shipment = _display_first(production_order, "_workflow_shipment", Shipment,
            lambda: production_order.shipments.select_related("order", "opportunity", "customer")
            .order_by("-ship_date", "-created_at", "-id")
        )
    if opportunity and not shipment and (relationships is None or relationships["has_shipment"]):
        shipment = _display_first(opportunity, "_workflow_shipment", Shipment,
            Shipment.objects.select_related("order", "opportunity", "customer")
            .filter(opportunity=opportunity)
            .order_by("-ship_date", "-created_at", "-id")
        )

    return {
        "lead": lead,
        "opportunity": opportunity,
        "costing": costing,
        "quick_costing": quick_costing,
        "advanced_costing_count": advanced_costing_count,
        "quick_costing_count": quick_costing_count,
        "quotation": quotation,
        "invoice": invoice,
        "production_order": production_order,
        "shipment": shipment,
    }


def _record_label(key, record):
    if not record:
        return ""
    if key == "lead":
        return getattr(record, "lead_id", "") or f"Lead {record.pk}"
    if key == "opportunity":
        return getattr(record, "opportunity_id", "") or f"Opportunity {record.pk}"
    if key == "costing":
        if _is_quick_costing(record):
            return f"QC-{record.pk}"
        return f"COST-{record.pk}"
    if key == "quotation":
        return getattr(record, "quotation_number", "") or f"Quote {record.pk}"
    if key == "invoice":
        return getattr(record, "invoice_number", "") or f"Invoice {record.pk}"
    if key == "production":
        return getattr(record, "purchase_order_number", "") or f"PO-{record.pk}"
    if key == "shipping":
        return f"SHP-{record.pk:05d}" if isinstance(record.pk, int) else f"Shipment {record.pk}"
    return str(record)


def _status_label(record, fallback=""):
    if not record:
        return fallback
    get_display = getattr(record, "get_status_display", None)
    if callable(get_display):
        return get_display()
    get_stage_display = getattr(record, "get_stage_display", None)
    if callable(get_stage_display):
        return get_stage_display()
    return (
        getattr(record, "lead_status", "")
        or getattr(record, "status", "")
        or getattr(record, "stage", "")
        or fallback
    )


def _product_label(lead=None, opportunity=None, costing=None, invoice=None, production_order=None, shipment=None):
    order = production_order or getattr(invoice, "order", None) or getattr(shipment, "order", None)
    if order:
        product = getattr(order, "product", None)
        return (
            getattr(product, "name", "")
            or getattr(order, "style_name", "")
            or getattr(order, "title", "")
            or "Product not set"
        )
    if costing:
        return (
            getattr(costing, "style_name", "")
            or getattr(costing, "style_code", "")
            or getattr(costing, "product_type", "")
            or "Product not set"
        )
    if opportunity:
        return (
            getattr(opportunity, "product_type", "")
            or getattr(opportunity, "product_category", "")
            or "Product not set"
        )
    if lead:
        return (
            getattr(lead, "primary_product_type", "")
            or getattr(lead, "product_interest", "")
            or getattr(lead, "product_category", "")
            or "Product not set"
        )
    return "Product not set"


def _quantity_label(lead=None, opportunity=None, costing=None, invoice=None, production_order=None, shipment=None):
    order = production_order or getattr(invoice, "order", None) or getattr(shipment, "order", None)
    qty = getattr(order, "qty_total", None) if order else None
    if qty:
        return f"{qty} units"
    qty = getattr(costing, "order_quantity", None) if costing else None
    if qty:
        return f"{qty} units"
    qty = getattr(opportunity, "moq_units", None) if opportunity else None
    if qty:
        return f"{qty} units"
    qty = getattr(lead, "order_quantity", None) if lead else None
    return str(qty) if qty else "Quantity not set"


def _due_label(invoice=None, production_order=None, shipment=None, opportunity=None, lead=None):
    if shipment and getattr(shipment, "ship_date", None):
        return f"Ship date {shipment.ship_date:%Y-%m-%d}"
    if production_order and getattr(production_order, "bulk_deadline", None):
        return f"Production due {production_order.bulk_deadline:%Y-%m-%d}"
    if invoice and getattr(invoice, "due_date", None):
        return f"Invoice due {invoice.due_date:%Y-%m-%d}"
    if opportunity and getattr(opportunity, "next_followup", None):
        return f"Follow up {opportunity.next_followup:%Y-%m-%d}"
    followup = getattr(lead, "next_follow_up_date", None) or getattr(lead, "next_followup", None) if lead else None
    if followup:
        return f"Follow up {followup:%Y-%m-%d}"
    return "No date set"


def _summary_status(record_type, links, lifecycle):
    if record_type == "lead":
        return _status_label(links["lead"], "Lead")
    if record_type == "opportunity":
        return _status_label(links["opportunity"], "Opportunity")
    if record_type in {"costing", "quotation"}:
        if links.get("quick_costing") and record_type == "costing":
            return _status_label(links["quick_costing"], "Costing")
        if _is_quick_costing(links.get("quotation")):
            return _status_label(links["quotation"], "Quotation")
        return _status_label(links["costing"], "Costing")
    if record_type == "invoice":
        invoice = links["invoice"]
        if invoice and hasattr(invoice, "payment_status_label"):
            return invoice.payment_status_label
        return _status_label(invoice, "Invoice")
    if record_type == "production":
        return _status_label(links["production_order"], "Production")
    if record_type == "shipping":
        return _status_label(links["shipment"], "Shipping")
    return lifecycle.get_status_display() if lifecycle else "Workflow"


def _summary_money(links, can_view_costing=False):
    invoice = links["invoice"]
    if invoice:
        return _money(getattr(invoice, "currency", ""), getattr(invoice, "total_amount", None))
    opportunity = links["opportunity"]
    opportunity_lines = _opportunity_sales_value_lines(opportunity)
    if opportunity_lines:
        return (
            opportunity_lines.get("cad")
            or opportunity_lines.get("native")
            or opportunity_lines.get("bdt")
            or "Value not set"
        )
    quotation = links["quotation"]
    if can_view_costing and quotation and getattr(quotation, "quotation_number", ""):
        return f"Quote {quotation.quotation_number}"
    return "Value not set"


def _timeline_from_lifecycle(lifecycle, active_key, links=None):
    if not lifecycle:
        return []
    links = links or {}
    workflow_costing = _workflow_costing_record(links)
    rows = []
    for step in lifecycle_timeline_steps(lifecycle, include_amounts=False):
        record = step.get("record")
        url_name = step.get("url_name")
        step_date = step.get("date")
        notes = step.get("notes", "")
        if step.get("key") == "costing" and workflow_costing:
            record = workflow_costing
            url_name = _costing_url_name(workflow_costing)
            step_date = getattr(workflow_costing, "updated_at", None) or getattr(workflow_costing, "created_at", None)
            notes = _workflow_costing_notes(workflow_costing, links)
        if step.get("key") == "quotation" and links.get("quotation"):
            record = links["quotation"]
            url_name = _quotation_url_name(record)
            step_date = getattr(record, "quoted_at", None)
            notes = getattr(record, "quotation_number", "")
            if hasattr(record, "get_quotation_status_display"):
                status_label = record.get_quotation_status_display()
                notes = f"{notes} · {status_label}".strip(" ·")
        url = _safe_url(step.get("url_name"), record) if record else ""
        if step.get("key") in {"costing", "quotation"}:
            url = _safe_url(url_name, record) if record else ""
        is_done = step.get("is_done", False)
        if step.get("key") == "costing":
            is_done = bool(record)
        elif step.get("key") == "quotation":
            is_done = _is_quotation(record)
        rows.append(
            {
                "key": step.get("key", ""),
                "label": step.get("label", ""),
                "date": step_date,
                "is_done": is_done,
                "is_active": step.get("key") == active_key,
                "url": url,
                "record_label": _record_label(step.get("key", ""), record) if record else "",
                "notes": notes,
            }
        )
    return rows


def _fallback_timeline(links, active_key):
    workflow_costing = _workflow_costing_record(links)
    is_completed = getattr(links["shipment"], "status", "") == "delivered"
    stages = [
        ("lead", "Lead", links["lead"], "lead_detail", getattr(links["lead"], "created_date", None), _status_label(links["lead"])),
        (
            "opportunity",
            "Opportunity",
            links["opportunity"],
            "opportunity_detail",
            getattr(links["opportunity"], "created_date", None),
            _status_label(links["opportunity"]),
        ),
        (
            "costing",
            "Costing",
            workflow_costing,
            _costing_url_name(workflow_costing) if workflow_costing else "cost_sheet_detail",
            getattr(workflow_costing, "updated_at", None) or getattr(workflow_costing, "created_at", None),
            _workflow_costing_notes(workflow_costing, links),
        ),
        (
            "quotation",
            "Quotation",
            links["quotation"],
            _quotation_url_name(links["quotation"]) if links["quotation"] else "cost_sheet_client_quotation",
            getattr(links["quotation"], "quoted_at", None),
            getattr(links["quotation"], "quotation_number", ""),
        ),
        (
            "invoice",
            "Invoice",
            links["invoice"],
            "invoice_view",
            getattr(links["invoice"], "issue_date", None),
            getattr(links["invoice"], "payment_status_label", "") if links["invoice"] else "",
        ),
        (
            "production",
            "Production",
            links["production_order"],
            "production_detail",
            getattr(links["production_order"], "created_at", None),
            _status_label(links["production_order"]),
        ),
        (
            "shipping",
            "Shipping",
            links["shipment"],
            "shipment_detail",
            getattr(links["shipment"], "ship_date", None),
            _status_label(links["shipment"]),
        ),
        (
            "completed",
            "Completed",
            links["shipment"] if is_completed else None,
            "shipment_detail",
            getattr(links["shipment"], "delivered_at", None),
            "Delivered" if is_completed else "",
        ),
    ]
    rows = []
    for key, label, record, url_name, step_date, notes in stages:
        is_done = bool(record)
        if key == "quotation":
            is_done = _is_quotation(record)
            if record and hasattr(record, "get_quotation_status_display"):
                status_label = record.get_quotation_status_display()
                notes = f"{getattr(record, 'quotation_number', '')} · {status_label}".strip(" ·")
        rows.append(
            {
                "key": key,
                "label": label,
                "date": step_date,
                "is_done": is_done,
                "is_active": key == active_key,
                "url": _safe_url(url_name, record) if record else "",
                "record_label": _record_label(key, record) if record else "",
                "notes": notes,
            }
        )
    return rows


def build_workflow_visibility_context(
    record_type,
    *,
    user=None,
    lead=None,
    opportunity=None,
    costing=None,
    quotation=None,
    quick_costing=None,
    invoice=None,
    production_order=None,
    shipment=None,
    lifecycle=None,
    relationship_summary=None,
    lifecycle_resolved=False,
):
    if not lifecycle and not lifecycle_resolved:
        lifecycle = find_workflow_lifecycle(
            lead=lead,
            opportunity=opportunity,
            costing=None if _is_quick_costing(costing) else costing,
            quotation=None if _is_quick_costing(quotation) else quotation,
            invoice=invoice,
            production_order=production_order,
            shipment=shipment,
        )

    links = _hydrate_links(
        lifecycle=lifecycle,
        lead=lead,
        opportunity=opportunity,
        costing=costing,
        quotation=quotation,
        quick_costing=quick_costing,
        invoice=invoice,
        production_order=production_order,
        shipment=shipment,
        relationship_summary=relationship_summary,
    )
    can_view_costing = can_view_internal_costing(user)
    workflow_costing = _workflow_costing_record(links)

    customer = (
        getattr(links["invoice"], "customer", None)
        or getattr(links["shipment"], "customer", None)
        or getattr(links["production_order"], "customer", None)
        or getattr(links["costing"], "customer", None)
        or getattr(links["opportunity"], "customer", None)
        or getattr(links["lead"], "customer", None)
    )

    nav_records = [
        ("lead", "Lead", links["lead"], "lead_detail"),
        ("opportunity", "Opportunity", links["opportunity"], "opportunity_detail"),
        ("costing", "Costing", workflow_costing, _costing_url_name(workflow_costing) if workflow_costing else "cost_sheet_detail"),
        ("quotation", "Quotation", links["quotation"], _quotation_url_name(links["quotation"]) if links["quotation"] else "cost_sheet_client_quotation"),
        ("invoice", "Invoice", links["invoice"], "invoice_view"),
        ("production", "Production", links["production_order"], "production_detail"),
        ("shipping", "Shipping", links["shipment"], "shipment_detail"),
    ]

    nav_items = []
    for key, label, record, url_name in nav_records:
        if key in {"costing", "quotation"} and not can_view_costing:
            continue
        if key == "quotation" and not _is_quotation(record):
            continue
        url = _safe_url(url_name, record)
        if not record or not url:
            continue
        nav_items.append(
            {
                "key": key,
                "label": label,
                "record_label": _record_label(key, record),
                "url": url,
                "is_active": record_type == key,
            }
        )

    if lifecycle and lifecycle.pk:
        nav_items.append(
            {
                "key": "lifecycle",
                "label": "Lifecycle",
                "record_label": f"#{lifecycle.pk}",
                "url": _safe_url("order_lifecycle_detail", lifecycle),
                "is_active": record_type == "lifecycle",
            }
        )

    timeline = _timeline_from_lifecycle(lifecycle, record_type, links) or _fallback_timeline(links, record_type)
    if not can_view_costing:
        timeline = [step for step in timeline if step.get("key") not in {"costing", "quotation"}]
    current_owner = (
        getattr(links["lead"], "assigned_to", None)
        or getattr(links["lead"], "owner", "")
        or getattr(links["opportunity"], "assigned_to", None)
    )

    summary = {
        "title": _product_label(
            lead=links["lead"],
            opportunity=links["opportunity"],
            costing=links["costing"],
            invoice=links["invoice"],
            production_order=links["production_order"],
            shipment=links["shipment"],
        ),
        "customer": _customer_label(customer, links["lead"]),
        "quantity": _quantity_label(
            lead=links["lead"],
            opportunity=links["opportunity"],
            costing=links["costing"],
            invoice=links["invoice"],
            production_order=links["production_order"],
            shipment=links["shipment"],
        ),
        "status": _summary_status(record_type, links, lifecycle),
        "value": _summary_money(links, can_view_costing=can_view_costing),
        "value_lines": {} if links["invoice"] else _opportunity_sales_value_lines(links["opportunity"]),
        "value_label": "Invoice value" if links["invoice"] else "Sales value",
        "date": _due_label(
            invoice=links["invoice"],
            production_order=links["production_order"],
            shipment=links["shipment"],
            opportunity=links["opportunity"],
            lead=links["lead"],
        ),
        "owner": _display_name(current_owner) if hasattr(current_owner, "username") else (current_owner or "Unassigned"),
        "stage": record_type.replace("_", " ").title(),
    }

    return {
        "workflow_nav_items": nav_items,
        "workflow_order_summary": summary,
        "workflow_timeline_steps": timeline,
        "workflow_lifecycle": lifecycle,
    }
