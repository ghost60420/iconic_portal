# crm/views_invoice.py

import io
import json
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from crm.services.financial_references import annotate_financial_reference
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied, ValidationError
from django.contrib.staticfiles import finders
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_date
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from .models import (
    CRMAuditLog,
    CostingAuditLog,
    CostingHeader,
    Customer,
    ExchangeRate,
    FinancialDocument,
    Invoice,
    InvoicePayment,
    InvoiceSettings,
    Opportunity,
    ProductionOrder,
    QuickCosting,
)
from .forms import InvoiceForm, InvoicePaymentForm, InvoiceSettingsForm
from .permissions import can_view_internal_costing, get_access
from .services.costing_currency import CurrencyConversionError, convert_currency, format_finance_money
from .services.costing_workflow import (
    CostingWorkflowError,
    _quick_costing_market_and_currency,
    build_quick_quotation_invoice,
    create_invoice_from_quick_costing,
    create_or_link_production_order_from_invoice,
    get_costing_quote_amounts,
)
from .services.employee_identity import employee_lead_ownership_q
from .services.order_lifecycle import build_lifecycle_profit_breakdown
from .services.product_reference_images import reference_images_for_opportunity, reference_images_for_production
from .services.workflow_visibility import LIFECYCLE_SELECT_RELATED, build_workflow_visibility_context
from .services.historical_dates import (
    INVOICE_REPORTING_DATE_ALIAS,
    apply_invoice_reporting_date_filter,
    can_edit_historical_dates,
    with_invoice_reporting_date,
)
from .services.invoice_state import (
    INVOICE_COST_INPUTS,
    InvoiceStateError,
    can_manage_invoices,
    invoice_price_snapshot,
    approve_invoice as approve_invoice_write,
    capture_protected_state,
    create_draft_invoice,
    save_invoice_details,
    void_invoice as void_invoice_write,
)
from .services.operations_permissions import (
    ROLE_ADMIN,
    ROLE_ACCOUNTS,
    ROLE_CEO,
    ROLE_FINANCE,
    ROLE_SALES,
    ROLE_SALES_MANAGER,
    can_archive_invoices,
    can_release_production,
    has_operations_role,
)
from .services.local_sewing import calculate_local_sewing, is_bangladesh_local_sewing
from .services.payment_reconciliation import (
    PaymentWriteError,
    delete_invoice_payment,
    invoice_payment_side,
    is_accounting_period_closed,
)
from .services.financial_permissions import accessible_financial_sides, can_view_financial_core, scope_by_financial_side, scope_invoices_for_user, can_submit_finance_operation


DEFAULT_INVOICE_TERMS = """For bulk orders, 50% advance confirms the order and 50% is due before shipment.

For samples, 100% payment is required before development begins.

Production starts after payment is cleared.

Any change after approval may affect price and timeline.

Shipping time may vary due to courier, customs, or international delay.

Import duties and local taxes are the buyer's responsibility unless agreed otherwise.

Any issue must be reported within 5 days of receiving goods.

All agreements are governed under the laws of British Columbia, Canada."""

NORTH_AMERICA_INVOICE_TERMS = """Payment terms: sample invoices require 100% payment before development begins. Bulk production invoices require the stated deposit before production starts and the remaining balance before shipment.

Pricing and quotations: prices are valid only for the stated style, quantity, materials, and timeline.

Samples and approval: production begins after sample or artwork approval where applicable.

Production and lead time: lead times begin after payment, approvals, and required materials are complete.

Order changes and cancellation: approved production changes may affect price and timeline. Orders cannot be cancelled after production starts without written agreement.

Quality tolerance: standard apparel production tolerances apply for shade, sizing, trims, and quantity.

Shipping duties and risk: shipping, customs, duties, brokerage, and local taxes are the buyer's responsibility unless agreed in writing.

Intellectual property: the client confirms ownership or authorization to use supplied artwork, logos, and brand assets.

Claims and returns: claims must be submitted within 5 business days of delivery with supporting photos and documentation.

Limitation of liability: liability is limited to the invoiced value of the affected goods.

Governing law: all agreements are governed by the laws of British Columbia, Canada.

Client agreement: payment confirms acceptance of these invoice terms."""

BANGLADESH_INVOICE_TERMS = """Payment is required before work begins according to the stated advance or deposit terms.

Production begins after payment, approvals, and required materials are complete.

Standard apparel production tolerances apply for shade, sizing, trims, and quantity.

Orders cannot be cancelled after production starts without written agreement.

Claims must be submitted within 5 business days of delivery with supporting photos and documentation."""

INVOICE_MARKET_TO_REGION = {
    "north_america": "CA",
    "bangladesh": "BD",
}

INVOICE_REGION_TO_MARKET = {
    "CA": "north_america",
    "BD": "bangladesh",
}

INVOICE_LAYOUT_TITLES = {
    ("north_america", "sample"): "North America Sample Invoice",
    ("north_america", "bulk"): "North America Bulk Production Invoice",
    ("north_america", "sewing_charge"): "North America Bulk Production Invoice",
    ("bangladesh", "sample"): "Bangladesh Sample Invoice",
    ("bangladesh", "bulk"): "Bangladesh Bulk Production Invoice",
    ("bangladesh", "sewing_charge"): "Bangladesh Sewing Charge Invoice",
}


def superuser_only(user):
    return can_manage_invoices(user)


def can_select_invoice_payment(user):
    return can_submit_finance_operation(user, "CUSTOMER_PAYMENT")


def prepare_invoice_list_request(user):
    from crm.services.operations_permissions import prepare_request_permissions
    prepare_request_permissions(user)


def can_create_invoice_from_approved_quotation(user):
    return bool(
        can_manage_invoices(user)
        or has_operations_role(user, ROLE_CEO, ROLE_ADMIN, ROLE_SALES, ROLE_SALES_MANAGER)
    )


def can_view_invoice_from_approved_quotation(user, inv):
    if can_manage_invoices(user):
        return True
    if not can_create_invoice_from_approved_quotation(user):
        return False
    costing = getattr(inv, "costing_header", None)
    if costing and costing.quotation_approved_at and costing.quotation_status in {
        CostingHeader.QUOTATION_STATUS_APPROVED,
        CostingHeader.QUOTATION_STATUS_SENT,
        CostingHeader.QUOTATION_STATUS_ACCEPTED,
    }:
        return True
    quick_costing = getattr(inv, "quick_costing", None)
    if quick_costing and quick_costing.quotation_number and quick_costing.status in {
        QuickCosting.STATUS_APPROVED,
        QuickCosting.STATUS_QUOTED,
        QuickCosting.STATUS_PRODUCTION,
        QuickCosting.STATUS_INVOICED,
    }:
        return True
    return False


def can_manage_invoice_internal_costing(user):
    return can_view_internal_costing(user)


def _local_sewing_order(order_id):
    if not order_id:
        return None
    try:
        order = ProductionOrder.objects.prefetch_related("stages").get(pk=int(order_id))
    except (ProductionOrder.DoesNotExist, TypeError, ValueError):
        return None
    return order if is_bangladesh_local_sewing(order) else None


def _local_sewing_invoice_initial(order):
    summary = calculate_local_sewing(order)
    return {
        "order": order,
        "customer": order.customer,
        "currency": "BDT",
        "invoice_market": "bangladesh",
        "invoice_type": "sewing_charge",
        "subtotal": summary["total_sewing_revenue"],
        "shipping_amount": Decimal("0"),
        "deposit_percentage": _default_deposit_for("bangladesh", "sewing_charge"),
    }


def _apply_local_sewing_invoice_source(inv, order):
    summary = calculate_local_sewing(order)
    inv.order = order
    inv.quick_costing = order.source_quick_costing
    inv.customer = order.customer
    inv.currency = "BDT"
    inv.invoice_market = "bangladesh"
    inv.invoice_region = "BD"
    inv.invoice_type = "sewing_charge"
    inv.subtotal = summary["total_sewing_revenue"]
    inv.shipping_amount = Decimal("0")
    # Invoice.sewing_charge is an internal-cost field and is never a revenue source.
    return inv


