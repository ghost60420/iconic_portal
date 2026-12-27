"""GET hydration for the existing Advanced Costing detail page.

Extends the shared display-row and workflow services instead of adding a route
or changing costing formulas. The existing view retains every POST handler.
"""
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, Subquery, Value, When
from django.shortcuts import get_object_or_404

from crm.models import (
    CRMAuditLog, CostingAuditLog, CostingHeader, CostingLineItem, CostingSnapshot,
    FavoriteRecord, Invoice, OpportunityDocument, OrderLifecycle,
    ProductReferenceImage, ProductionOrder, Shipment,
)
from crm.services.collaboration import initial_chatter_annotations
from crm.services.platform_tools import (
    RECORD_CONFIGS, _base_queryset, display_rows, display_rows_subquery,
    remember_permitted_record,
)
from crm.services.product_reference_images import MAX_REFERENCE_IMAGES
from crm.services.workflow_visibility import (
    LIFECYCLE_SELECT_RELATED, attach_workflow_display,
    workflow_display_annotations, workflow_lifecycle_annotations,
    workflow_relationship_annotations,
)


DOCUMENT_PAGE_SIZE = 20


def costing_detail_display(request, pk):
    try:
        page = int(request.GET.get("documents_page", "1"))
    except (TypeError, ValueError):
        raise ValidationError("Choose a valid costing document page.")
    if not 1 <= page <= 10000:
        raise ValidationError("Choose a valid costing document page.")
    start = (page - 1) * DOCUMENT_PAGE_SIZE
    invoice_shipments = Shipment.objects.filter(order_id=OuterRef("order_id")).select_related(
        "order", "order__product", "customer", "opportunity",
    ).order_by("-ship_date", "-created_at", "-id")[:1]
    invoices = Invoice.objects.filter(costing_header_id=OuterRef("pk")).select_related(
        "customer", "order", "order__product", "order__customer",
    ).annotate(_display_order_shipments=display_rows_subquery(invoice_shipments)).order_by("-created_at", "-id")[:1]
    shipments = Shipment.objects.filter(order_id=OuterRef("pk")).select_related(
        "order", "order__product", "customer", "opportunity",
    ).order_by("-ship_date", "-created_at", "-id")[:1]
    production_invoices = Invoice.objects.filter(order_id=OuterRef("pk")).select_related(
        "customer", "order", "order__product", "costing_header",
    ).order_by("-created_at", "-id")[:1]
    orders = ProductionOrder.objects.filter(costing_header_id=OuterRef("pk")).select_related(
        "customer", "product", "lead", "lead__assigned_to", "opportunity", "costing_header",
    ).annotate(
        _workflow_shipment=display_rows_subquery(shipments),
        _workflow_invoice=display_rows_subquery(production_invoices),
    ).order_by("-created_at", "-id")[:1]
    # Preserve _workflow_context's quotation-first, costing-second selection.
    lifecycles = OrderLifecycle.objects.filter(
        Q(quotation_id=OuterRef("pk")) | Q(costing_id=OuterRef("pk")),
    ).select_related(*LIFECYCLE_SELECT_RELATED).annotate(
        _quotation_priority=Case(
            When(quotation_id=OuterRef("pk"), then=Value(1)),
            default=Value(0), output_field=IntegerField(),
        ),
        **workflow_lifecycle_annotations(),
    ).order_by("-_quotation_priority", "-updated_at", "-id")[:1]
    documents = OpportunityDocument.objects.filter(
        opportunity_id=OuterRef("opportunity_id"),
        doc_type__in=["costing_pdf", "costing_excel", "costing_other"],
    ).order_by("-uploaded_at", "-pk")[start:start + DOCUMENT_PAGE_SIZE + 1]
    panels = {
        "lines": CostingLineItem.objects.filter(costing_id=OuterRef("pk")).order_by("category", "sort_order", "id"),
        "documents": documents,
        "audits": CostingAuditLog.objects.filter(costing_id=OuterRef("pk")).select_related("changed_by")[:8],
        "snapshots": CostingSnapshot.objects.filter(costing_id=OuterRef("pk"))[:6],
        "reference_images": ProductReferenceImage.objects.filter(
            Q(opportunity_id=OuterRef("opportunity_id"))
            | Q(lead_id=OuterRef("opportunity__lead_id")),
        ).select_related("uploaded_by", "lead", "opportunity", "production_order").distinct()
        .order_by("slot", "uploaded_at", "id")[:MAX_REFERENCE_IMAGES],
        "timeline": CRMAuditLog.objects.filter(module="quotations", record_id=str(pk))
        .select_related("actor", "actor__employee_profile")[:50],
        "invoice": invoices, "production": orders, "lifecycle": lifecycles,
    }
    config = RECORD_CONFIGS["quotation"]
    costing = get_object_or_404(
        CostingHeader.objects.select_related(
            "opportunity", "opportunity__customer", "opportunity__lead",
            "opportunity__lead__customer", "opportunity__lead__assigned_to",
            "opportunity__assigned_to", "customer", "approved_by", "smv",
        ).annotate(
            **{"_display_" + name: display_rows_subquery(query) for name, query in panels.items()},
            **workflow_relationship_annotations("opportunity_id"),
            **workflow_display_annotations("opportunity_id"),
            **initial_chatter_annotations(request.user, "quotation"),
            _record_allowed=Exists(_base_queryset(config, request.user).filter(pk=OuterRef("pk"))),
            _record_content_type_id=Subquery(ContentType.objects.filter(app_label="crm", model="costingheader").values("pk")[:1]),
            _current_user_favorite=Exists(FavoriteRecord.objects.filter(
                user_id=request.user.pk, content_type__app_label="crm",
                content_type__model="costingheader", object_id=OuterRef("pk"),
            )),
        ), pk=pk,
    )
    if costing._record_allowed:
        remember_permitted_record(request, "quotation", costing, is_favorite=costing._current_user_favorite)
    else:
        # Same Sales quoted_by scope as the original platform descriptor.
        request._crm_record_descriptor = ((request.user.pk, "quotation", str(pk)), None)
    data = {
        name: display_rows(getattr(costing, "_display_" + name), query.model)
        for name, query in panels.items()
    }
    costing._prefetched_objects_cache = {"line_items": data["lines"]}
    costing._display_costing_inputs = True
    costing._workflow_invoice = costing._display_invoice
    attach_workflow_display(costing, costing.opportunity)
    relationship_summary = {
        name: getattr(costing, name)
        for name in ("advanced_count", "quick_count", "has_active_quick", "has_production", "has_shipment")
    }
    costing.opportunity._display_relationship_summary = relationship_summary
    request._crm_record_timeline = ("quotations", str(pk), data["timeline"])
    invoice = next(iter(data["invoice"]), None)
    order = invoice.order if invoice and invoice.order_id else next(iter(data["production"]), None)
    if invoice and order:
        # An invoice may reference an older order, not the opportunity's latest.
        order._workflow_shipment = invoice._display_order_shipments
    data["workflow_records"] = {
        "invoice": invoice, "production_order": order,
        "lifecycle": next(iter(data["lifecycle"]), None),
    }
    data["relationship_summary"] = relationship_summary
    data["documents_more"] = len(data["documents"]) > DOCUMENT_PAGE_SIZE
    data["documents"] = data["documents"][:DOCUMENT_PAGE_SIZE]
    data["documents_page"] = page
    return costing, data


def freeze_disabled_relations(form, costing):
    """Render only the current values of fields the existing form disables.

    POST keeps the original ModelChoice querysets and validation. A disabled
    display field never allowed choosing another opportunity or customer.
    """
    for name in ("opportunity", "customer"):
        if name not in form.fields:
            continue
        field = form.fields[name]
        record = getattr(costing, name)
        field.choices = [("", field.empty_label)] if field.empty_label is not None else []
        if record is not None:
            field.choices = [*field.choices, (record.pk, field.label_from_instance(record))]