def can_manage_invoice_settings(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    try:
        access = get_access(user)
    except Exception:
        return False
    return bool(getattr(access, "can_accounting_ca", False) or getattr(access, "can_accounting_bd", False))


def can_archive_invoice(user):
    return can_archive_invoices(user)


def can_void_or_delete_invoice(user):
    if not user or not user.is_authenticated:
        return False
    return bool(user.is_superuser or has_operations_role(user, ROLE_CEO, ROLE_ADMIN))


def can_delete_invoice_payment(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if has_operations_role(user, ROLE_CEO, ROLE_ADMIN, ROLE_ACCOUNTS, ROLE_FINANCE):
        return True
    return False


def _invoice_archive_scope(queryset, archive_filter="active"):
    if archive_filter == "all":
        return queryset
    return queryset.filter(is_archived=archive_filter == "archived")


def _invoice_payment_archive_scope(queryset, include_archived=False):
    return queryset if include_archived else queryset.filter(invoice__is_archived=False)


def _invoice_settings():
    return InvoiceSettings.active()


def _settings_file_url(settings_obj, field_name: str) -> str:
    if not settings_obj:
        return ""
    image = getattr(settings_obj, field_name, None)
    if not image:
        return ""
    try:
        return image.url
    except Exception:
        return ""


def _settings_file_path(settings_obj, field_name: str) -> str:
    if not settings_obj:
        return ""
    image = getattr(settings_obj, field_name, None)
    if not image:
        return ""
    try:
        return image.path
    except Exception:
        return ""


def _sanitize_invoice_internal_fields(inv: Invoice) -> Invoice:
    inv.sewing_charge = Decimal("0")
    inv.other_internal_cost = Decimal("0")
    inv.internal_cost_note = ""
    inv.internal_sewing_cost_per_piece = None
    inv.fedex_rate_per_kg = None
    inv.additional_shipping_charges = None
    return inv


def _d(v):
    try:
        return Decimal(str(v)) if v is not None else Decimal("0")
    except Exception:
        return Decimal("0")


def _money(v):
    return _d(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _calc_totals(inv: Invoice) -> None:
    subtotal = _d(inv.subtotal)
    shipping = _d(inv.shipping_amount)
    discount = _d(inv.discount_amount)
    tax = _d(inv.tax_amount)

    total = subtotal + shipping + tax - discount
    if total < 0:
        total = Decimal("0")
    inv.total_amount = total


def _latest_cad_to_bdt() -> Decimal:
    row = ExchangeRate.objects.order_by("-updated_at").first()
    return row.cad_to_bdt if row and row.cad_to_bdt else Decimal("0")


def _invoice_total_cad_equivalent(inv: Invoice) -> dict | None:
    currency = (getattr(inv, "currency", "") or "").upper().strip()
    if currency != "BDT":
        return None
    rate = (inv._display_rate or Decimal("0")) if hasattr(inv, "_display_rate") else _latest_cad_to_bdt()
    if rate <= 0:
        return {"available": False, "display": "", "rate": None}
    try:
        cad_amount = convert_currency(
            _d(getattr(inv, "total_amount", Decimal("0"))),
            "BDT",
            "CAD",
            bdt_per_cad=rate,
        )
    except CurrencyConversionError:
        return {"available": False, "display": "", "rate": None}
    return {
        "available": True,
        "display": format_finance_money(cad_amount, "CAD"),
        "rate": rate,
    }


def _invoice_payment_history_context(inv: Invoice, user) -> dict:
    payment_history = inv._display_payment_rows if hasattr(inv, "_display_payment_rows") else list(
        annotate_financial_reference(inv.payments.select_related("production_order", "accounting_entry", "created_by")).order_by("-payment_date", "-id")
    )
    payment_total = sum((_d(payment.amount) for payment in payment_history), Decimal("0"))
    legacy_paid_amount = _d(inv.paid_amount) - payment_total
    if legacy_paid_amount < 0:
        legacy_paid_amount = Decimal("0")
    return {
        "payment_history": payment_history,
        "payment_total": payment_total,
        "legacy_paid_amount": legacy_paid_amount,
        "can_delete_invoice_payments": can_delete_invoice_payment(user),
    }


def _invoice_payment_json_response(request, inv: Invoice, *, message: str, already_removed: bool = False):
    context = _invoice_payment_history_context(inv, request.user)
    currency = getattr(inv, "currency", "") or "CAD"
    pay_key = inv.payment_status_key
    history_html = render_to_string(
        "crm/invoice/partials/payment_history_table.html",
        {
            "invoice": inv,
            "cur": currency,
            **context,
        },
        request=request,
    )
    return JsonResponse(
        {
            "ok": True,
            "already_removed": already_removed,
            "message": message,
            "invoice": {
                "paid_amount": str(_money(inv.paid_amount)),
                "paid_display": format_finance_money(inv.paid_amount, currency),
                "balance": str(_money(inv.balance)),
                "balance_display": format_finance_money(inv.balance, currency),
                "balance_help": "Overpayment needs finance review." if pay_key == "overpaid" else "Remaining unpaid invoice balance.",
                "status_key": pay_key,
                "status_label": inv.payment_status_label,
                "payment_count": len(context["payment_history"]),
                "legacy_paid_display": (
                    format_finance_money(context["legacy_paid_amount"], currency)
                    if context["legacy_paid_amount"]
                    else ""
                ),
            },
            "payment_history_html": history_html,
        }
    )


def _invoice_payment_error_response(request, inv: Invoice, message: str, *, status: int = 400):
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": False, "error": message}, status=status)
    messages.error(request, message)
    return redirect("invoice_view", pk=inv.pk)


def _payment_audit_log_rows(limit: int = 300) -> list[dict]:
    logs = (
        CRMAuditLog.objects.select_related("actor")
        .filter(module="invoice_payment", action_type=CRMAuditLog.ACTION_DELETED)
        .order_by("-created_at", "-id")[:limit]
    )
    rows = []
    for log in logs:
        try:
            payload = json.loads(log.previous_value or "{}")
        except json.JSONDecodeError:
            payload = {}
        currency = payload.get("currency") or ""
        amount = payload.get("original_amount") or "0"
        actor = log.actor
        actor_name = ""
        if actor:
            actor_name = actor.get_full_name() or actor.get_username()
        rows.append(
            {
                "date": payload.get("payment_date") or "",
                "invoice_id": payload.get("invoice_id") or "",
                "invoice_number": payload.get("invoice_number") or "",
                "payment_id": payload.get("deleted_payment_id") or log.record_id,
                "amount": amount,
                "currency": currency,
                "amount_display": format_finance_money(amount, currency),
                "deleted_by": actor_name or payload.get("deleted_by") or "Unknown",
                "reason": log.new_value or payload.get("deletion_reason") or "",
                "deleted_time": log.created_at,
            }
        )
    return rows


def _parse_ar_date(value):
    value = (value or "").strip()
    return parse_date(value) if value else None


def _apply_ar_invoice_filters(invoices, filters):
    invoices = apply_invoice_reporting_date_filter(invoices, filters["date_from"], filters["date_to"])
    if filters.get("historical") == "only":
        invoices = invoices.filter(invoice_date__isnull=False)
    elif filters.get("historical") == "hide":
        invoices = invoices.filter(invoice_date__isnull=True)
    if filters["customer_id"]:
        invoices = invoices.filter(customer_id=filters["customer_id"])
    if filters["currency"]:
        invoices = invoices.filter(currency=filters["currency"])
    if filters["production_linked"]:
        invoices = invoices.filter(order__isnull=False)

    side = filters["side"]
    if side == "BD":
        invoices = invoices.filter(Q(invoice_region="BD") | Q(currency="BDT"))
    elif side == "CA":
        invoices = invoices.filter(
            Q(invoice_region="CA")
            | (Q(invoice_region="") & Q(currency__in=["CAD", "USD"]))
        )

    status = filters["status"]
    today = timezone.localdate()
    if status == "unpaid":
        invoices = invoices.filter(paid_amount__lte=0).exclude(status="cancelled")
    elif status == "overdue":
        invoices = invoices.filter(due_date__lt=today, total_amount__gt=F("paid_amount")).exclude(status="cancelled")
    elif status == "overpaid":
        invoices = invoices.filter(total_amount__gt=0, paid_amount__gt=F("total_amount"))
    elif status in {choice[0] for choice in Invoice.STATUS_CHOICES}:
        invoices = invoices.filter(status=status)

    return invoices


def _apply_ar_payment_filters(payments, filters):
    if filters.get("historical") == "only":
        payments = payments.filter(invoice__invoice_date__isnull=False)
    elif filters.get("historical") == "hide":
        payments = payments.filter(invoice__invoice_date__isnull=True)
    if filters["date_from"]:
        payments = payments.filter(payment_date__gte=filters["date_from"])
    if filters["date_to"]:
        payments = payments.filter(payment_date__lte=filters["date_to"])
    if filters["customer_id"]:
        payments = payments.filter(invoice__customer_id=filters["customer_id"])
    if filters["currency"]:
        payments = payments.filter(currency=filters["currency"])
    if filters["side"]:
        payments = payments.filter(side=filters["side"])
    if filters["production_linked"]:
        payments = payments.filter(production_order__isnull=False)

    status = filters["status"]
    today = timezone.localdate()
    if status == "unpaid":
        payments = payments.none()
    elif status == "overdue":
        payments = payments.filter(
            invoice__due_date__lt=today,
            invoice__total_amount__gt=F("invoice__paid_amount"),
        ).exclude(invoice__status="cancelled")
    elif status == "overpaid":
        payments = payments.filter(
            invoice__total_amount__gt=0,
            invoice__paid_amount__gt=F("invoice__total_amount"),
        )
    elif status in {choice[0] for choice in Invoice.STATUS_CHOICES}:
        payments = payments.filter(invoice__status=status)

    return payments


def _ar_currency_totals(rows, value_func):
    totals = {}
    for row in rows:
        currency = (getattr(row, "currency", "") or "Unknown").upper()
        totals[currency] = totals.get(currency, Decimal("0")) + _d(value_func(row))
    return [
        {"currency": currency, "amount": amount}
        for currency, amount in sorted(totals.items())
        if amount != 0
    ]


def _ar_aging_bucket(days_overdue):
    if days_overdue <= 0:
        return "current"
    if days_overdue <= 30:
        return "1_30"
    if days_overdue <= 60:
        return "31_60"
    if days_overdue <= 90:
        return "61_90"
    return "90_plus"


def _ar_aging_rows(open_invoices, today):
    buckets = {
        "current": {"label": "Current", "invoice_count": 0, "total": Decimal("0"), "currency_map": {}, "tone": "good"},
        "1_30": {"label": "1-30 days", "invoice_count": 0, "total": Decimal("0"), "currency_map": {}, "tone": "warn"},
        "31_60": {"label": "31-60 days", "invoice_count": 0, "total": Decimal("0"), "currency_map": {}, "tone": "bad"},
        "61_90": {"label": "61-90 days", "invoice_count": 0, "total": Decimal("0"), "currency_map": {}, "tone": "bad"},
        "90_plus": {"label": "90+ days", "invoice_count": 0, "total": Decimal("0"), "currency_map": {}, "tone": "bad"},
    }
    order = ["current", "1_30", "31_60", "61_90", "90_plus"]

    for inv in open_invoices:
        balance = _d(inv.balance)
        if balance <= 0:
            continue
        days_overdue = (today - inv.due_date).days if inv.due_date and inv.due_date < today else 0
        bucket = buckets[_ar_aging_bucket(days_overdue)]
        currency = (inv.currency or "Unknown").upper()
        bucket["invoice_count"] += 1
        bucket["total"] += balance
        bucket["currency_map"][currency] = bucket["currency_map"].get(currency, Decimal("0")) + balance

    rows = []
    for key in order:
        row = buckets[key]
        row["currency_totals"] = [
            {"currency": currency, "amount": amount}
            for currency, amount in sorted(row["currency_map"].items())
            if amount != 0
        ]
        rows.append(row)
    return rows


def _next_invoice_number() -> str:
    prefix = "INV"
    latest = Invoice.objects.filter(invoice_number__startswith=prefix).order_by("-invoice_number").first()

    last_num = 0
    if latest and latest.invoice_number:
        raw = latest.invoice_number.replace(prefix, "").strip()
        try:
            last_num = int(raw)
        except Exception:
            last_num = 0

    n = last_num + 1
    cand = f"{prefix}{n:05d}"

    # avoid duplicates
    while Invoice.objects.filter(invoice_number=cand).exists():
        n += 1
        cand = f"{prefix}{n:05d}"

    return cand


def _invoice_market(inv: Invoice) -> str:
    region = (getattr(inv, "invoice_region", "") or "").upper().strip()
    currency = (getattr(inv, "currency", "") or "").upper().strip()
    if region == "BD" or currency == "BDT":
        return "bangladesh"
    if region == "CA":
        return "north_america"

    market = (getattr(inv, "invoice_market", "") or "").strip()
    if market in {"north_america", "bangladesh"}:
        return market

    return "north_america"


def _invoice_region(inv: Invoice) -> str:
    region = (getattr(inv, "invoice_region", "") or "").upper().strip()
    if region in {"CA", "BD"}:
        return region

    market = (getattr(inv, "invoice_market", "") or "").strip()
    if market in INVOICE_MARKET_TO_REGION:
        return INVOICE_MARKET_TO_REGION[market]

    customer = getattr(inv, "customer", None)
    country = (getattr(customer, "country", "") or "").lower().strip() if customer else ""
    if country in {"bd", "bangladesh"} or "bangladesh" in country:
        return "BD"
    if country in {"ca", "canada"} or "canada" in country:
        return "CA"

    return "BD" if (getattr(inv, "currency", "") or "").upper().strip() == "BDT" else "CA"


def _invoice_type(inv: Invoice) -> str:
    invoice_type = (getattr(inv, "invoice_type", "") or "").strip()
    return invoice_type if invoice_type in {"sample", "bulk", "sewing_charge"} else "bulk"


def _invoice_layout_title(inv: Invoice) -> str:
    return INVOICE_LAYOUT_TITLES.get((_invoice_market(inv), _invoice_type(inv)), "Invoice")


def _sync_invoice_market_region(inv: Invoice) -> None:
    market = _invoice_market(inv)
    inv.invoice_market = market
    inv.invoice_region = INVOICE_MARKET_TO_REGION.get(market, "CA")
    invoice_settings = _invoice_settings()
    default_currency_bd = getattr(invoice_settings, "default_currency_bd", "") or "BDT"
    default_currency_na = getattr(invoice_settings, "default_currency_na", "") or "CAD"
    if market == "bangladesh" and not inv.currency:
        inv.currency = default_currency_bd
    elif market == "north_america" and not inv.currency:
        inv.currency = default_currency_na
    if _invoice_type(inv) == "sample" and _d(getattr(inv, "deposit_percentage", None)) <= 0:
        inv.deposit_percentage = getattr(invoice_settings, "default_sample_deposit_percentage", None) or Decimal("100")
    elif market == "bangladesh" and _invoice_type(inv) == "sewing_charge" and _d(getattr(inv, "deposit_percentage", None)) <= 0:
        inv.deposit_percentage = getattr(invoice_settings, "default_bd_sewing_deposit_percentage", None) or Decimal("50")
    elif _d(getattr(inv, "deposit_percentage", None)) <= 0:
        inv.deposit_percentage = getattr(invoice_settings, "default_bulk_deposit_percentage", None) or Decimal("50")


def _invoice_company(region: str) -> dict:
    region = "BD" if region == "BD" else "CA"
    invoice_settings = _invoice_settings()
    return {
        "name": getattr(invoice_settings, "company_name", "") or getattr(settings, "INVOICE_COMPANY_NAME", "Iconic Apparel House Inc."),
        "email": getattr(invoice_settings, "company_email", "") or getattr(settings, "INVOICE_COMPANY_EMAIL", "info@iconicapparelhouse.com"),
        "phone": getattr(invoice_settings, "company_phone", "") or getattr(settings, "INVOICE_COMPANY_PHONE", "604-500-6009"),
        "website": getattr(invoice_settings, "website", "") or getattr(settings, "INVOICE_COMPANY_WEBSITE", "iconicapparelhouse.com"),
        "logo_path": getattr(settings, "INVOICE_LOGO_PATH", "img/image.png"),
        "slogan": getattr(invoice_settings, "slogan", "") or "From Concept to Creation",
        "footer_note": getattr(invoice_settings, "invoice_footer_note", "") or "Iconic Apparel House Inc. Your Trusted Manufacturing Partner for Growth.",
        "authorized_by_name": getattr(invoice_settings, "authorized_by_name", "") or "",
        "authorized_by_title": getattr(invoice_settings, "authorized_by_title", "") or "",
        "office_label": "Bangladesh" if region == "BD" else "Canada",
        "address": getattr(settings, f"INVOICE_ADDRESS_{region}", ""),
        "tax_label": getattr(settings, f"INVOICE_TAX_LABEL_{region}", ""),
        "tax_id": getattr(settings, f"INVOICE_TAX_ID_{region}", ""),
    }


def _invoice_policy_text(inv: Invoice) -> str:
    override = (getattr(inv, "terms_override", "") or "").strip()
    if override:
        return override
    invoice_settings = _invoice_settings()
    if _invoice_market(inv) == "bangladesh":
        return getattr(invoice_settings, "terms_and_conditions_bd", "") or BANGLADESH_INVOICE_TERMS
    return getattr(invoice_settings, "terms_and_conditions_na", "") or NORTH_AMERICA_INVOICE_TERMS


def _invoice_tax_note() -> str:
    invoice_settings = _invoice_settings()
    return getattr(invoice_settings, "default_tax_note", "") or ""


def _invoice_payment_status(inv: Invoice) -> dict:
    key = getattr(inv, "payment_status_key", "unpaid")
    notes = {
        "unpaid": "Payment has not been received yet.",
        "partial": "Partial payment has been received.",
        "paid": "Payment is complete.",
        "overpaid": "Received amount is higher than the invoice total.",
    }
    return {
        "key": key,
        "label": getattr(inv, "payment_status_label", "Unpaid"),
        "note": notes.get(key, "Payment status is being reviewed."),
        "paid": _d(getattr(inv, "paid_amount", Decimal("0"))),
        "balance": _d(getattr(inv, "balance", Decimal("0"))),
    }


def _display_user(user) -> str:
    if not user:
        return ""
    full_name = ""
    try:
        full_name = user.get_full_name()
    except Exception:
        full_name = ""
    return full_name or getattr(user, "username", "") or str(user)


def _invoice_crm_references(inv: Invoice) -> dict:
    order = getattr(inv, "order", None)
    costing = getattr(inv, "costing_header", None)
    quick_costing = getattr(inv, "quick_costing", None)
    opportunity = getattr(inv, "opportunity", None)
    lead = None

    if order:
        opportunity = opportunity or getattr(order, "opportunity", None)
        lead = getattr(order, "lead", None)
    if not opportunity and costing:
        opportunity = getattr(costing, "opportunity", None)
    if not opportunity and quick_costing:
        opportunity = getattr(quick_costing, "opportunity", None)
    if not lead and opportunity:
        lead = getattr(opportunity, "lead", None)

    account_manager = ""
    if lead:
        account_manager = _display_user(getattr(lead, "assigned_to", None)) or getattr(lead, "owner", "") or ""

    return {
        "lead": lead,
        "opportunity": opportunity,
        "production": order,
        "lead_id": getattr(lead, "lead_id", "") or getattr(lead, "pk", "") or "",
        "opportunity_id": getattr(opportunity, "opportunity_id", "") or getattr(opportunity, "pk", "") or "",
        "production_id": getattr(order, "purchase_order_number", "") or getattr(order, "pk", "") or "",
        "account_manager": account_manager or "N/A",
    }


def _invoice_deposit_terms(inv: Invoice) -> dict:
    percentage = _d(getattr(inv, "deposit_percentage", Decimal("0")))
    total = _d(getattr(inv, "total_amount", Decimal("0")))
    deposit_amount = _d(getattr(inv, "deposit_amount", Decimal("0")))
    balance_due = total - deposit_amount
    if balance_due < 0:
        balance_due = Decimal("0")
    return {
        "percentage": percentage,
        "deposit_amount": deposit_amount,
        "balance_due": balance_due.quantize(Decimal("0.01")),
        "deposit_label": "Advance Required" if _invoice_market(inv) == "bangladesh" else "Deposit Required",
        "balance_label": "Remaining Balance" if _invoice_market(inv) == "bangladesh" else "Balance Due Before Shipment",
    }


def _static_if_exists(path: str) -> str:
    path = (path or "").strip()
    if not path:
        return ""
    return path if finders.find(path) else ""


_UNLOADED_INVOICE_SETTINGS = object()


def _invoice_default_deposit_values(invoice_settings=_UNLOADED_INVOICE_SETTINGS) -> dict:
    if invoice_settings is _UNLOADED_INVOICE_SETTINGS:
        invoice_settings = _invoice_settings()
    return {
        "sample": getattr(invoice_settings, "default_sample_deposit_percentage", None) or Decimal("100.00"),
        "bulk": getattr(invoice_settings, "default_bulk_deposit_percentage", None) or Decimal("50.00"),
        "bd_sewing": getattr(invoice_settings, "default_bd_sewing_deposit_percentage", None) or Decimal("50.00"),
    }


def _default_deposit_for(market: str, invoice_type: str, defaults=None) -> Decimal:
    defaults = defaults or _invoice_default_deposit_values()
    if invoice_type == "sample":
        return defaults["sample"]
    if market == "bangladesh" and invoice_type == "sewing_charge":
        return defaults["bd_sewing"]
    return defaults["bulk"]


def _invoice_form_extra_context(defaults=None) -> dict:
    defaults = defaults or _invoice_default_deposit_values()
    return {
        "invoice_default_deposits": {
            "sample": f"{defaults['sample']:.2f}",
            "bulk": f"{defaults['bulk']:.2f}",
            "bd_sewing": f"{defaults['bd_sewing']:.2f}",
        }
    }


def _latest_bdt_per_cad_rate() -> Decimal:
    try:
        row = ExchangeRate.objects.order_by("-updated_at").first()
        rate = _d(getattr(row, "cad_to_bdt", None)) if row else Decimal("0")
        return rate if rate > 1 else Decimal("0")
    except Exception:
        return Decimal("0")


def _opportunity_invoice_amount(opportunity: Opportunity) -> Decimal:
    currency = (getattr(opportunity, "order_currency", "") or "CAD").upper()
    entered = getattr(opportunity, "order_value_usd", None)
    stored = getattr(opportunity, "order_value", None)
    if entered is not None:
        return _d(entered)
    if currency in {"CAD", "BDT"} and stored is not None:
        return _d(stored)
    return Decimal("0")


def _opportunity_invoice_customer(opportunity: Opportunity):
    lead = getattr(opportunity, "lead", None)
    return (
        getattr(opportunity, "customer", None)
        or getattr(lead, "customer", None)
    )


def _opportunity_invoice_market(opportunity: Opportunity, production_order=None) -> str:
    currency = (getattr(opportunity, "order_currency", "") or "").upper()
    lead = getattr(opportunity, "lead", None)
    customer = _opportunity_invoice_customer(opportunity)
    market_values = {
        (getattr(lead, "market", "") or "").upper(),
        (getattr(customer, "market", "") or "").upper(),
        (getattr(customer, "country", "") or "").upper(),
        (getattr(production_order, "factory_location", "") or "").upper(),
    }
    if currency == "BDT" or "BD" in market_values or "BANGLADESH" in market_values:
        return "bangladesh"
    return "north_america"


def _opportunity_invoice_type(opportunity: Opportunity, production_order=None, quick=None) -> str:
    if quick:
        if quick.costing_purpose == QuickCosting.PURPOSE_SAMPLE:
            return "sample"
        if quick.effective_pricing_type == QuickCosting.PRICING_CMT:
            return "sewing_charge"

    order_type = (getattr(production_order, "order_type", "") or "").lower()
    production_type = (getattr(production_order, "production_order_type", "") or "").lower()
    text = " ".join(
        str(value or "").lower()
        for value in (
            getattr(opportunity, "product_type", ""),
            getattr(opportunity, "product_category", ""),
            getattr(opportunity, "notes", ""),
        )
    )
    if production_type == "sampling" or "sample" in text:
        return "sample"
    if order_type == "sewing_charge" or "sewing" in text or "cmt" in text:
        return "sewing_charge"
    return "bulk"


def _opportunity_invoice_existing_qs(opportunity: Opportunity):
    return (
        Invoice.objects.select_related("order", "customer", "opportunity")
        .filter(
            Q(opportunity=opportunity)
            | Q(order__opportunity=opportunity)
            | Q(quick_costing__opportunity=opportunity)
            | Q(costing_header__opportunity=opportunity)
        )
        .distinct()
        .order_by("-issue_date", "-created_at", "-id")
    )


def _build_opportunity_invoice_prefill(opportunity_id, deposit_defaults=None):
    if not opportunity_id:
        return None
    try:
        opportunity = (
            Opportunity.objects.select_related("lead", "customer", "lead__customer")
            .prefetch_related("quick_costings")
            .get(pk=int(opportunity_id))
        )
    except (Opportunity.DoesNotExist, TypeError, ValueError):
        return None

    lead = getattr(opportunity, "lead", None)
    customer = _opportunity_invoice_customer(opportunity)
    production_order = (
        ProductionOrder.objects.select_related("customer", "lead", "opportunity")
        .filter(opportunity=opportunity, is_archived=False)
        .order_by("-updated_at", "-id")
        .first()
    )
    quick_costings = list(opportunity.quick_costings.all())
    quick_costing = quick_costings[0] if quick_costings else None
    currency = (getattr(opportunity, "order_currency", "") or "CAD").upper()
    if currency not in {"CAD", "USD", "BDT"}:
        currency = "CAD"
    amount = _opportunity_invoice_amount(opportunity)
    exchange_rate = _d(getattr(opportunity, "fx_rate_bdt_per_usd", None)) or _latest_bdt_per_cad_rate()
    moq_units = getattr(opportunity, "moq_units", None) or 0
    total_cad = None
    total_bdt = None
    cad_per_piece = None
    bdt_per_piece = None
    conversion_note = "Conversion unavailable"
    try:
        if currency == "BDT":
            total_bdt = amount
            if exchange_rate > 1:
                total_cad = convert_currency(amount, "BDT", "CAD", bdt_per_cad=exchange_rate)
                conversion_note = f"Converted at 1 CAD = {exchange_rate:,.2f} BDT"
        elif currency == "CAD":
            total_cad = amount
            if exchange_rate > 1:
                total_bdt = convert_currency(amount, "CAD", "BDT", bdt_per_cad=exchange_rate)
                conversion_note = f"Converted at 1 CAD = {exchange_rate:,.2f} BDT"
        elif currency == "USD":
            conversion_note = "USD conversion uses existing invoice currency behavior."
    except CurrencyConversionError:
        conversion_note = "Conversion unavailable"
    if total_bdt is not None and moq_units:
        bdt_per_piece = (_d(total_bdt) / Decimal(moq_units)).quantize(Decimal("0.01"))
    if total_cad is not None and moq_units:
        cad_per_piece = (_d(total_cad) / Decimal(moq_units)).quantize(Decimal("0.01"))

    market = _opportunity_invoice_market(opportunity, production_order)
    invoice_type = _opportunity_invoice_type(opportunity, production_order, quick_costing)
    references = [
        f"Opportunity: {opportunity.opportunity_id or opportunity.pk}",
    ]
    if lead:
        references.append(f"Lead: {lead.lead_id or lead.pk}")
    if production_order:
        references.append(f"Production PO: {production_order.purchase_order_number}")
    if getattr(opportunity, "product_type", ""):
        references.append(f"Product type: {opportunity.product_type}")
    if getattr(opportunity, "product_category", ""):
        references.append(f"Product category: {opportunity.product_category}")

    initial = {
        "opportunity": opportunity,
        "customer": customer,
        "order": production_order,
        "currency": currency,
        "invoice_market": market,
        "invoice_type": invoice_type,
        "subtotal": _money(amount),
        "shipping_amount": _money(0),
        "discount_amount": _money(0),
        "tax_amount": _money(0),
        "paid_amount": _money(0),
        "status": "draft",
        "deposit_percentage": _default_deposit_for(market, invoice_type, defaults=deposit_defaults),
        "notes": "\n".join(references),
    }
    existing_invoices = list(_opportunity_invoice_existing_qs(opportunity)[:5])
    context = {
        "opportunity": opportunity,
        "lead": lead,
        "customer": customer,
        "production_order": production_order,
        "existing_invoices": existing_invoices,
        "has_existing_invoices": bool(existing_invoices),
        "source_opportunity_id": opportunity.pk,
        "opportunity_label": opportunity.opportunity_id or f"Opportunity {opportunity.pk}",
        "lead_label": (getattr(lead, "lead_id", "") or f"Lead {lead.pk}") if lead else "Lead unavailable",
        "account_or_brand": (
            getattr(customer, "account_brand", "")
            or getattr(lead, "account_brand", "")
            or "Customer unavailable"
        ),
        "contact_person": (
            getattr(customer, "contact_name", "")
            or getattr(lead, "contact_name", "")
            or "Unavailable"
        ),
        "email": getattr(customer, "email", "") or getattr(lead, "email", "") or "Unavailable",
        "phone": getattr(customer, "phone", "") or getattr(lead, "phone", "") or "Unavailable",
        "product_type": getattr(opportunity, "product_type", "") or "Unavailable",
        "product_category": getattr(opportunity, "product_category", "") or "Unavailable",
        "market": market,
        "currency": currency,
        "order_amount_display": format_finance_money(amount, currency) if amount else "Unavailable",
        "bdt_total_display": format_finance_money(total_bdt, "BDT") if total_bdt is not None else "",
        "cad_total_display": format_finance_money(total_cad, "CAD") if total_cad is not None else "",
        "bdt_per_piece_display": format_finance_money(bdt_per_piece, "BDT") if bdt_per_piece is not None else "",
        "cad_per_piece_display": format_finance_money(cad_per_piece, "CAD") if cad_per_piece is not None else "",
        "conversion_note": conversion_note,
        "invoice_type_label": dict(Invoice.INVOICE_TYPE_CHOICES).get(invoice_type, "Bulk Production"),
        "production_message": (
            f"Production order selected: {production_order.purchase_order_number}"
            if production_order
            else "No production order linked yet. Invoice will be linked to this opportunity."
        ),
    }
    return {"initial": initial, "context": context}


def _quotation_invoice_region(costing):
    currency = (costing.currency or "").upper()
    if currency == "BDT" or getattr(costing, "factory_location", "") == "bd":
        return "BD"
    return "CA"


def _can_access_invoice_source(user, source, region, *, opportunity=None):
    """Apply existing Finance country and Sales ownership rules to invoice sources."""
    if not can_create_invoice_from_approved_quotation(user):
        return False
    if can_manage_invoices(user):
        return region in accessible_financial_sides(user)
    if getattr(source, "salesperson_id", None) == user.pk:
        return True
    opportunity_id = getattr(source, "opportunity_id", None)
    if opportunity_id and opportunity is not None and opportunity.pk == opportunity_id and hasattr(opportunity, "_invoice_source_owned"):
        return opportunity._invoice_source_owned
    return bool(opportunity_id and Opportunity.objects.filter(pk=opportunity_id).filter(
        Q(assigned_to=user) | employee_lead_ownership_q(user, "lead__")
    ).exists())


def _opportunity_invoice_source(opportunity_id):
    """Resolve the existing opportunity entry point without guessing between quotes."""
    opportunity = get_object_or_404(Opportunity, pk=opportunity_id)
    existing = _opportunity_invoice_existing_qs(opportunity).first()
    if existing:
        return {"existing_invoice": existing}
    quick_ids = list(QuickCosting.objects.filter(
        opportunity=opportunity, superseded_by__isnull=True,
        approved_at__isnull=False, quoted_at__isnull=False, quotation_revision_required=False,
        status__in=[QuickCosting.STATUS_APPROVED, QuickCosting.STATUS_QUOTED, QuickCosting.STATUS_PRODUCTION],
    ).exclude(quotation_number="").values_list("pk", flat=True)[:2])
    costing_ids = list(CostingHeader.objects.filter(
        opportunity=opportunity, is_archived=False, status="approved", quotation_approved_at__isnull=False,
        quoted_at__isnull=False, quotation_status__in=[
            CostingHeader.QUOTATION_STATUS_APPROVED, CostingHeader.QUOTATION_STATUS_SENT,
            CostingHeader.QUOTATION_STATUS_ACCEPTED,
        ],
    ).exclude(quotation_number="").values_list("pk", flat=True)[:2])
    if len(quick_ids) + len(costing_ids) > 1:
        return {
            "error": "More than one approved quotation exists. Open the required quotation and select Create Invoice.",
            "redirect": reverse("opportunity_detail", args=[opportunity.pk]),
        }
    if quick_ids:
        return {"quick_quotation_id": quick_ids[0]}
    if costing_ids:
        return {"quotation_id": costing_ids[0]}
    return {}


def _reuse_invoice(request, invoice, locked_side):
    # A source link is not permission to view an invoice in another employee/country scope.
    invoice = get_object_or_404(scope_invoices_for_user(Invoice.objects.all(), request.user), pk=invoice.pk)
    if locked_side and _invoice_region(invoice) != locked_side:
        raise PermissionDenied("This invoice belongs to a different business side.")
    return redirect("invoice_view", pk=invoice.pk)


def _build_quick_quotation_invoice_prefill(quotation_id, user, *, invoice_settings):
    try:
        quote_pk = int(quotation_id)
    except (TypeError, ValueError):
        return {"forbidden": "A valid approved quotation is required before creating this invoice."}
    quick = get_object_or_404(
        QuickCosting.objects.select_related(
            "opportunity", "opportunity__lead", "opportunity__customer",
            "opportunity__lead__customer", "production_order", "production_order__customer",
        ).annotate(_invoice_source_owned=Exists(Opportunity.objects.filter(pk=OuterRef("opportunity_id")).filter(
            Q(assigned_to=user) | employee_lead_ownership_q(user, "lead__")
        ))), pk=quote_pk,
    )
    if quick.opportunity_id:
        quick.opportunity._invoice_source_owned = quick._invoice_source_owned
    market, _currency = _quick_costing_market_and_currency(quick)
    if not _can_access_invoice_source(user, quick, "BD" if market == "bangladesh" else "CA", opportunity=quick.opportunity):
        return {"forbidden": "You do not have access to invoice this quotation."}
    existing = Invoice.objects.filter(quick_costing=quick).order_by("-created_at", "-pk").first()
    if existing:
        return {"existing_invoice": existing}
    # Reuse an existing invoice before calculating a new draft (which may need FX configuration).
    try:
        draft = build_quick_quotation_invoice(quick, invoice_settings=invoice_settings)
    except CostingWorkflowError as exc:
        return {"error": str(exc), "redirect": reverse("quick_costing_client_quotation", args=[quick.pk])}
    if (
        not quick.approved_at or not quick.is_latest_revision or quick.quotation_revision_required
        or quick.status not in {QuickCosting.STATUS_APPROVED, QuickCosting.STATUS_QUOTED, QuickCosting.STATUS_PRODUCTION}
        or not quick.quotation_number or not quick.quoted_at
    ):
        return {"forbidden": "Only the latest approved quick quotation can create an invoice."}
    opportunity, customer = draft.opportunity, draft.customer
    lead = getattr(opportunity, "lead", None)
    initial = {
        name: getattr(draft, name) for name in (
            "order", "customer", "issue_date", "due_date", "currency", "invoice_market", "invoice_type",
            "deposit_percentage", "subtotal", "shipping_amount", "discount_amount", "tax_amount",
            "paid_amount", "status", "notes", "sewing_charge", "other_internal_cost", "internal_cost_note",
        )
    }
    quantity = quick.quantity or 0
    context = {
        "source_title": f"Invoice from Quotation {quick.quotation_number}",
        "source_quick_quotation_id": quick.pk, "quick_quotation": quick,
        "costing_label": f"QC-{quick.pk}",
        "quotation_label": quick.quotation_number, "opportunity": opportunity,
        "source_opportunity_id": opportunity.pk if opportunity else "", "lead": lead, "customer": customer,
        "production_order": draft.order, "existing_invoices": [],
        "customer_address": ", ".join(str(getattr(customer, name, "") or "") for name in ("address_line1", "address_line2", "city", "province", "postal_code", "country") if getattr(customer, name, "")),
        "has_existing_invoices": False, "duplicate_blocked": False,
        "opportunity_label": getattr(opportunity, "opportunity_id", "") or "Unavailable",
        "lead_label": getattr(lead, "lead_id", "") or "Unavailable",
        "account_or_brand": getattr(customer, "account_brand", "") or quick.buyer_name or "Unavailable",
        "contact_person": getattr(customer, "contact_name", "") or getattr(lead, "contact_name", "") or "Unavailable",
        "email": getattr(customer, "email", "") or getattr(lead, "email", "") or "Unavailable",
        "phone": getattr(customer, "phone", "") or getattr(lead, "phone", "") or "Unavailable",
        "product_type": quick.project_name or getattr(opportunity, "product_type", "") or "Unavailable",
        "product_category": getattr(opportunity, "product_category", "") or "Unavailable",
        "quantity": quantity, "currency": draft.currency, "market": draft.invoice_market,
        "unit_price_display": format_finance_money(draft.subtotal / quantity, draft.currency) if quantity else "Unavailable",
        "order_amount_display": format_finance_money(draft.subtotal, draft.currency),
        "invoice_type_label": draft.get_invoice_type_display(),
        "production_message": "Invoice uses the approved quotation. Production release remains a separate authorized action.",
        "conversion_note": "Approved quotation calculations and currency conversion are preserved.",
    }
    if draft.invoice_region == "CA" and draft.currency == "CAD":
        initial.update({name: getattr(draft, name) for name in INVOICE_COST_INPUTS})
    return {"initial": initial, "context": context, "quick_costing": quick, "draft": draft,
            "approved_price": invoice_price_snapshot(draft) if draft.invoice_region == "CA" else None}


def _build_quotation_invoice_prefill(quotation_id, user, deposit_defaults=None):
    if not quotation_id:
        return None
    try:
        quote_pk = int(quotation_id)
    except (TypeError, ValueError):
        return {"forbidden": "A valid approved quotation is required before creating this invoice."}

    costing = get_object_or_404(
        CostingHeader.objects.select_related(
            "smv",
            "opportunity",
            "opportunity__lead",
            "opportunity__customer",
            "opportunity__lead__customer",
            "customer",
        ).annotate(_invoice_source_owned=Exists(Opportunity.objects.filter(pk=OuterRef("opportunity_id")).filter(
            Q(assigned_to=user) | employee_lead_ownership_q(user, "lead__")
        ))),
        pk=quote_pk,
    )
    if costing.opportunity_id:
        costing.opportunity._invoice_source_owned = costing._invoice_source_owned
    if not _can_access_invoice_source(user, costing, _quotation_invoice_region(costing), opportunity=costing.opportunity):
        return {"forbidden": "You do not have access to invoice this quotation."}
    existing = Invoice.objects.filter(costing_header=costing).order_by("-created_at", "-pk").first()
    if existing:
        return {"existing_invoice": existing}
    if costing.quotation_status not in {
        CostingHeader.QUOTATION_STATUS_APPROVED,
        CostingHeader.QUOTATION_STATUS_SENT,
        CostingHeader.QUOTATION_STATUS_ACCEPTED,
    } or not costing.quotation_approved_at:
        return {"forbidden": "CEO approval is required before creating an invoice from this quotation."}
    if not can_create_invoice_from_approved_quotation(user):
        return {"forbidden": "Invoice creation from approved quotations is limited to Sales, Sales Manager, CEO/Admin, or invoice managers."}

    try:
        amounts = get_costing_quote_amounts(costing)
    except CostingWorkflowError as exc:
        return {"error": str(exc), "redirect": reverse("cost_sheet_client_quotation", args=[costing.pk])}

    opportunity = costing.opportunity
    lead = getattr(opportunity, "lead", None) if opportunity else None
    customer = costing.customer or _opportunity_invoice_customer(opportunity)
    currency = (costing.currency or "CAD").upper()
    if currency not in {"CAD", "USD", "BDT"}:
        currency = "CAD"
    region = _quotation_invoice_region(costing)
    market = "bangladesh" if region == "BD" else "north_america"
    invoice_type = "bulk"
    quotation_label = costing.quotation_number or f"COST-{costing.pk}"
    existing_invoices = []

    references = [
        f"Quotation: {quotation_label}",
        f"Costing: COST-{costing.pk}",
    ]
    if opportunity:
        references.append(f"Opportunity: {opportunity.opportunity_id or opportunity.pk}")
    if lead:
        references.append(f"Lead: {lead.lead_id or lead.pk}")
    if costing.style_name:
        references.append(f"Style: {costing.style_name}")
    if costing.style_code:
        references.append(f"Style code: {costing.style_code}")

    initial = {
        "opportunity": opportunity,
        "customer": customer,
        "currency": currency,
        "invoice_market": market,
        "invoice_type": invoice_type,
        "subtotal": _money(amounts["order_total"]),
        "shipping_amount": _money(0),
        "discount_amount": _money(0),
        "tax_amount": _money(0),
        "paid_amount": _money(0),
        "status": "draft",
        "issue_date": timezone.localdate(),
        "due_date": timezone.localdate() + timedelta(days=14),
        "deposit_percentage": _default_deposit_for(market, invoice_type, defaults=deposit_defaults),
        "notes": "\n".join(references),
        "sewing_charge": _money(amounts["labor_total"]),
        "other_internal_cost": _money(amounts["other_cost_total"]),
        "internal_cost_note": f"Auto-filled from CEO-approved quotation {quotation_label}.",
    }
    context = {
        "source_title": f"Invoice from Quotation {quotation_label}",
        "customer_address": ", ".join(str(getattr(customer, name, "") or "") for name in ("address_line1", "address_line2", "city", "province", "postal_code", "country") if getattr(customer, name, "")),
        "source_quotation_id": costing.pk,
        "costing_label": f"COST-{costing.pk}",
        "quotation_label": quotation_label,
        "quantity": costing.order_quantity,
        "unit_price_display": format_finance_money(amounts["unit_price"], currency),
        "quotation": costing,
        "opportunity": opportunity,
        "lead": lead,
        "customer": customer,
        "production_order": None,
        "existing_invoices": existing_invoices,
        "has_existing_invoices": bool(existing_invoices),
        "duplicate_blocked": bool(existing_invoices),
        "source_opportunity_id": opportunity.pk if opportunity else "",
        "opportunity_label": (
            opportunity.opportunity_id or f"Opportunity {opportunity.pk}"
            if opportunity
            else "Opportunity unavailable"
        ),
        "lead_label": (getattr(lead, "lead_id", "") or f"Lead {lead.pk}") if lead else "Lead unavailable",
        "account_or_brand": (
            getattr(customer, "account_brand", "")
            or getattr(lead, "account_brand", "")
            or costing.buyer
            or costing.brand
            or "Customer unavailable"
        ),
        "contact_person": (
            getattr(customer, "contact_name", "")
            or getattr(lead, "contact_name", "")
            or "Unavailable"
        ),
        "email": getattr(customer, "email", "") or getattr(lead, "email", "") or "Unavailable",
        "phone": getattr(customer, "phone", "") or getattr(lead, "phone", "") or "Unavailable",
        "product_type": costing.get_product_type_display() or getattr(opportunity, "product_type", "") or "Unavailable",
        "product_category": getattr(opportunity, "product_category", "") or "Unavailable",
        "market": market,
        "currency": currency,
        "order_amount_display": format_finance_money(amounts["order_total"], currency),
        "bdt_total_display": format_finance_money(amounts["order_total"], "BDT") if currency == "BDT" else "",
        "cad_total_display": format_finance_money(amounts["order_total"], "CAD") if currency == "CAD" else "",
        "bdt_per_piece_display": "",
        "cad_per_piece_display": "",
        "conversion_note": "Quotation currency is preserved. No silent currency conversion is applied.",
        "invoice_type_label": dict(Invoice.INVOICE_TYPE_CHOICES).get(invoice_type, "Bulk Production"),
        "production_message": "Invoice will be linked to this CEO-approved quotation. Production conversion still requires the existing approval workflow.",
    }
    if region == "CA" and currency == "CAD":
        initial["production_quantity"] = costing.order_quantity or None
        if costing.order_quantity and amounts["labor_total"]:
            initial["internal_sewing_cost_per_piece"] = _money(_d(amounts["labor_total"]) / costing.order_quantity)
    approved_price = invoice_price_snapshot(Invoice(currency=currency, subtotal=initial["subtotal"], total_amount=initial["subtotal"])) if region == "CA" else None
    return {"initial": initial, "context": context, "amounts": amounts, "costing": costing, "approved_price": approved_price}


def _lock_quotation_invoice_form(form, source_prefill, *, invoice_manager):
    if not source_prefill:
        return
    for name in ("customer", "order", "currency", "invoice_market", "invoice_type", "subtotal"):
        form.fields[name].disabled = True
    # Keep approved pricing intact for Sales; accounting adjustments keep their existing access.
    if not invoice_manager:
        for name in ("shipping_amount", "discount_amount", "tax_amount"):
            form.fields[name].disabled = True
    if source_prefill["initial"].get("invoice_type") == "sewing_charge":
        form.fields["invoice_type"].choices = Invoice.INVOICE_TYPE_CHOICES


def _scope_opportunity_invoice_form_choices(form, opportunity_prefill):
    if not opportunity_prefill:
        return
    customer = opportunity_prefill.get("customer")
    production_order = opportunity_prefill.get("production_order")
    if "customer" in form.fields:
        if customer:
            form.fields["customer"].choices = [("", "---------"), (customer.pk, str(customer))]
        else:
            form.fields["customer"].choices = [("", "Customer unavailable")]
    if "order" in form.fields:
        if production_order:
            form.fields["order"].choices = [("", "---------"), (production_order.pk, str(production_order))]
        else:
            form.fields["order"].choices = [("", "No production order linked yet")]


def _invoice_payment_info(inv: Invoice) -> dict:
    market = _invoice_market(inv)
    invoice_settings = _invoice_settings()
    if market == "bangladesh":
        return {
            "title": "Bangladesh Payment Information",
            "bank_name": getattr(invoice_settings, "bd_bank_name", "") or getattr(settings, "INVOICE_BD_BANK_NAME", ""),
            "account_name": getattr(invoice_settings, "bd_account_name", "") or getattr(settings, "INVOICE_BD_BANK_ACCOUNT_NAME", ""),
            "account_number": getattr(invoice_settings, "bd_account_number", "") or getattr(settings, "INVOICE_BD_BANK_ACCOUNT_NUMBER", ""),
            "branch": getattr(invoice_settings, "bd_branch", "") or getattr(settings, "INVOICE_BD_BANK_BRANCH", ""),
            "routing_number": getattr(invoice_settings, "bd_routing_number", "") or getattr(settings, "INVOICE_BD_BANK_ROUTING", ""),
            "swift": getattr(invoice_settings, "bd_swift", "") or getattr(settings, "INVOICE_BD_BANK_SWIFT", ""),
            "bkash_number": getattr(invoice_settings, "bkash_number", "") or getattr(settings, "INVOICE_BD_BKASH_NUMBER", ""),
            "nagad_number": getattr(invoice_settings, "nagad_number", "") or getattr(settings, "INVOICE_BD_NAGAD_NUMBER", ""),
            "rocket_number": getattr(invoice_settings, "rocket_number", "") or getattr(settings, "INVOICE_BD_ROCKET_NUMBER", ""),
            "bkash_qr_path": _static_if_exists(getattr(settings, "INVOICE_BD_BKASH_QR_PATH", "")),
            "nagad_qr_path": _static_if_exists(getattr(settings, "INVOICE_BD_NAGAD_QR_PATH", "")),
            "rocket_qr_path": _static_if_exists(getattr(settings, "INVOICE_BD_ROCKET_QR_PATH", "")),
            "bkash_qr_url": _settings_file_url(invoice_settings, "bkash_qr_image"),
            "nagad_qr_url": _settings_file_url(invoice_settings, "nagad_qr_image"),
            "rocket_qr_url": _settings_file_url(invoice_settings, "rocket_qr_image"),
            "bkash_qr_file": _settings_file_path(invoice_settings, "bkash_qr_image"),
            "nagad_qr_file": _settings_file_path(invoice_settings, "nagad_qr_image"),
            "rocket_qr_file": _settings_file_path(invoice_settings, "rocket_qr_image"),
            "payment_terms": getattr(invoice_settings, "bd_payment_terms", "") or "",
            "note": getattr(invoice_settings, "bd_payment_terms", "") or getattr(settings, "INVOICE_BD_PAYMENT_NOTE", ""),
        }

    return {
        "title": "North America Payment Information",
        "etransfer_email": getattr(invoice_settings, "etransfer_email", "") or getattr(settings, "INVOICE_CA_ETRANSFER_EMAIL", "") or "accounts@iconicapparelhouse.com",
        "etransfer_name": getattr(settings, "INVOICE_CA_ETRANSFER_NAME", ""),
        "paypal_id": getattr(invoice_settings, "paypal_email_or_id", "") or getattr(settings, "INVOICE_CA_PAYPAL_EMAIL", "") or getattr(settings, "INVOICE_PAYPAL_EMAIL", "") or "iconicapparelhouse",
        "paypal_qr_path": _static_if_exists(getattr(settings, "INVOICE_CA_PAYPAL_QR_PATH", "")),
        "paypal_qr_url": _settings_file_url(invoice_settings, "paypal_qr_image"),
        "paypal_qr_file": _settings_file_path(invoice_settings, "paypal_qr_image"),
        "bank_name": getattr(invoice_settings, "canada_bank_name", "") or getattr(settings, "INVOICE_CA_BANK_NAME", ""),
        "account_name": getattr(invoice_settings, "canada_account_name", "") or getattr(settings, "INVOICE_CA_BANK_ACCOUNT_NAME", ""),
        "account_number": getattr(invoice_settings, "canada_account_number", "") or getattr(settings, "INVOICE_CA_BANK_ACCOUNT_NUMBER", ""),
        "institution": getattr(invoice_settings, "canada_institution_number", "") or getattr(settings, "INVOICE_CA_BANK_INSTITUTION", ""),
        "transit": getattr(invoice_settings, "canada_transit_number", "") or getattr(settings, "INVOICE_CA_BANK_TRANSIT", ""),
        "swift": getattr(settings, "INVOICE_CA_BANK_SWIFT", ""),
        "wire_note": getattr(invoice_settings, "canada_wire_note", "") or "",
        "payment_terms": getattr(invoice_settings, "canada_payment_terms", "") or "",
        "note": getattr(invoice_settings, "canada_wire_note", "") or getattr(settings, "INVOICE_CA_PAYMENT_NOTE", ""),
    }


def _invoice_sewing_charge_line_items(inv: Invoice, qty: Decimal, sewing_total: Decimal) -> list[dict]:
    order = getattr(inv, "order", None)
    quick_costing = getattr(inv, "quick_costing", None)
    if qty <= 0 and quick_costing:
        qty = _d(getattr(quick_costing, "quantity", Decimal("0")))

    def _line_label(line):
        label = (getattr(line, "style_name", "") or "").strip()
        color = (getattr(line, "color_info", "") or "").strip()
        if label and color:
            return f"{label} - {color}"
        return label or color or "Sewing Charge"

    def _row(description, row_qty, row_rate, row_amount, *, quantity_unavailable=False, style_count=1):
        row_qty = _d(row_qty)
        row_rate = _d(row_rate)
        row_amount = _d(row_amount)
        return {
            "description": description or "Sewing Charge",
            "qty": row_qty,
            "rate": row_rate,
            "amount": row_amount,
            "has_qty": row_qty > 0 and not quantity_unavailable,
            "has_rate": row_rate > 0 and not quantity_unavailable,
            "has_amount": row_amount > 0,
            "is_detail": False,
            "is_sewing_charge": True,
            "quantity_unavailable": quantity_unavailable,
            "style_count": max(int(style_count or 1), 1),
        }

    if order and hasattr(order, "lines"):
        try:
            production_lines = list(order.lines.all().order_by("line_no", "id"))
        except Exception:
            production_lines = []
        if production_lines:
            line_quantities = []
            for line in production_lines:
                line_qty = _d(getattr(line, "quantity", None))
                line_quantities.append((_line_label(line), line_qty if line_qty > 0 else None))

            if all(line_qty is not None for _, line_qty in line_quantities):
                total_line_qty = sum((line_qty for _, line_qty in line_quantities), Decimal("0"))
                if total_line_qty > 0:
                    rate = (sewing_total / total_line_qty).quantize(Decimal("0.01")) if sewing_total > 0 else Decimal("0")
                    rows = []
                    allocated_total = Decimal("0")
                    for index, (style_name, line_qty) in enumerate(line_quantities, start=1):
                        is_last = index == len(line_quantities)
                        row_amount = (rate * line_qty).quantize(Decimal("0.01")) if sewing_total > 0 else Decimal("0")
                        if is_last and sewing_total > 0:
                            row_amount = sewing_total - allocated_total
                        rows.append(_row(style_name, line_qty, rate, row_amount))
                        allocated_total += row_amount
                    return rows

            description = "Consolidated Sewing Charge"
            if len(production_lines) > 1:
                description += " (style quantities unavailable)"
            consolidated_rate = (sewing_total / qty).quantize(Decimal("0.01")) if qty > 0 and sewing_total > 0 else Decimal("0")
            return [
                _row(
                    description,
                    qty,
                    consolidated_rate,
                    sewing_total,
                    quantity_unavailable=qty <= 0,
                    style_count=len(production_lines),
                )
            ]

    if order:
        description = (
            getattr(order, "style_name", "")
            or getattr(order, "title", "")
            or getattr(order, "purchase_order_number", "")
            or "Sewing Charge"
        ).strip()
        rate = (sewing_total / qty).quantize(Decimal("0.01")) if qty > 0 and sewing_total > 0 else Decimal("0")
        return [_row(description, qty, rate, sewing_total, quantity_unavailable=qty <= 0)]

    if quick_costing:
        description = (
            getattr(quick_costing, "project_name", "")
            or getattr(quick_costing, "product_type", "")
            or "Sewing Charge"
        ).strip()
        rate = (sewing_total / qty).quantize(Decimal("0.01")) if qty > 0 and sewing_total > 0 else Decimal("0")
        return [_row(description, qty, rate, sewing_total, quantity_unavailable=qty <= 0)]

    return [_row("Sewing Charge", qty, Decimal("0"), sewing_total, quantity_unavailable=True)]


def _invoice_line_items(inv: Invoice) -> list[dict]:
    order = getattr(inv, "order", None)
    quick_costing = getattr(inv, "quick_costing", None)
    subtotal = _d(getattr(inv, "subtotal", Decimal("0")))
    if order:
        qty = _d(getattr(order, "qty_total", Decimal("0")))
    elif quick_costing:
        qty = _d(getattr(quick_costing, "quantity", Decimal("0")))
    else:
        qty = Decimal("0")
    rate = Decimal("0")

    if _invoice_market(inv) == "bangladesh" and _invoice_type(inv) == "sewing_charge":
        sewing_total = subtotal if subtotal > 0 else _d(getattr(inv, "sewing_charge", Decimal("0")))
        return _invoice_sewing_charge_line_items(inv, qty, sewing_total)

    if qty > 0 and subtotal > 0:
        rate = (subtotal / qty).quantize(Decimal("0.01"))

    invoice_type = _invoice_type(inv)
    if invoice_type == "sample":
        description = "Sample Development"
    elif _invoice_market(inv) == "bangladesh":
        description = "Bangladesh Bulk Production"
    else:
        description = "Bulk Production"
    detail_parts = []
    if quick_costing and not order:
        description = (
            getattr(quick_costing, "project_name", "")
            or getattr(quick_costing, "get_product_type_display", lambda: "")()
            or description
        )
        if getattr(quick_costing, "buyer_name", ""):
            detail_parts.append(f"Buyer: {quick_costing.buyer_name}")
        if getattr(quick_costing, "quotation_number", ""):
            detail_parts.append(f"Quotation: {quick_costing.quotation_number}")
        if getattr(quick_costing, "costing_purpose", ""):
            detail_parts.append(f"Purpose: {quick_costing.purpose_label}")
    if order:
        description = getattr(order, "title", "") or getattr(order, "style_name", "") or getattr(order, "purchase_order_number", "") or description
        if getattr(order, "style_name", ""):
            detail_parts.append(f"Style: {order.style_name}")
        if getattr(order, "color_info", ""):
            detail_parts.append(f"Color: {order.color_info}")
        if getattr(order, "purchase_order_number", ""):
            detail_parts.append(f"Purchase Order Number: {order.purchase_order_number}")

    rows = [
        {
            "description": description,
            "qty": qty,
            "rate": rate,
            "amount": subtotal,
            "has_qty": qty > 0,
            "has_rate": rate > 0,
            "has_amount": subtotal > 0,
            "is_detail": False,
            "is_sewing_charge": False,
        }
    ]
    if detail_parts:
        rows.append(
            {
                "description": " | ".join(detail_parts),
                "qty": Decimal("0"),
                "rate": Decimal("0"),
                "amount": Decimal("0"),
                "has_qty": False,
                "has_rate": False,
                "has_amount": False,
                "is_detail": True,
            }
        )
    return rows


def _invoice_sewing_summary(line_items: list[dict]) -> dict:
    style_rows = [item for item in line_items if item.get("is_sewing_charge") and not item.get("is_detail")]
    total_quantity = sum((_d(item.get("qty")) for item in style_rows), Decimal("0"))
    grand_total = sum((_d(item.get("amount")) for item in style_rows), Decimal("0"))
    quantity_unavailable = any(item.get("quantity_unavailable") for item in style_rows)
    style_count = sum((int(item.get("style_count") or 1) for item in style_rows), 0)
    return {
        "style_count": style_count or len(style_rows),
        "total_quantity": total_quantity,
        "grand_total": grand_total,
        "quantity_unavailable": quantity_unavailable,
    }


def _invoice_client_context(inv: Invoice, user=None) -> dict:
    market = _invoice_market(inv)
    invoice_type = _invoice_type(inv)
    region = _invoice_region(inv)
    line_items = _invoice_line_items(inv)
    is_bd_sewing_charge_invoice = market == "bangladesh" and invoice_type == "sewing_charge"
    reference_images = _invoice_reference_images(inv)
    inv = _sanitize_invoice_internal_fields(inv)
    return {
        "invoice": inv,
        "company": _invoice_company(region),
        "line_items": line_items,
        "reference_images": reference_images,
        "primary_reference_image": reference_images[0] if reference_images else None,
        "sewing_summary": _invoice_sewing_summary(line_items) if is_bd_sewing_charge_invoice else None,
        "payment_status": _invoice_payment_status(inv),
        "policy_text": _invoice_policy_text(inv),
        "tax_note": _invoice_tax_note(),
        "can_approve_invoice": can_manage_invoices(user),
        "invoice_market": market,
        "invoice_market_label": dict(Invoice.INVOICE_MARKET_CHOICES).get(market, "North America"),
        "invoice_type": invoice_type,
        "invoice_type_label": dict(Invoice.INVOICE_TYPE_CHOICES).get(invoice_type, "Bulk Production"),
        "invoice_layout_title": _invoice_layout_title(inv),
        "crm_refs": _invoice_crm_references(inv),
        "deposit_terms": _invoice_deposit_terms(inv),
        "payment_info": _invoice_payment_info(inv),
        "is_sample_invoice": invoice_type == "sample",
        "is_bulk_invoice": invoice_type == "bulk",
        "is_bd_sewing_charge_invoice": is_bd_sewing_charge_invoice,
    }


def _invoice_reference_images(inv: Invoice):
    order = getattr(inv, "order", None)
    if order:
        images = list(reference_images_for_production(order))
        if images:
            return images

    opportunity = getattr(inv, "opportunity", None)
    if not opportunity and getattr(inv, "quick_costing", None):
        opportunity = getattr(inv.quick_costing, "opportunity", None)
    if not opportunity and getattr(inv, "costing_header", None):
        opportunity = getattr(inv.costing_header, "opportunity", None)
    if not opportunity and order:
        opportunity = getattr(order, "opportunity", None)

    if opportunity:
        # The production lookup already covered this exact opportunity/lead set.
        # Reuse its empty result instead of repeating the same display-only query.
        if order and order.opportunity_id == opportunity.pk and (
            not opportunity.lead_id or order.lead_id == opportunity.lead_id
        ):
            return []
        return list(reference_images_for_opportunity(opportunity))
    return []


def _invoice_client_template(inv: Invoice) -> str:
    return "crm/invoice/invoice_bd.html" if _invoice_market(inv) == "bangladesh" else "crm/invoice/invoice_ca.html"


@login_required
@user_passes_test(can_manage_invoice_settings)
def invoice_settings(request):
    settings_obj = _invoice_settings() or InvoiceSettings(is_active=True)
    if request.method == "POST":
        form = InvoiceSettingsForm(request.POST, request.FILES, instance=settings_obj)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.updated_by = request.user
            if not obj.pk:
                obj.is_active = True
            obj.save()
            messages.success(request, "Invoice settings saved.")
            return redirect("invoice_settings")
    else:
        form = InvoiceSettingsForm(instance=settings_obj)

    return render(
        request,
        "crm/invoice/invoice_settings.html",
        {
            "form": form,
            "settings_obj": settings_obj if settings_obj.pk else None,
        },
    )


def _preview_invoice(preview_type: str) -> Invoice:
    today = timezone.localdate()
    invoice_settings = _invoice_settings()
    currency_na = getattr(invoice_settings, "default_currency_na", "") or "CAD"
    currency_bd = getattr(invoice_settings, "default_currency_bd", "") or "BDT"
    mapping = {
        "north-america": ("north_america", "bulk", currency_na, Decimal("12500.00"), Decimal("450.00"), "North America Bulk Preview"),
        "bangladesh": ("bangladesh", "bulk", currency_bd, Decimal("960000.00"), Decimal("0.00"), "Bangladesh Bulk Preview"),
        "sewing-charge": ("bangladesh", "sewing_charge", currency_bd, Decimal("180000.00"), Decimal("0.00"), "Bangladesh Sewing Charge Preview"),
    }
    market, invoice_type, currency, subtotal, shipping, title = mapping.get(preview_type, mapping["north-america"])
    inv = Invoice(
        invoice_number=f"PREVIEW-{preview_type.upper()}",
        issue_date=today,
        due_date=today + timedelta(days=7),
        invoice_market=market,
        invoice_region=INVOICE_MARKET_TO_REGION.get(market, "CA"),
        invoice_type=invoice_type,
        currency=currency,
        subtotal=subtotal,
        shipping_amount=shipping,
        discount_amount=Decimal("0.00"),
        tax_amount=Decimal("0.00"),
        total_amount=subtotal + shipping,
        paid_amount=Decimal("0.00"),
        deposit_percentage=_default_deposit_for(market, invoice_type),
        status="sent",
    )
    inv.customer = Customer(
        account_brand="Preview Client",
        contact_name="Preview Buyer",
        email="buyer@example.com",
        country="Canada" if market == "north_america" else "Bangladesh",
    )
    if invoice_type == "sewing_charge":
        inv.sewing_charge = subtotal
    inv.preview_title = title
    return inv


@login_required
@user_passes_test(can_manage_invoice_settings)
def invoice_settings_preview(request, preview_type):
    inv = _preview_invoice(preview_type)
    context = _invoice_client_context(inv, request.user)
    context["is_preview"] = True
    context["preview_title"] = getattr(inv, "preview_title", "Invoice Preview")
    return render(request, _invoice_client_template(inv), context)


@login_required
@user_passes_test(superuser_only)
def accounts_receivable_dashboard(request):
    if settings.FINANCIAL_CORE_REPORTING_ACTIVE and can_view_financial_core(request.user):
        return redirect("financial_core_ar_aging")
    can_include_archived = can_archive_invoice(request.user)
    filters = {
        "date_from": _parse_ar_date(request.GET.get("date_from")),
        "date_to": _parse_ar_date(request.GET.get("date_to")),
        "customer_id": (request.GET.get("customer") or "").strip(),
        "status": (request.GET.get("status") or "").strip(),
        "currency": (request.GET.get("currency") or "").strip().upper(),
        "side": (request.GET.get("side") or "").strip().upper(),
        "production_linked": (request.GET.get("production_linked") or "") == "1",
        "historical": (request.GET.get("historical") or "").strip().lower(),
        "include_archived": can_include_archived and (request.GET.get("include_archived") or "") == "1",
    }
    filter_values = {
        "date_from": filters["date_from"].isoformat() if filters["date_from"] else "",
        "date_to": filters["date_to"].isoformat() if filters["date_to"] else "",
        "customer": filters["customer_id"],
        "status": filters["status"],
        "currency": filters["currency"],
        "side": filters["side"],
        "production_linked": filters["production_linked"],
        "historical": filters["historical"],
        "include_archived": filters["include_archived"],
        "can_include_archived": can_include_archived,
    }

    invoices_qs = _invoice_archive_scope(
        Invoice.objects.select_related("order", "customer"),
        "all" if filters["include_archived"] else "active",
    )
    invoices_qs = _apply_ar_invoice_filters(invoices_qs, filters)
    invoice_rows = list(invoices_qs.order_by("due_date", f"-{INVOICE_REPORTING_DATE_ALIAS}", "-created_at"))

    payments_qs = InvoicePayment.objects.select_related(
        "invoice",
        "invoice__customer",
        "production_order",
        "accounting_entry",
    )
    payments_qs = _invoice_payment_archive_scope(payments_qs, filters["include_archived"])
    payments_qs = _apply_ar_payment_filters(payments_qs, filters)
    payment_rows = list(payments_qs.order_by("-payment_date", "-id"))

    today = timezone.localdate()
    open_invoices = [inv for inv in invoice_rows if _d(inv.balance) > 0 and inv.status != "cancelled"]
    overdue_invoices = [inv for inv in open_invoices if inv.due_date and inv.due_date < today]
    partial_invoices = [inv for inv in invoice_rows if inv.payment_status_key == "partial"]
    paid_invoices = [inv for inv in invoice_rows if inv.payment_status_key == "paid"]

    total_invoiced = sum((_d(inv.total_amount) for inv in invoice_rows), Decimal("0"))
    total_received = sum((_d(inv.paid_amount) for inv in invoice_rows), Decimal("0"))
    total_balance_due = sum((_d(inv.balance) for inv in open_invoices), Decimal("0"))
    visible_payment_total = sum((_d(payment.amount) for payment in payment_rows), Decimal("0"))

    invoiced_by_currency = _ar_currency_totals(invoice_rows, lambda inv: inv.total_amount)
    received_by_currency = _ar_currency_totals(invoice_rows, lambda inv: inv.paid_amount)
    balance_by_currency = _ar_currency_totals(open_invoices, lambda inv: inv.balance)
    payment_history_by_currency = _ar_currency_totals(payment_rows, lambda payment: payment.amount)

    outstanding_rows = []
    for inv in open_invoices[:75]:
        outstanding_rows.append(
            {
                "invoice": inv,
                "balance": _d(inv.balance),
                "is_overdue": bool(inv.due_date and inv.due_date < today),
                "days_overdue": (today - inv.due_date).days if inv.due_date and inv.due_date < today else 0,
            }
        )

    bd_payment_rows = [
        payment
        for payment in payment_rows
        if payment.side == "BD" and payment.production_order_id
    ]
    bd_production_received_total = sum((_d(payment.amount_bdt) for payment in bd_payment_rows), Decimal("0"))
    bd_receipts_by_order = {}
    for payment in bd_payment_rows:
        order = payment.production_order
        key = payment.production_order_id
        if key not in bd_receipts_by_order:
            bd_receipts_by_order[key] = {
                "order": order,
                "received_bdt": Decimal("0"),
                "received_original": Decimal("0"),
                "payments": 0,
            }
        bd_receipts_by_order[key]["received_bdt"] += _d(payment.amount_bdt)
        bd_receipts_by_order[key]["received_original"] += _d(payment.amount)
        bd_receipts_by_order[key]["payments"] += 1
    bd_receipt_rows = sorted(
        bd_receipts_by_order.values(),
        key=lambda row: row["received_bdt"],
        reverse=True,
    )[:20]

    customer_balances = {}
    for inv in open_invoices:
        customer = inv.customer
        name = customer.account_brand or customer.contact_name if customer else "No customer"
        key = (customer.pk if customer else 0, name, inv.currency or "Unknown")
        if key not in customer_balances:
            customer_balances[key] = {
                "customer": customer,
                "name": name,
                "currency": inv.currency or "Unknown",
                "invoice_count": 0,
                "overdue_count": 0,
                "invoiced": Decimal("0"),
                "received": Decimal("0"),
                "balance": Decimal("0"),
            }
        row = customer_balances[key]
        row["invoice_count"] += 1
        row["overdue_count"] += 1 if inv.due_date and inv.due_date < today else 0
        row["invoiced"] += _d(inv.total_amount)
        row["received"] += _d(inv.paid_amount)
        row["balance"] += _d(inv.balance)
    customer_balance_rows = sorted(
        customer_balances.values(),
        key=lambda row: row["balance"],
        reverse=True,
    )[:25]

    monthly_map = {}
    for payment in payment_rows:
        if not payment.payment_date:
            continue
        key = payment.payment_date.strftime("%Y-%m")
        if key not in monthly_map:
            monthly_map[key] = {
                "key": key,
                "label": payment.payment_date.strftime("%b %Y"),
                "received": Decimal("0"),
                "received_bdt": Decimal("0"),
                "payments": 0,
                "currency_map": {},
            }
        monthly_map[key]["received"] += _d(payment.amount)
        monthly_map[key]["received_bdt"] += _d(payment.amount_bdt)
        monthly_map[key]["payments"] += 1
        currency = (payment.currency or "Unknown").upper()
        monthly_map[key]["currency_map"][currency] = (
            monthly_map[key]["currency_map"].get(currency, Decimal("0")) + _d(payment.amount)
        )
    monthly_rows = [monthly_map[key] for key in sorted(monthly_map.keys())]
    max_monthly = max([row["payments"] for row in monthly_rows] or [0])
    for row in monthly_rows:
        row["currency_totals"] = [
            {"currency": currency, "amount": amount}
            for currency, amount in sorted(row["currency_map"].items())
            if amount != 0
        ]
        row["bar_percent"] = int((row["payments"] / max_monthly) * 100) if max_monthly > 0 else 0

    customers = Customer.objects.filter(invoice__isnull=False).distinct().order_by("account_brand", "contact_name")

    return render(
        request,
        "crm/invoice/accounts_receivable_dashboard.html",
        {
            "filter_values": filter_values,
            "customers": customers,
            "status_options": [
                ("", "All statuses"),
                ("unpaid", "Unpaid"),
                ("partial", "Partially paid"),
                ("paid", "Paid"),
                ("overdue", "Overdue"),
                ("overpaid", "Overpaid"),
                ("draft", "Draft"),
                ("sent", "Sent"),
                ("cancelled", "Cancelled"),
            ],
            "currency_options": ["USD", "CAD", "BDT"],
            "side_options": [("", "All sides"), ("CA", "Canada"), ("BD", "Bangladesh")],
            "total_invoiced": total_invoiced,
            "total_received": total_received,
            "total_balance_due": total_balance_due,
            "visible_payment_total": visible_payment_total,
            "invoiced_by_currency": invoiced_by_currency,
            "received_by_currency": received_by_currency,
            "balance_by_currency": balance_by_currency,
            "payment_history_by_currency": payment_history_by_currency,
            "overdue_count": len(overdue_invoices),
            "partial_count": len(partial_invoices),
            "paid_count": len(paid_invoices),
            "invoice_count": len(invoice_rows),
            "payment_count": len(payment_rows),
            "bd_production_received_total": bd_production_received_total,
            "aging_rows": _ar_aging_rows(open_invoices, today),
            "outstanding_rows": outstanding_rows,
            "payment_rows": payment_rows[:75],
            "bd_receipt_rows": bd_receipt_rows,
            "customer_balance_rows": customer_balance_rows,
            "monthly_rows": monthly_rows[-12:],
        },
    )


@login_required
@user_passes_test(lambda user: superuser_only(user) or can_select_invoice_payment(user))
def invoice_list(request):
    payment_selection = not can_manage_invoices(request.user)
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    currency = (request.GET.get("currency") or "").strip()
    customer_id = (request.GET.get("customer") or "").strip()
    paid_filter = (request.GET.get("paid") or "").strip()
    historical_filter = (request.GET.get("historical") or "").strip().lower()
    archive_filter = (request.GET.get("archive") or "active").strip().lower()
    side = (request.GET.get("side") or "").strip().upper()
    if side and (side not in {"CA", "BD"} or side not in accessible_financial_sides(request.user)):
        raise PermissionDenied("You do not have access to this business side.")
    can_archive = can_archive_invoice(request.user)
    if archive_filter not in {"active", "archived", "all"}:
        archive_filter = "active"
    if archive_filter != "active" and not can_archive:
        return HttpResponse("Archived invoices are restricted to CEO, Admin, and Accounts Manager users.", status=403)
    date_from = parse_date((request.GET.get("date_from") or "").strip())
    date_to = parse_date((request.GET.get("date_to") or "").strip())

    invoices = _invoice_archive_scope(Invoice.objects.select_related("order", "customer"), archive_filter)
    if payment_selection:
        invoices = scope_invoices_for_user(invoices, request.user)
    if side == "CA":
        invoices = invoices.filter(Q(invoice_region="CA") | Q(invoice_region="", currency__in=("CAD", "USD")))
    elif side == "BD":
        invoices = invoices.filter(Q(invoice_region="BD") | Q(invoice_region="", currency="BDT"))

    if q:
        invoices = invoices.filter(
            Q(invoice_number__icontains=q)
            | ProductionOrder.identifier_search_query(q, "order__order_code")
            | Q(order__title__icontains=q)
            | Q(customer__account_brand__icontains=q)
            | Q(customer__contact_name__icontains=q)
            | Q(customer__email__icontains=q)
        )

    if status:
        invoices = invoices.filter(status=status)

    if currency:
        invoices = invoices.filter(currency=currency)

    if customer_id:
        invoices = invoices.filter(customer_id=customer_id)

    invoices = apply_invoice_reporting_date_filter(invoices, date_from, date_to)
    if historical_filter == "only":
        invoices = invoices.filter(invoice_date__isnull=False)
    elif historical_filter == "hide":
        invoices = invoices.filter(invoice_date__isnull=True)

    if paid_filter == "paid":
        invoices = invoices.filter(status="paid")
    elif paid_filter == "unpaid":
        invoices = invoices.exclude(status="paid")

    invoices = invoices.order_by(f"-{INVOICE_REPORTING_DATE_ALIAS}", "-created_at")
    if payment_selection:
        # Reuse the existing table, without global totals or customer selectors.
        # Fetch one look-ahead row instead of an unbounded list or COUNT query.
        try:
            page_number = min(1000000, max(1, int(request.GET.get("page", "1"))))
        except (TypeError, ValueError):
            page_number = 1
        offset = (page_number - 1) * 50
        rows = list(invoices[offset:offset + 51])
        page_query = request.GET.copy()
        page_query.pop("page", None)
        return render(request, "crm/invoice/invoice_list.html", {
            "invoices": rows[:50], "invoice_payment_selection": True,
            "can_add_invoice": False, "can_record_invoice_payment": True,
            "q": q, "status": status, "currency": currency, "customer": customer_id,
            "paid": paid_filter, "historical_filter": historical_filter,
            "archive_filter": archive_filter, "side": side,
            "date_from": date_from, "date_to": date_to,
            "currency_options": [choice[0] for choice in Invoice._meta.get_field("currency").choices],
            "payment_previous_page": page_number - 1 if page_number > 1 else None,
            "payment_next_page": page_number + 1 if len(rows) > 50 else None,
            "payment_page_query": page_query.urlencode(),
        })
    invoice_rows = list(invoices)
    total_amount = sum((_d(inv.total_amount) for inv in invoice_rows), Decimal("0"))
    received_amount = sum((_d(inv.paid_amount) for inv in invoice_rows), Decimal("0"))
    unpaid_balance = sum((_d(inv.balance) for inv in invoice_rows), Decimal("0"))
    open_count = sum(1 for inv in invoice_rows if inv.payment_status_key in {"unpaid", "partial", "overpaid"})
    totals_by_currency = defaultdict(lambda: {"total": Decimal("0"), "received": Decimal("0"), "balance": Decimal("0")})
    for inv in invoice_rows:
        code = inv.currency or "USD"
        totals_by_currency[code]["total"] += _d(inv.total_amount)
        totals_by_currency[code]["received"] += _d(inv.paid_amount)
        totals_by_currency[code]["balance"] += _d(inv.balance)
    total_by_currency = [
        {"currency": code, "amount": values["total"]}
        for code, values in sorted(totals_by_currency.items())
    ]
    received_by_currency = [
        {"currency": code, "amount": values["received"]}
        for code, values in sorted(totals_by_currency.items())
    ]
    balance_by_currency = [
        {"currency": code, "amount": values["balance"]}
        for code, values in sorted(totals_by_currency.items())
    ]

    today = timezone.localdate()
    payment_summary_qs = InvoicePayment.objects.all()
    if archive_filter != "all":
        payment_summary_qs = payment_summary_qs.filter(invoice__is_archived=archive_filter == "archived")
    invoice_summary_qs = _invoice_archive_scope(Invoice.objects.all(), archive_filter)
    if side == "CA":
        invoice_side_filter = Q(invoice_region="CA") | Q(invoice_region="", currency__in=("CAD", "USD"))
        payment_summary_qs = payment_summary_qs.filter(
            Q(invoice__invoice_region="CA") | Q(invoice__invoice_region="", invoice__currency__in=("CAD", "USD"))
        )
        invoice_summary_qs = invoice_summary_qs.filter(invoice_side_filter)
    elif side == "BD":
        invoice_side_filter = Q(invoice_region="BD") | Q(invoice_region="", currency="BDT")
        payment_summary_qs = payment_summary_qs.filter(
            Q(invoice__invoice_region="BD") | Q(invoice__invoice_region="", invoice__currency="BDT")
        )
        invoice_summary_qs = invoice_summary_qs.filter(invoice_side_filter)
    # The unused monthly total previously caused an extra global payment read.
    bd_summary_qs = invoice_summary_qs.filter(Q(invoice_region="BD") | Q(currency="BDT")).only("id", "total_amount", "paid_amount")
    production_receipts_qs = (
        payment_summary_qs.filter(production_order__isnull=False)
        .values("production_order_id", "production_order__order_code", "production_order__title")
        .annotate(received_bdt=Sum("amount_bdt"), received_original=Sum("amount"))
        .order_by("-received_bdt")[:8]
    )

    from django.contrib.auth import get_user_model
    from crm.services.platform_tools import display_rows_subquery, display_rows, display_values
    customers_qs = Customer.objects.order_by("account_brand", "contact_name", "id").only("id", "account_brand", "contact_name", "email")
    receipt_columns = ("production_order_id", "production_order__order_code", "production_order__title", "received_bdt", "received_original")
    widgets = get_user_model().objects.filter(pk=request.user.pk).annotate(
        customer_options=display_rows_subquery(customers_qs),
        bd_invoices=display_rows_subquery(bd_summary_qs),
        production_receipts=display_rows_subquery(production_receipts_qs, values=receipt_columns),
    ).values("customer_options", "bd_invoices", "production_receipts").get()
    bd_invoices = display_rows(widgets["bd_invoices"], Invoice)
    bd_received_total = sum((_d(inv.paid_amount) for inv in bd_invoices), Decimal("0"))
    bd_unpaid_balance = sum((_d(inv.balance) for inv in bd_invoices), Decimal("0"))
    production_received_rows = display_values(widgets["production_receipts"], production_receipts_qs)

    return render(
        request,
        "crm/invoice/invoice_list.html",
        {
            "invoices": invoice_rows,
            "can_add_invoice": True,
            "can_record_invoice_payment": can_select_invoice_payment(request.user),
            "q": q,
            "status": status,
            "currency": currency,
            "customer": customer_id,
            "paid": paid_filter,
            "historical_filter": historical_filter,
            "archive_filter": archive_filter,
            "side": side,
            "can_archive_invoices": can_archive,
            "date_from": date_from,
            "date_to": date_to,
            "customers": display_rows(widgets["customer_options"], Customer),
            "currency_options": [choice[0] for choice in Invoice._meta.get_field("currency").choices],
            "total_amount": total_amount,
            "received_amount": received_amount,
            "unpaid_balance": unpaid_balance,
            "total_by_currency": total_by_currency,
            "received_by_currency": received_by_currency,
            "balance_by_currency": balance_by_currency,
            "open_count": open_count,
            "bd_received_total": bd_received_total,
            "bd_unpaid_balance": bd_unpaid_balance,
            "production_received_rows": production_received_rows,
        },
    )


def _invoice_list_by_currency(request, currency_code: str):
    q = (request.GET.get("q") or "").strip()
    status = (request.GET.get("status") or "").strip()
    historical_filter = (request.GET.get("historical") or "").strip().lower()

    invoices = with_invoice_reporting_date(
        Invoice.objects.select_related("order", "customer").filter(currency=currency_code, is_archived=False)
    )

    if q:
        invoices = invoices.filter(
            Q(invoice_number__icontains=q)
            | ProductionOrder.identifier_search_query(q, "order__order_code")
            | Q(order__title__icontains=q)
            | Q(customer__account_brand__icontains=q)
            | Q(customer__contact_name__icontains=q)
            | Q(customer__email__icontains=q)
        )

    if status:
        invoices = invoices.filter(status=status)
    if historical_filter == "only":
        invoices = invoices.filter(invoice_date__isnull=False)
    elif historical_filter == "hide":
        invoices = invoices.filter(invoice_date__isnull=True)

    invoices = invoices.order_by(f"-{INVOICE_REPORTING_DATE_ALIAS}", "-created_at")
    invoice_rows = list(invoices)
    total_amount = sum((_d(inv.total_amount) for inv in invoice_rows), Decimal("0"))
    received_amount = sum((_d(inv.paid_amount) for inv in invoice_rows), Decimal("0"))
    unpaid_balance = sum((_d(inv.balance) for inv in invoice_rows), Decimal("0"))
    open_count = sum(1 for inv in invoice_rows if inv.payment_status_key in {"unpaid", "partial", "overpaid"})
    today = timezone.localdate()
    monthly_received = (
        InvoicePayment.objects.filter(
            currency=currency_code,
            payment_date__year=today.year,
            payment_date__month=today.month,
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )

    return render(
        request,
        "crm/invoice/invoice_list.html",
        {
            "invoices": invoice_rows,
            "q": q,
            "status": status,
            "currency": currency_code,
            "can_add_invoice": True,
            "can_record_invoice_payment": can_select_invoice_payment(request.user),
            "historical_filter": historical_filter,
            "total_amount": total_amount,
            "received_amount": received_amount,
            "unpaid_balance": unpaid_balance,
            "open_count": open_count,
            "monthly_received": monthly_received,
            "bd_received_total": received_amount if currency_code == "BDT" else Decimal("0"),
            "bd_unpaid_balance": unpaid_balance if currency_code == "BDT" else Decimal("0"),
            "production_received_rows": [],
        },
    )


def _lock_invoice_form_side(form, side):
    if not side:
        return
    if "invoice_market" in form.fields:
        form.fields["invoice_market"].disabled = True
    if "order" in form.fields:
        form.fields["order"].queryset = ProductionOrder.objects.filter(
            factory_location__iexact=side.lower()
        ).order_by("-created_at")
    if "customer" in form.fields:
        customer_query = (
            Q(market__iexact="BD")
            if side == "BD"
            else ~Q(market__iexact="BD")
        ) | Q(production_orders__factory_location__iexact=side.lower())
        form.fields["customer"].queryset = Customer.objects.filter(customer_query).distinct().order_by(
            "account_brand", "contact_name"
        )


@login_required
@user_passes_test(superuser_only)
def invoice_list_ca(request):
    return _invoice_list_by_currency(request, "CAD")


@login_required
@user_passes_test(superuser_only)
def invoice_list_bd(request):
    return _invoice_list_by_currency(request, "BDT")


@login_required
def invoice_add(request):
    # optional prefill from order
    locked_side = (request.GET.get("side") or "").strip().upper()
    if locked_side and (
        locked_side not in {"CA", "BD"} or locked_side not in accessible_financial_sides(request.user)
    ):
        raise PermissionDenied("You do not have access to this business side.")
    order_id = request.GET.get("order_id")
    opportunity_id = request.GET.get("opportunity_id") or request.POST.get("source_opportunity_id")
    quotation_id = request.GET.get("quotation_id") or request.POST.get("source_quotation_id")
    quick_quotation_id = request.GET.get("quick_quotation_id") or request.POST.get("source_quick_quotation_id")
    if quotation_id and quick_quotation_id:
        return HttpResponseForbidden("Choose one quotation source for this invoice.")
    user_can_manage_invoices = can_manage_invoices(request.user)
    if opportunity_id and not (quotation_id or quick_quotation_id):
        if not can_create_invoice_from_approved_quotation(request.user):
            return HttpResponseForbidden("Invoice manager access or a CEO-approved quotation is required.")
        try:
            source = _opportunity_invoice_source(int(opportunity_id))
        except (TypeError, ValueError):
            return HttpResponseForbidden("A valid opportunity is required.")
        if source.get("existing_invoice"):
            return _reuse_invoice(request, source["existing_invoice"], locked_side)
        if source.get("error"):
            messages.error(request, source["error"])
            return redirect(source["redirect"])
        quotation_id = source.get("quotation_id")
        quick_quotation_id = source.get("quick_quotation_id")
    if not user_can_manage_invoices and not (quotation_id or quick_quotation_id):
        return HttpResponseForbidden("Invoice manager access or a CEO-approved quotation is required.")

    invoice_settings = _invoice_settings()
    deposit_defaults = _invoice_default_deposit_values(invoice_settings)
    initial = {"deposit_percentage": _default_deposit_for("north_america", "bulk", defaults=deposit_defaults)}
    if locked_side:
        initial.update(
            currency="BDT" if locked_side == "BD" else "CAD",
            invoice_market="bangladesh" if locked_side == "BD" else "north_america",
        )
    quotation_prefill = _build_quick_quotation_invoice_prefill(quick_quotation_id, request.user, invoice_settings=invoice_settings) if quick_quotation_id else _build_quotation_invoice_prefill(
        quotation_id,
        request.user,
        deposit_defaults=deposit_defaults,
    )
    if quotation_prefill:
        if quotation_prefill.get("forbidden"):
            return HttpResponseForbidden(quotation_prefill["forbidden"])
        if quotation_prefill.get("existing_invoice"):
            return _reuse_invoice(request, quotation_prefill["existing_invoice"], locked_side)
        if quotation_prefill.get("error"):
            messages.error(request, quotation_prefill["error"])
            return redirect(quotation_prefill.get("redirect") or "invoice_list")
        initial.update(quotation_prefill["initial"])
        source_side = "BD" if initial["invoice_market"] == "bangladesh" else "CA"
        if locked_side and source_side != locked_side:
            raise PermissionDenied("This quotation belongs to a different business side.")
        if quotation_prefill["context"]["has_existing_invoices"]:
            return redirect("invoice_view", pk=quotation_prefill["context"]["existing_invoices"][0].pk)
    opportunity_prefill = None
    if not quotation_prefill:
        opportunity_prefill = _build_opportunity_invoice_prefill(opportunity_id, deposit_defaults=deposit_defaults)
    if opportunity_prefill:
        initial.update(opportunity_prefill["initial"])
    local_order = _local_sewing_order(order_id)
    if local_order and not quotation_prefill:
        initial.update(_local_sewing_invoice_initial(local_order))
    can_edit_internal_costs = user_can_manage_invoices and can_manage_invoice_internal_costing(request.user)
    can_edit_historical_dates_flag = can_edit_historical_dates(request.user)

    if order_id and not quotation_prefill:
        try:
            order = ProductionOrder.objects.select_related("customer").get(pk=int(order_id))
            initial["order"] = order
            if order.customer_id:
                initial["customer"] = order.customer
        except Exception:
            order = None

    if request.method == "POST":
        source_prefill = quotation_prefill or opportunity_prefill
        if source_prefill and source_prefill["context"].get("has_existing_invoices"):
            existing_invoice = source_prefill["context"]["existing_invoices"][0]
            messages.warning(
                request,
                f"Invoice {existing_invoice.invoice_number} already exists for this source. Open a different approved quotation to invoice a separate order.",
            )
            return redirect("invoice_view", pk=existing_invoice.pk)
        invoice_data = request.POST.copy()
        if locked_side:
            invoice_data["invoice_market"] = "bangladesh" if locked_side == "BD" else "north_america"
        form = InvoiceForm(
            invoice_data,
            actor=request.user,
            approved_price=(quotation_prefill or {}).get("approved_price"),
            initial=initial,
            can_edit_internal_costs=can_edit_internal_costs,
            can_edit_historical_dates=can_edit_historical_dates_flag,
        )
        _lock_invoice_form_side(form, locked_side)
        _lock_quotation_invoice_form(form, quotation_prefill, invoice_manager=user_can_manage_invoices)
        if form.is_valid() and quick_quotation_id:
            details = {name: form.cleaned_data[name] for name in (
                "invoice_number", "issue_date", "due_date", "deposit_percentage", "notes",
                "shipping_amount", "discount_amount", "tax_amount",
            )}
            if "invoice_date" in form.cleaned_data:
                details["invoice_date"] = form.cleaned_data["invoice_date"]
            draft = form.save(commit=False)
            details["notes"] = draft.notes
            for name in (*INVOICE_COST_INPUTS, "sewing_charge", "other_internal_cost", "internal_cost_note"):
                if name in form.fields:
                    details[name] = getattr(draft, name)
            try:
                inv, created = create_invoice_from_quick_costing(
                    quotation_prefill["quick_costing"], user=request.user, invoice_details=details,
                    adjustment_reason=form.cleaned_data.get("invoice_adjustment_reason", ""),
                    adjustment_approved=form.cleaned_data.get("invoice_adjustment_approved", False),
                )
            except CostingWorkflowError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, "Invoice created." if created else "This quotation already has an invoice.")
                return redirect("invoice_view", pk=inv.pk)
        if form.is_valid():
            with transaction.atomic():
                inv = form.save(commit=False)
                if locked_side:
                    inv.invoice_market = "bangladesh" if locked_side == "BD" else "north_america"
                    inv.invoice_region = locked_side
                source_opportunity = opportunity_prefill["context"]["opportunity"] if opportunity_prefill else None
                source_costing = quotation_prefill.get("costing") if quotation_prefill else None
                if source_opportunity:
                    source_opportunity = Opportunity.objects.select_for_update().get(pk=source_opportunity.pk)
                    existing_invoice = _opportunity_invoice_existing_qs(source_opportunity).first()
                    if existing_invoice:
                        messages.info(request, "This opportunity already has an invoice. Use its approved quotation for a separate order.")
                        return redirect("invoice_view", pk=existing_invoice.pk)
                if source_costing:
                    source_costing = CostingHeader.objects.select_for_update().get(pk=source_costing.pk)
                    if source_costing.status != "approved" or not source_costing.quotation_approved_at or source_costing.quotation_status not in {
                        CostingHeader.QUOTATION_STATUS_APPROVED,
                        CostingHeader.QUOTATION_STATUS_SENT,
                        CostingHeader.QUOTATION_STATUS_ACCEPTED,
                    }:
                        messages.error(request, "The costing and quotation must still be approved before invoicing.")
                        return redirect("cost_sheet_detail", pk=source_costing.pk)
                    existing_invoice = Invoice.objects.filter(costing_header=source_costing).order_by("-created_at", "-pk").first()
                    if existing_invoice:
                        messages.info(request, "This quotation already has an invoice.")
                        return redirect("invoice_view", pk=existing_invoice.pk)

                # defaults
                if not inv.issue_date:
                    inv.issue_date = timezone.now().date()

                # invoice number
                if not (inv.invoice_number or "").strip():
                    inv.invoice_number = _next_invoice_number()

                # auto customer from order if missing
                if inv.order_id and not inv.customer_id:
                    try:
                        inv.customer_id = inv.order.customer_id
                    except Exception:
                        pass
                if source_opportunity:
                    inv.opportunity = source_opportunity
                    if not inv.customer_id:
                        customer = _opportunity_invoice_customer(source_opportunity)
                        if customer:
                            inv.customer = customer
                if source_costing:
                    inv.costing_header = source_costing
                    inv.opportunity = source_costing.opportunity
                    inv.customer = source_costing.customer or _opportunity_invoice_customer(source_costing.opportunity)
                    if not can_edit_internal_costs:
                        inv.sewing_charge = _d(quotation_prefill["amounts"]["labor_total"])
                        inv.other_internal_cost = _d(quotation_prefill["amounts"]["other_cost_total"])
                    inv.internal_cost_note = (
                        f"Auto-filled from CEO-approved quotation "
                        f"{source_costing.quotation_number or 'COST-' + str(source_costing.pk)}."
                    )
                elif inv.order_id and not inv.opportunity_id:
                    try:
                        inv.opportunity = inv.order.opportunity
                    except Exception:
                        pass

                local_order = _local_sewing_order(inv.order_id)
                if local_order:
                    _apply_local_sewing_invoice_source(inv, local_order)
                _sync_invoice_market_region(inv)
                _calc_totals(inv)
                create_draft_invoice(inv, actor=request.user,
                    approved_price=(quotation_prefill or {}).get("approved_price"),
                    adjustment_reason=form.cleaned_data.get("invoice_adjustment_reason", ""),
                    adjustment_approved=form.cleaned_data.get("invoice_adjustment_approved", False))
                form.save_m2m()
                if source_costing:
                    CostingAuditLog.objects.create(
                        costing=source_costing,
                        action="invoice_created",
                        changed_by=request.user,
                        note=inv.invoice_number,
                    )

            messages.success(request, "Invoice created.")
            return redirect("invoice_view", pk=inv.pk)
    else:
        form = InvoiceForm(
            initial=initial,
            actor=request.user,
            approved_price=(quotation_prefill or {}).get("approved_price"),
            can_edit_internal_costs=can_edit_internal_costs,
            can_edit_historical_dates=can_edit_historical_dates_flag,
        )
        _lock_invoice_form_side(form, locked_side)

    opportunity_prefill_context = (
        quotation_prefill["context"]
        if quotation_prefill
        else (opportunity_prefill["context"] if opportunity_prefill else None)
    )
    _scope_opportunity_invoice_form_choices(form, opportunity_prefill_context)
    _lock_invoice_form_side(form, locked_side)
    _lock_quotation_invoice_form(form, quotation_prefill, invoice_manager=user_can_manage_invoices)
    context = {
        "form": form,
        "mode": "add",
        "can_manage_invoice_costing": can_edit_internal_costs,
        "can_manage_invoices": user_can_manage_invoices,
        "can_edit_historical_dates": can_edit_historical_dates_flag,
        "opportunity_prefill": opportunity_prefill_context,
        "locked_financial_side": locked_side,
        **_invoice_form_extra_context(deposit_defaults),
    }
    return render(
        request,
        "crm/invoice/invoice_form.html",
        context,
    )


@login_required
@user_passes_test(superuser_only)
def invoice_add_ca(request):
    return redirect(f"{reverse('invoice_add')}?side=CA")


@login_required
@user_passes_test(superuser_only)
def invoice_add_bd(request):
    # wrapper to force BDT
    can_edit_internal_costs = can_manage_invoice_internal_costing(request.user)
    can_edit_historical_dates_flag = can_edit_historical_dates(request.user)
    order_id = request.GET.get("order_id") or request.POST.get("order")
    local_order = _local_sewing_order(order_id)
    if request.method == "POST":
        form = InvoiceForm(
            request.POST,
            actor=request.user,
            can_edit_internal_costs=can_edit_internal_costs,
            can_edit_historical_dates=can_edit_historical_dates_flag,
        )
        if form.is_valid():
            with transaction.atomic():
                inv = form.save(commit=False)
                if not inv.currency:
                    inv.currency = "BDT"
                if not inv.issue_date:
                    inv.issue_date = timezone.now().date()
                if not (inv.invoice_number or "").strip():
                    inv.invoice_number = _next_invoice_number()
                if inv.order_id and not inv.customer_id:
                    try:
                        inv.customer_id = inv.order.customer_id
                    except Exception:
                        pass
                local_order = _local_sewing_order(inv.order_id)
                if local_order:
                    _apply_local_sewing_invoice_source(inv, local_order)
                inv.invoice_market = "bangladesh"
                inv.invoice_region = "BD"
                _sync_invoice_market_region(inv)
                _calc_totals(inv)
                create_draft_invoice(inv, actor=request.user)
                form.save_m2m()
            messages.success(request, "Invoice created.")
            return redirect("invoice_view", pk=inv.pk)
    else:
        initial = {
                "currency": "BDT",
                "invoice_market": "bangladesh",
                "invoice_region": "BD",
                "deposit_percentage": _default_deposit_for("bangladesh", "bulk"),
            }
        if local_order:
            initial.update(_local_sewing_invoice_initial(local_order))
        form = InvoiceForm(
            initial=initial,
            actor=request.user,
            can_edit_internal_costs=can_edit_internal_costs,
            can_edit_historical_dates=can_edit_historical_dates_flag,
        )
    return render(
        request,
        "crm/invoice/invoice_form.html",
        {
            "form": form,
            "mode": "add",
            "can_manage_invoice_costing": can_edit_internal_costs,
            "can_edit_historical_dates": can_edit_historical_dates_flag,
            **_invoice_form_extra_context(),
        },
    )


@login_required
@user_passes_test(superuser_only)
def invoice_edit(request, pk):
    inv = get_object_or_404(Invoice, pk=pk)
    protected_state = capture_protected_state(inv)
    can_edit_internal_costs = can_manage_invoice_internal_costing(request.user)
    can_edit_historical_dates_flag = can_edit_historical_dates(request.user)

    if request.method == "POST":
        form = InvoiceForm(
            request.POST,
            instance=inv,
            actor=request.user,
            can_edit_internal_costs=can_edit_internal_costs,
            can_edit_historical_dates=can_edit_historical_dates_flag,
        )
        if form.is_valid():
            with transaction.atomic():
                inv2 = form.save(commit=False)

                if not (inv2.invoice_number or "").strip():
                    inv2.invoice_number = _next_invoice_number()
                if inv2.order_id and not inv2.customer_id:
                    try:
                        inv2.customer_id = inv2.order.customer_id
                    except Exception:
                        pass

                local_order = _local_sewing_order(inv2.order_id)
                if local_order:
                    inv2.currency = "BDT"
                    inv2.invoice_market = "bangladesh"
                    inv2.invoice_region = "BD"
                    inv2.invoice_type = "sewing_charge"

                _sync_invoice_market_region(inv2)
                _calc_totals(inv2)
                try:
                    save_invoice_details(
                        inv2,
                        protected_state=protected_state,
                        actor=request.user,
                        adjustment_reason=form.cleaned_data.get("invoice_adjustment_reason", ""),
                        adjustment_approved=form.cleaned_data.get("invoice_adjustment_approved", False),
                    )
                except InvoiceStateError as exc:
                    form.add_error(None, str(exc))
                else:
                    form.save_m2m()

            if not form.errors:
                messages.success(request, "Invoice updated.")
                return redirect("invoice_view", pk=inv.pk)
    else:
        form = InvoiceForm(
            instance=inv,
            actor=request.user,
            can_edit_internal_costs=can_edit_internal_costs,
            can_edit_historical_dates=can_edit_historical_dates_flag,
        )

    display_invoice = inv if can_edit_internal_costs else _sanitize_invoice_internal_fields(inv)
    return render(
        request,
        "crm/invoice/invoice_form.html",
        {
            "form": form,
            "mode": "edit",
            "invoice": display_invoice,
            "can_manage_invoice_costing": can_edit_internal_costs,
            "can_edit_historical_dates": can_edit_historical_dates_flag,
            **_invoice_form_extra_context(),
        },
    )


@login_required
def invoice_view(request, pk):
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Exists, OuterRef, Subquery, CharField, Case, When, Value
    from django.db.models.functions import Cast, Coalesce
    from crm.models import FinanceOperation, FavoriteRecord, OrderLifecycle, Shipment
    from crm.services.platform_tools import display_rows_subquery, display_rows, remember_permitted_record
    from crm.services.workflow_visibility import workflow_relationship_annotations, workflow_display_annotations, attach_workflow_display, workflow_lifecycle_annotations, prepare_workflow_lifecycle
    payment_rows = annotate_financial_reference(InvoicePayment.objects.filter(invoice_id=OuterRef("pk"))).select_related("production_order", "accounting_entry", "created_by").order_by("-payment_date", "-id")
    pending_rows = FinanceOperation.objects.filter(invoice_id=OuterRef("pk"), operation_type=FinanceOperation.TYPE_CUSTOMER_PAYMENT).exclude(state__in=[FinanceOperation.STATE_POSTED, FinanceOperation.STATE_REJECTED, FinanceOperation.STATE_REVERSED])
    lifecycle_rows = OrderLifecycle.objects.filter(
        Q(invoice_id=OuterRef("pk")) | Q(production_order_id=OuterRef("order_id")) |
        Q(costing_id=OuterRef("costing_header_id")) | Q(quotation_id=OuterRef("costing_header_id")) |
        Q(opportunity_id=OuterRef("costing_header__opportunity_id")) |
        Q(opportunity_id=OuterRef("order__opportunity_id")) | Q(lead_id=OuterRef("order__lead_id")) |
        Q(costing_id=OuterRef("order__costing_header_id")) | Q(quotation_id=OuterRef("order__costing_header_id"))
    ).select_related(*LIFECYCLE_SELECT_RELATED, "production_order__product", "costing__smv", "quotation__smv").annotate(**workflow_lifecycle_annotations(actuals=True)).annotate(_direct_invoice=Case(When(invoice_id=OuterRef("pk"), then=Value(1)), default=Value(0))).order_by("-_direct_invoice", "-updated_at", "-id")[:1]
    approved_revisions = QuickCosting.objects.filter(Q(pk=OuterRef("_display_revision_root")) | Q(revision_root_id=OuterRef("_display_revision_root"))).filter(status__in=QuickCosting.ACTIVE_APPROVED_STATUSES).order_by("-revision_number", "-approved_at", "-created_at", "-pk")[:1]
    timeline_rows = CRMAuditLog.objects.filter(module="invoices", record_id=Cast(OuterRef("pk"), output_field=CharField())).select_related("actor", "actor__employee_profile")[:50]
    invoices = scope_invoices_for_user(Invoice.objects.all(), request.user)
    if can_manage_invoices(request.user) and not can_view_financial_core(request.user):
        # Retain legacy invoice-manager access within their existing country flags.
        invoices = scope_by_financial_side(Invoice.objects.all(), request.user, "invoice_region")
    invoices = invoices.annotate(
        _display_order_shipments=display_rows_subquery(Shipment.objects.filter(order_id=OuterRef("order_id")).select_related("order", "opportunity", "customer").order_by("-ship_date", "-created_at", "-id")[:1]),
        _display_rate=display_rows_subquery(ExchangeRate.objects.order_by("-updated_at")[:1]),
        _display_lifecycle_rate=display_rows_subquery(ExchangeRate.objects.order_by("-updated_at", "-id")[:1]),
        _display_revision_root=Coalesce("quick_costing__revision_root_id", "quick_costing_id"),
        _display_opp_id=Coalesce("opportunity_id", "quick_costing__opportunity_id", "costing_header__opportunity_id", "order__opportunity_id"),
        _display_payments=display_rows_subquery(payment_rows),
        _display_pending=display_rows_subquery(pending_rows),
        _display_lifecycles=display_rows_subquery(lifecycle_rows),
        _display_revisions=display_rows_subquery(approved_revisions),
        _display_timeline=display_rows_subquery(timeline_rows),
        _record_content_type_id=Subquery(ContentType.objects.filter(app_label="crm", model="invoice").values("pk")[:1]),
        _current_user_favorite=Exists(FavoriteRecord.objects.filter(user_id=request.user.pk, content_type__app_label="crm", content_type__model="invoice", object_id=OuterRef("pk"))),
        _payment_access_allowed=Exists(scope_invoices_for_user(Invoice.objects.filter(pk=OuterRef("pk")), request.user)),
    ).annotate(**workflow_relationship_annotations("_display_opp_id"), **workflow_display_annotations("_display_opp_id", include_invoices=False))
    inv = get_object_or_404(
        invoices.select_related(
            "order",
            "order__opportunity",
            "order__opportunity__lead__assigned_to",
            "order__lead",
            "customer",
            "opportunity",
            "opportunity__lead",
            "costing_header",
            "costing_header__opportunity",
            "costing_header__opportunity__lead__assigned_to",
            "quick_costing",
            "quick_costing__opportunity",
            "quick_costing__opportunity__lead",
            "quick_costing__previous_revision",
            "quick_costing__superseded_by",
            "quick_costing__revision_root",
            "quick_costing__created_by",
            "quick_costing__opportunity__lead__assigned_to",
            "opportunity__lead__assigned_to",
            "opportunity__assigned_to",
            "quick_costing__opportunity__assigned_to",
            "costing_header__opportunity__assigned_to",
            "order__opportunity__assigned_to",
            "order__lead__assigned_to",
        ),
        pk=pk,
    )
    # Restore rates through model field converters, preserving Decimal precision
    # and each existing helper's ordering (including lifecycle timestamp ties).
    for rate_name in ("_display_rate", "_display_lifecycle_rate"):
        rate_rows = display_rows(getattr(inv, rate_name), ExchangeRate)
        setattr(inv, rate_name, rate_rows[0].cad_to_bdt if rate_rows else None)
    remember_permitted_record(request, "invoice", inv, is_favorite=inv._current_user_favorite)
    request._crm_record_timeline = ("invoices", str(inv.pk), display_rows(inv._display_timeline, CRMAuditLog))
    inv._display_payment_rows = display_rows(inv._display_payments, InvoicePayment)
    if inv.order_id:
        inv.order._workflow_shipment = inv._display_order_shipments
    from crm.services.financial_permissions import can_access_invoice, can_submit_finance_operation
    from crm.models import FinanceOperation
    from crm.services.production_payment import invoice_payment_summary
    can_record_payment = can_submit_finance_operation(request.user, FinanceOperation.TYPE_CUSTOMER_PAYMENT) and inv._payment_access_allowed
    if not (can_view_invoice_from_approved_quotation(request.user, inv) or can_record_payment):
        return HttpResponseForbidden("Invoice manager access or an approved quotation invoice is required.")
    payment_context = _invoice_payment_history_context(inv, request.user)
    lifecycle_matches = display_rows(inv._display_lifecycles, OrderLifecycle, annotations=lifecycle_rows.query.annotations)
    navigation_lifecycle = lifecycle_matches[0] if lifecycle_matches else None
    lifecycle = navigation_lifecycle if navigation_lifecycle and navigation_lifecycle.invoice_id == inv.pk else None
    for opportunity in (inv.opportunity, inv.quick_costing.opportunity if inv.quick_costing else None,
                        inv.costing_header.opportunity if inv.costing_header else None,
                        lifecycle.opportunity if lifecycle else None):
        if opportunity and opportunity.pk == inv._display_opp_id:
            opportunity._display_relationship_summary = {key: getattr(inv, key) for key in workflow_relationship_annotations()}
            attach_workflow_display(inv, opportunity)
    if lifecycle:
        # Reuse the already loaded invoice graph for the read-only profit panel.
        lifecycle.invoice = inv
        lifecycle._bdt_per_cad_rate = inv._display_lifecycle_rate or Decimal("0")
        prepare_workflow_lifecycle(lifecycle)
    user_can_manage_invoices = can_manage_invoices(request.user)
    can_view_invoice_costing = user_can_manage_invoices and can_manage_invoice_internal_costing(request.user)
    lifecycle_profit = None
    if lifecycle and can_view_invoice_costing:
        lifecycle_profit = build_lifecycle_profit_breakdown(lifecycle)
    display_invoice = inv if can_view_invoice_costing else _sanitize_invoice_internal_fields(inv)
    workflow_visibility = build_workflow_visibility_context(
        "invoice",
        user=request.user,
        invoice=inv,
        costing=getattr(inv, "costing_header", None),
        quick_costing=getattr(inv, "quick_costing", None),
        production_order=getattr(inv, "order", None),
        lifecycle=navigation_lifecycle,
        lifecycle_resolved=True,
    )
    invoice_market = _invoice_market(inv)
    invoice_type = _invoice_type(inv)
    revision_matches = display_rows(inv._display_revisions, QuickCosting)
    quick_latest_approved_revision = revision_matches[0] if revision_matches else None
    reference_images = _invoice_reference_images(inv)

    pending_payments = display_rows(inv._display_pending, FinanceOperation)

    return render(
        request,
        "crm/invoice/invoice_view.html",
        {
            "invoice": display_invoice,
            "can_record_payment": can_record_payment,
            "payment_summary": invoice_payment_summary(inv, operation_states=[row.state for row in pending_payments]),
            "pending_payments": pending_payments,
            **payment_context,
            "reference_images": reference_images,
            "primary_reference_image": reference_images[0] if reference_images else None,
            "can_manage_invoice_costing": can_view_invoice_costing,
            "lifecycle": lifecycle,
            "lifecycle_profit": lifecycle_profit,
            "invoice_market_label": dict(Invoice.INVOICE_MARKET_CHOICES).get(invoice_market, "North America"),
            "invoice_type_label": dict(Invoice.INVOICE_TYPE_CHOICES).get(invoice_type, "Bulk Production"),
            "invoice_layout_title": _invoice_layout_title(inv),
            "crm_refs": _invoice_crm_references(inv),
            "deposit_terms": _invoice_deposit_terms(inv),
            "can_manage_invoices": user_can_manage_invoices,
            "can_archive_invoice": user_can_manage_invoices and can_archive_invoice(request.user),
            "can_void_or_delete_invoice": user_can_manage_invoices and can_void_or_delete_invoice(request.user),
            "invoice_has_payments": bool(payment_context["payment_history"] or _d(inv.paid_amount) > 0),
            "invoice_total_cad_equivalent": _invoice_total_cad_equivalent(inv),
            "quick_latest_approved_revision": quick_latest_approved_revision,
            **workflow_visibility,
        },
    )


@login_required
@require_POST
def invoice_archive(request, pk):
    if not can_archive_invoice(request.user):
        return HttpResponse("Only CEO, Admin, and Accounts Manager users can archive invoices.", status=403)
    with transaction.atomic():
        invoice = get_object_or_404(Invoice.objects.select_for_update(), pk=pk)
        if invoice.is_archived:
            messages.info(request, f"Invoice {invoice.invoice_number} is already archived.")
            return redirect("invoice_view", pk=invoice.pk)
        if _d(invoice.paid_amount) > 0 or invoice.payments.exists():
            messages.error(
                request,
                "This invoice has payments recorded. Archive is not allowed unless payment is reversed first.",
            )
            return redirect("invoice_view", pk=invoice.pk)
        invoice.is_archived = True
        invoice.archived_at = timezone.now()
        invoice.archived_by = request.user
        invoice.save(update_fields=["is_archived", "archived_at", "archived_by", "updated_at"])
    messages.success(request, f"Invoice {invoice.invoice_number} has been archived. Payment history was preserved.")
    return redirect(f"{reverse('invoice_list')}?archive=archived")


def _invoice_delete_blockers(invoice):
    blockers = []
    if _d(invoice.paid_amount) > 0 or invoice.payments.exists():
        blockers.append("payment records")
    if invoice.payments.filter(accounting_entry__isnull=False).exists():
        blockers.append("accounting records")
    return blockers


def _audit_invoice_delete_or_void(invoice, user, *, action, reason, previous_status):
    new_value = f"{invoice.status}: {reason}" if action == "voided" else f"{action}: {reason}"
    CRMAuditLog.objects.create(
        actor=user if user and user.is_authenticated else None,
        module="invoice",
        record_id=str(invoice.pk),
        record_label=invoice.invoice_number,
        action_type=CRMAuditLog.ACTION_DELETED if action == "deleted" else CRMAuditLog.ACTION_STATUS_CHANGED,
        field_name="status" if action == "voided" else "record",
        previous_value=previous_status,
        new_value=new_value,
        target_url=reverse("invoice_view", args=[invoice.pk]) if invoice.pk else "",
    )


@login_required
def invoice_delete_or_void(request, pk):
    if not can_void_or_delete_invoice(request.user):
        return HttpResponse("Only CEO/Admin users can delete or void invoices.", status=403)
    invoice = get_object_or_404(
        Invoice.objects.select_related("order", "customer").prefetch_related("payments"),
        pk=pk,
    )
    blockers = _invoice_delete_blockers(invoice)
    if request.method == "POST":
        reason = (request.POST.get("reason") or "").strip()
        requested_action = (request.POST.get("action") or "").strip().lower()
        if not reason:
            messages.error(request, "A reason is required before an invoice can be deleted or voided.")
            return redirect("invoice_delete_or_void", pk=invoice.pk)
        if requested_action not in {"delete", "void"}:
            requested_action = "void" if blockers else "delete"

        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=pk)
            blockers = _invoice_delete_blockers(invoice)
            previous_status = invoice.status
            if requested_action == "delete" and blockers:
                messages.error(
                    request,
                    "This invoice cannot be deleted because payment or accounting records are linked. "
                    "Please void or archive it instead.",
                )
                return redirect("invoice_delete_or_void", pk=invoice.pk)

            if requested_action == "delete":
                invoice_label = invoice.invoice_number
                invoice_pk = invoice.pk
                _audit_invoice_delete_or_void(
                    invoice,
                    request.user,
                    action="deleted",
                    reason=reason,
                    previous_status=previous_status,
                )
                invoice.delete()
                messages.success(request, f"Invoice {invoice_label} was deleted. Reason recorded.")
                return redirect("invoice_list")

            invoice = void_invoice_write(invoice, actor=request.user, reason=reason)
        messages.success(request, f"Invoice {invoice.invoice_number} was voided. Payment and accounting records were preserved.")
        return redirect("invoice_view", pk=invoice.pk)

    return render(
        request,
        "crm/invoice/invoice_delete_confirm.html",
        {
            "invoice": invoice,
            "blockers": blockers,
            "can_hard_delete": not blockers,
        },
    )


@login_required
@user_passes_test(superuser_only)
def invoice_client_view(request, pk):
    inv = get_object_or_404(
        Invoice.objects.select_related(
            "order",
            "customer",
            "quick_costing",
            "quick_costing__opportunity",
            "quick_costing__opportunity__lead",
        ),
        pk=pk,
    )
    return render(request, _invoice_client_template(inv), _invoice_client_context(inv, request.user))


def _pdf_money(currency: str, amount) -> str:
    return f"{currency} {_d(amount):,.2f}" if currency else f"{_d(amount):,.2f}"


def _pdf_text_lines(pdf, text: str, max_width: int, font_name: str, font_size: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return [""]

    lines = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if pdf.stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


@login_required
def invoice_pdf(request, pk):
    inv = get_object_or_404(
        scope_invoices_for_user(Invoice.objects.select_related(
            "order",
            "customer",
            "quick_costing",
            "quick_costing__opportunity",
            "quick_costing__opportunity__lead",
        ), request.user),
        pk=pk,
    )

    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas
    except ImportError:
        messages.error(request, "PDF export is unavailable. Please install ReportLab.")
        return redirect("invoice_client_view", pk=pk)

    context = _invoice_client_context(inv, request.user)
    company = context["company"]
    payment_status = context["payment_status"]
    line_items = context["line_items"]
    crm_refs = context["crm_refs"]
    deposit_terms = context["deposit_terms"]
    payment_info = context["payment_info"]
    tax_note = context["tax_note"]
    layout_title = context["invoice_layout_title"]
    is_bd_sewing_charge_invoice = context["is_bd_sewing_charge_invoice"]
    is_sample_invoice = context["is_sample_invoice"]
    currency = getattr(inv, "currency", "") or ""

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=letter, pageCompression=0)
    width, height = letter
    left = 46
    right = width - 46
    y = height - 44

    def ensure_space(required):
        nonlocal y
        if y < required:
            pdf.showPage()
            y = height - 46

    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.rect(0, height - 104, width, 104, fill=1, stroke=0)

    logo_path = company.get("logo_path") or ""
    logo_file = finders.find(logo_path) if logo_path else ""
    if logo_file:
        try:
            pdf.drawImage(ImageReader(logo_file), left, height - 92, width=54, height=54, preserveAspectRatio=True, mask="auto")
        except Exception:
            logo_file = ""

    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(left + 66 if logo_file else left, height - 60, company["name"])
    pdf.setFont("Helvetica", 9)
    meta_start = left + 66 if logo_file else left
    pdf.drawString(meta_start, height - 76, "Professional apparel manufacturing invoice")

    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawRightString(right, height - 58, "INVOICE")
    pdf.setFont("Helvetica", 9)
    pdf.drawRightString(right, height - 76, f"Invoice # {inv.invoice_number or ''}")
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawRightString(right, height - 90, layout_title[:48])

    y = height - 132
    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, "From")
    pdf.drawString(width / 2 + 12, y, "Invoice Details")
    y -= 15

    pdf.setFont("Helvetica", 9)
    company_lines = [
        company.get("name", ""),
        company.get("address", ""),
        " | ".join(part for part in [company.get("phone", ""), company.get("email", "")] if part),
        company.get("website", ""),
    ]
    detail_lines = [
        f"Issue date: {inv.issue_date:%Y-%m-%d}" if inv.issue_date else "Issue date: -",
        f"Revenue date: {inv.effective_invoice_date:%Y-%m-%d}" if inv.effective_invoice_date else "Revenue date: -",
        f"Due date: {inv.due_date:%Y-%m-%d}" if inv.due_date else "Due date: -",
        f"Currency: {currency or '-'}",
        f"Market: {context['invoice_market_label']}",
        f"Invoice type: {context['invoice_type_label']}",
        f"Payment status: {payment_status['label']}",
    ]
    if is_bd_sewing_charge_invoice and is_bangladesh_local_sewing(inv.order):
        detail_lines.extend(
            [
                "Service Type: Bangladesh Local Sewing",
                "Charge Type: CMT / Sewing Charge",
            ]
        )
    row_y = y
    for line in [line for line in company_lines if line]:
        pdf.drawString(left, row_y, line[:84])
        row_y -= 12
    row_y = y
    for line in detail_lines:
        pdf.drawString(width / 2 + 12, row_y, line)
        row_y -= 12
    y -= 114 if is_bd_sewing_charge_invoice and is_bangladesh_local_sewing(inv.order) else 90

    ensure_space(120)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, "Bill To")
    y -= 15
    pdf.setFont("Helvetica", 9)
    customer = inv.customer
    customer_lines = []
    if customer:
        customer_lines = [
            getattr(customer, "account_brand", "") or getattr(customer, "contact_name", "") or "Customer",
            getattr(customer, "contact_name", ""),
            getattr(customer, "email", ""),
            getattr(customer, "phone", ""),
            getattr(customer, "address_line1", ""),
            getattr(customer, "address_line2", ""),
            " ".join(
                part
                for part in [
                    getattr(customer, "city", ""),
                    getattr(customer, "state", "") or getattr(customer, "province", ""),
                    getattr(customer, "postal_code", ""),
                    getattr(customer, "country", ""),
                ]
                if part
            ),
        ]
    else:
        customer_lines = ["Customer not set."]
    for line in [line for line in customer_lines if line]:
        pdf.drawString(left, y, line[:100])
        y -= 12

    y -= 8
    ensure_space(70)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, "CRM References")
    y -= 14
    pdf.setFont("Helvetica", 9)
    for line in [
        f"Lead ID: {crm_refs.get('lead_id') or 'N/A'}",
        f"Opportunity ID: {crm_refs.get('opportunity_id') or 'N/A'}",
        f"Purchase Order Number: {crm_refs.get('production_id') or 'N/A'}",
        f"Account Manager: {crm_refs.get('account_manager') or 'N/A'}",
    ]:
        pdf.drawString(left, y, line[:100])
        y -= 12

    y -= 14
    ensure_space(180)
    pdf.setFillColor(colors.HexColor("#f8fafc"))
    pdf.rect(left, y - 22, right - left, 24, fill=1, stroke=0)
    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(left + 8, y - 14, "Style" if is_bd_sewing_charge_invoice else "Description")
    pdf.drawRightString(right - 198, y - 14, "Quantity" if is_bd_sewing_charge_invoice else "Qty")
    pdf.drawRightString(right - 112, y - 14, "Sewing / Pc" if is_bd_sewing_charge_invoice else "Rate")
    pdf.drawRightString(right - 8, y - 14, "Total Sewing" if is_bd_sewing_charge_invoice else "Amount")
    y -= 30

    pdf.setFont("Helvetica", 9)
    for item in line_items:
        ensure_space(110)
        if item.get("is_detail"):
            pdf.setFillColor(colors.HexColor("#64748b"))
            pdf.setFont("Helvetica", 8)
        else:
            pdf.setFillColor(colors.HexColor("#111827"))
            pdf.setFont("Helvetica", 9)
        desc_lines = _pdf_text_lines(pdf, item["description"], 255, pdf._fontname, pdf._fontsize)
        start_y = y
        for desc_line in desc_lines:
            pdf.drawString(left + 8, y, desc_line)
            y -= 11
        if not item.get("is_detail"):
            if item.get("quantity_unavailable"):
                qty_text = "Unavailable"
            else:
                qty_text = f"{item['qty']:,.0f}" if item.get("has_qty") else "-"
            pdf.drawRightString(right - 198, start_y, qty_text)
            pdf.drawRightString(right - 112, start_y, _pdf_money(currency, item["rate"]) if item.get("has_rate") else "-")
            pdf.drawRightString(right - 8, start_y, _pdf_money(currency, item["amount"]) if item.get("has_amount") else "-")
        pdf.setStrokeColor(colors.HexColor("#e2e8f0"))
        pdf.line(left, y - 2, right, y - 2)
        y -= 8

    y -= 8
    summary_x = right - 210
    summary_rows = [
        ("Subtotal", inv.subtotal),
        ("Shipping", inv.shipping_amount),
        ("Discount", inv.discount_amount),
        ("Tax", inv.tax_amount),
        ("Grand total", inv.total_amount),
        (f"{deposit_terms['deposit_label']} ({deposit_terms['percentage']:,.2f}%)", deposit_terms["deposit_amount"]),
        (deposit_terms["balance_label"], deposit_terms["balance_due"]),
        ("Amount paid", inv.paid_amount),
        ("Balance due", inv.balance),
    ]
    for label, amount in summary_rows:
        ensure_space(80)
        is_total = label in {"Grand total", "Balance due"}
        pdf.setFont("Helvetica-Bold" if is_total else "Helvetica", 10 if is_total else 9)
        pdf.drawString(summary_x, y, label)
        pdf.drawRightString(right, y, _pdf_money(currency, amount))
        y -= 15
    if tax_note:
        ensure_space(50)
        pdf.setFont("Helvetica", 8)
        for line in _pdf_text_lines(pdf, tax_note, int(right - summary_x), "Helvetica", 8):
            pdf.drawString(summary_x, y, line)
            y -= 10

    y -= 8
    ensure_space(130)
    pdf.setFillColor(colors.HexColor("#fef3c7"))
    pdf.roundRect(left, y - 28, right - left, 34, 7, fill=1, stroke=0)
    pdf.setFillColor(colors.HexColor("#111827"))
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left + 12, y - 8, f"Payment status: {payment_status['label']}")
    pdf.setFont("Helvetica", 9)
    pdf.drawString(left + 12, y - 21, payment_status["note"][:110])
    y -= 56

    ensure_space(160)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, "Payment Terms")
    y -= 14
    pdf.setFont("Helvetica", 9)
    if payment_info.get("payment_terms"):
        term_line = payment_info["payment_terms"]
    elif is_sample_invoice:
        term_line = "100% payment is required before sample development begins."
    else:
        term_line = (
            f"{deposit_terms['percentage']:,.2f}% deposit/advance is required. "
            f"{deposit_terms['balance_label']} is due before shipment or delivery."
        )
    for line in _pdf_text_lines(pdf, term_line, int(right - left), "Helvetica", 9):
        pdf.drawString(left, y, line)
        y -= 12
    y -= 8

    ensure_space(170)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, payment_info.get("title", "Payment Information"))
    y -= 14
    pdf.setFont("Helvetica", 8)
    if context["invoice_market"] == "bangladesh":
        payment_lines = [
            ("Bank", payment_info.get("bank_name")),
            ("Account name", payment_info.get("account_name")),
            ("Account number", payment_info.get("account_number")),
            ("Branch", payment_info.get("branch")),
            ("Routing number", payment_info.get("routing_number")),
            ("SWIFT", payment_info.get("swift")),
            ("bKash", payment_info.get("bkash_number")),
            ("Nagad", payment_info.get("nagad_number")),
            ("Rocket", payment_info.get("rocket_number")),
        ]
    else:
        payment_lines = [
            ("E Transfer", payment_info.get("etransfer_email")),
            ("PayPal ID", payment_info.get("paypal_id")),
            ("Bank", payment_info.get("bank_name")),
            ("Account name", payment_info.get("account_name")),
            ("Account number", payment_info.get("account_number")),
            ("Institution", payment_info.get("institution")),
            ("Transit", payment_info.get("transit")),
            ("SWIFT", payment_info.get("swift")),
        ]
    rendered_payment = False
    for label, value in payment_lines:
        if value:
            ensure_space(50)
            pdf.drawString(left, y, f"{label}: {value}"[:120])
            y -= 11
            rendered_payment = True
    if payment_info.get("note"):
        for line in _pdf_text_lines(pdf, payment_info["note"], int(right - left), "Helvetica", 8):
            ensure_space(50)
            pdf.drawString(left, y, line)
            y -= 11
            rendered_payment = True
    if payment_info.get("wire_note") and payment_info.get("wire_note") != payment_info.get("note"):
        for line in _pdf_text_lines(pdf, payment_info["wire_note"], int(right - left), "Helvetica", 8):
            ensure_space(50)
            pdf.drawString(left, y, line)
            y -= 11
            rendered_payment = True
    if not rendered_payment:
        pdf.drawString(left, y, "Payment details will be provided by our accounts team.")
        y -= 11
    qr_paths = [
        payment_info.get("paypal_qr_path"),
        payment_info.get("bkash_qr_path"),
        payment_info.get("nagad_qr_path"),
        payment_info.get("rocket_qr_path"),
    ]
    qr_files = [
        payment_info.get("paypal_qr_file"),
        payment_info.get("bkash_qr_file"),
        payment_info.get("nagad_qr_file"),
        payment_info.get("rocket_qr_file"),
    ]
    qr_files.extend(finders.find(path) for path in qr_paths if path)
    qr_files = [path for path in qr_files if path]
    if qr_files:
        ensure_space(130)
        qr_x = left
        qr_y = y - 92
        for qr_file in qr_files[:3]:
            try:
                pdf.drawImage(ImageReader(qr_file), qr_x, qr_y, width=82, height=82, preserveAspectRatio=True, mask="auto")
                qr_x += 96
            except Exception:
                continue
        y -= 104
    y -= 8

    if inv.notes:
        ensure_space(100)
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawString(left, y, "Notes")
        y -= 14
        pdf.setFont("Helvetica", 9)
        for line in _pdf_text_lines(pdf, inv.notes, int(right - left), "Helvetica", 9):
            ensure_space(60)
            pdf.drawString(left, y, line)
            y -= 12
        y -= 10

    ensure_space(160)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, "Terms and Conditions")
    y -= 14
    pdf.setFont("Helvetica", 8)
    for paragraph in (context["policy_text"] or "").splitlines():
        if not paragraph.strip():
            y -= 5
            continue
        for line in _pdf_text_lines(pdf, paragraph.strip(), int(right - left), "Helvetica", 8):
            ensure_space(50)
            pdf.drawString(left, y, line)
            y -= 11

    y -= 14
    ensure_space(90)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(left, y, "Authorized By")
    pdf.drawString(width / 2 + 12, y, "Client Agreement")
    y -= 34
    pdf.setStrokeColor(colors.HexColor("#94a3b8"))
    pdf.line(left, y, left + 190, y)
    pdf.line(width / 2 + 12, y, right, y)
    y -= 12
    authorized_by = company.get("authorized_by_name") or ""
    authorized_title = company.get("authorized_by_title") or ""
    if authorized_by:
        pdf.setFont("Helvetica-Bold", 8)
        pdf.drawString(left, y, authorized_by[:42])
        y -= 10
        if authorized_title:
            pdf.setFont("Helvetica", 8)
            pdf.drawString(left, y, authorized_title[:42])
            y -= 10
    else:
        y -= 10
    y -= 22
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawCentredString(width / 2, y, "Thank You! For Your Business")
    y -= 14
    pdf.setFont("Helvetica", 8)
    if company.get("slogan"):
        pdf.drawCentredString(width / 2, y, company["slogan"][:90])
        y -= 11
    if company.get("footer_note"):
        pdf.drawCentredString(width / 2, y, company["footer_note"][:100])

    pdf.showPage()
    pdf.save()

    filename = f"invoice_{inv.invoice_number or inv.pk}.pdf"
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
@require_http_methods(["GET", "POST"])
def invoice_payment_add(request, pk):
    from crm.services.finance_operations import submit_invoice_payment
    from crm.services.financial_permissions import can_access_invoice, can_submit_finance_operation, can_manage_financial_transactions
    from crm.models import FinanceOperation

    from django.db.models import Case, When, Value, OuterRef, Exists, Subquery
    from django.db.models.functions import Trim, Upper
    from crm.models import FinancialPeriod
    from crm.services.platform_tools import display_rows, display_rows_subquery
    today = timezone.localdate()
    invoices = Invoice.objects.select_related("order", "customer", "quick_costing", "costing_header")
    if request.method == "GET":
        periods = FinancialPeriod.objects.filter(start_date__lte=today, end_date__gte=today).filter(Q(side=OuterRef("_payment_side")) | Q(side="")).order_by("-side", "-start_date")[:1]
        pending_rows = FinanceOperation.objects.filter(invoice_id=OuterRef("pk"), operation_type=FinanceOperation.TYPE_CUSTOMER_PAYMENT).exclude(state__in=[FinanceOperation.STATE_POSTED, FinanceOperation.STATE_REJECTED, FinanceOperation.STATE_REVERSED])
        invoices = invoices.annotate(_payment_region=Upper(Trim("invoice_region")), _payment_currency=Upper(Trim("currency"))).annotate(
            _payment_side=Case(When(_payment_region__in=("CA", "BD"), then=F("_payment_region")), When(_payment_currency="BDT", then=Value("BD")), default=Value("CA")),
            _payment_access_allowed=Exists(scope_invoices_for_user(Invoice.objects.filter(pk=OuterRef("pk")), request.user)),
            _display_pending=display_rows_subquery(pending_rows),
            _display_fallback_rate=display_rows_subquery(ExchangeRate.objects.order_by("-updated_at")[:1]),
        ).annotate(_display_periods=display_rows_subquery(periods))
    inv = get_object_or_404(invoices, pk=pk)
    allowed = inv._payment_access_allowed if request.method == "GET" else can_access_invoice(request.user, inv)
    if not can_submit_finance_operation(request.user, FinanceOperation.TYPE_CUSTOMER_PAYMENT) or not allowed:
        return HttpResponseForbidden("Payment entry requires access to this invoice and country.")
    draft_id = request.POST.get("draft_id") if request.method == "POST" else request.GET.get("draft")
    draft = None
    if draft_id:
        if not str(draft_id).isdigit():
            raise Http404("Payment draft not found.")
        if request.method == "GET":
            draft = next((row for row in display_rows(inv._display_pending, FinanceOperation) if row.pk == int(draft_id) and row.state == FinanceOperation.STATE_DRAFT), None)
            if draft is None:
                raise Http404("Payment draft not found.")
        else:
            draft = get_object_or_404(FinanceOperation, pk=draft_id, invoice=inv, operation_type=FinanceOperation.TYPE_CUSTOMER_PAYMENT, state=FinanceOperation.STATE_DRAFT)
        if draft.created_by_id != request.user.pk and not can_manage_financial_transactions(request.user):
            return HttpResponseForbidden("You cannot edit this payment draft.")
    def payment_screen(form):
        from crm.services.production_payment import invoice_payment_summary
        pending = display_rows(inv._display_pending, FinanceOperation) if hasattr(inv, "_display_pending") else list(inv.finance_operations.filter(operation_type=FinanceOperation.TYPE_CUSTOMER_PAYMENT).exclude(state__in=[FinanceOperation.STATE_POSTED, FinanceOperation.STATE_REJECTED, FinanceOperation.STATE_REVERSED]))
        return render(request, "crm/invoice/payment_entry.html", {
            "invoice": inv,
            "payment_form": form,
            "can_record_payment": True,
            "payment_summary": invoice_payment_summary(inv, operation_states=[row.state for row in pending]),
            "pending_payments": pending,
            "payment_draft": draft,
        })
    if request.method == "GET":
        rate_rows = display_rows(inv._display_fallback_rate, ExchangeRate)
        inv._display_fallback_rate = rate_rows[0].cad_to_bdt if rate_rows else None
        inv._display_payment_date = today
        period_rows = display_rows(inv._display_periods, FinancialPeriod)
        inv._display_payment_period = period_rows[0] if period_rows else None
        initial = {"payment_date": today}
        if draft:
            initial.update(payment_date=draft.transaction_date, amount=draft.total_amount, payment_method=draft.payment_method,
                           payment_account=draft.to_account_id, reference=draft.reference, notes=draft.notes)
        return payment_screen(InvoicePaymentForm(invoice=inv, user=request.user, initial=initial, operation=draft))
    form = InvoicePaymentForm(request.POST, request.FILES, invoice=inv, user=request.user, operation=draft)
    if not form.is_valid():
        return payment_screen(form)
    action = request.POST.get("action", "submit")
    if action not in {"draft", "submit"}:
        form.add_error(None, "Choose Save draft or Submit for verification.")
        return payment_screen(form)
    try:
        with transaction.atomic():
            operation = submit_invoice_payment(
                inv, form.save(commit=False), actor=request.user,
                payment_account=form.cleaned_data["payment_account"],
                reference=form.cleaned_data["reference"],
                submission_token=form.cleaned_data["submission_token"],
                save_as_draft=action == "draft", existing=draft,
            )
            receipt = form.cleaned_data.get("receipt")
            if receipt:
                FinancialDocument.objects.create(
                    source_record=operation, file=receipt, document_type="CUSTOMER_RECEIPT",
                    description=form.cleaned_data["reference"], created_by=request.user, modified_by=request.user,
                )
    except (ValueError, ValidationError, IntegrityError) as exc:
        form.add_error(None, "Payment could not be recorded: " + str(exc))
        return payment_screen(form)
    except OSError:
        form.add_error("receipt", "The receipt could not be stored. No payment was recorded.")
        return payment_screen(form)
    except OperationalError:
        form.add_error(None, "Payment could not be saved because the database is temporarily unavailable. Review payment history before retrying with this same form.")
        return payment_screen(form)
    if action == "draft":
        messages.success(request, "Payment draft saved. No payment or journal has been posted.")
        return redirect(reverse("invoice_payment_add", args=[inv.pk]) + f"?draft={operation.pk}")
    messages.success(request, "PAYMENT RECORDED — PENDING VERIFICATION. Finance or CEO must confirm receipt before balances change.")
    return redirect("invoice_view", pk=inv.pk)


@login_required
@require_POST
def invoice_payment_delete(request, pk, payment_pk):
    inv = get_object_or_404(Invoice.objects.select_related("order", "customer"), pk=pk)
    if not can_delete_invoice_payment(request.user):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"ok": False, "error": "Accounting access is required to delete invoice payments."}, status=403)
        return HttpResponseForbidden("Accounting access is required to delete invoice payments.")

    reason = (request.POST.get("delete_reason") or "").strip()
    if not reason:
        return _invoice_payment_error_response(
            request,
            inv,
            "A deletion reason is required before removing a payment.",
            status=400,
        )

    payment = (
        InvoicePayment.objects.select_related("invoice", "accounting_entry", "production_order", "created_by")
        .filter(pk=payment_pk, invoice=inv)
        .first()
    )
    if payment is None:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return _invoice_payment_json_response(
                request,
                inv,
                message="Payment was already removed. Invoice totals were not changed again.",
                already_removed=True,
            )
        messages.warning(request, "Payment was already removed. Invoice totals were not changed again.")
        return redirect("invoice_view", pk=inv.pk)

    try:
        inv = delete_invoice_payment(
            inv,
            payment,
            actor=request.user,
            reason=reason,
        )
    except PaymentWriteError as exc:
        return _invoice_payment_error_response(request, inv, str(exc), status=409)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return _invoice_payment_json_response(
            request,
            inv,
            message="Payment deleted. Invoice balance and financial reports were updated.",
        )
    messages.success(request, "Payment deleted. Invoice balance and financial reports were updated.")
    return redirect("invoice_view", pk=inv.pk)


@login_required
def payment_audit_log(request):
    if not can_delete_invoice_payment(request.user):
        return HttpResponseForbidden("Accounting access is required to view payment audit logs.")
    return render(
        request,
        "crm/invoice/payment_audit_log.html",
        {
            "audit_rows": _payment_audit_log_rows(),
        },
    )


@login_required
@user_passes_test(superuser_only)
@require_POST
def invoice_approve(request, pk):
    """
    Explicit send endpoint. Kept under the existing URL name for compatibility.
    """
    inv = get_object_or_404(Invoice, pk=pk)
    try:
        inv, approved = approve_invoice_write(inv, actor=request.user)
    except (ValueError, ValidationError) as exc:
        # The existing atomic service rolls back failed issuance. Keep financial
        # period/account/rate validation intact and show its actionable message.
        messages.error(request, f"Invoice was not issued: {exc} Ask Finance or the CEO to review the financial configuration.")
        return redirect("invoice_view", pk=inv.pk)
    if not approved:
        messages.info(request, "Only draft invoices can be sent.")
        return redirect("invoice_view", pk=inv.pk)
    messages.success(request, "Invoice sent.")
    return redirect("invoice_view", pk=inv.pk)


@login_required
@user_passes_test(can_release_production)
@require_POST
def invoice_convert_to_production_order(request, pk):
    inv = get_object_or_404(Invoice.objects.select_related("costing_header", "order"), pk=pk)
    try:
        order, created = create_or_link_production_order_from_invoice(inv, user=request.user)
    except CostingWorkflowError as exc:
        messages.error(request, str(exc))
        return redirect("invoice_view", pk=pk)

    if created:
        messages.success(request, f"Production order {order.purchase_order_number or order.pk} created from invoice.")
    else:
        messages.info(request, f"Invoice linked to production order {order.purchase_order_number or order.pk}.")
    return redirect("production_detail", pk=order.pk)
