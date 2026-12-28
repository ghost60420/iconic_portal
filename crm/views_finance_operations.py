from crm.services.financial_references import annotate_financial_reference
from datetime import date
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator, Page
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, IntegerField, Q, Subquery, Value, OuterRef
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.cache import never_cache

from crm.forms_finance_operations import (
    CURRENCIES,
    ExpenseCategoryChoiceField,
    PAYMENT_METHODS,
    CustomerAdjustmentOperationForm,
    MoneyTransferOperationForm,
    FORM_BY_TYPE,
)
from crm.forms_financial_core import ExpenseCategoryForm, FinancialEvidenceUploadForm
from crm.models import (
    CashBankAccount,
    Department,
    ExpenseCategory,
    FinanceOperation,
    FinancialAccount,
    FinancialAuditEvent,
    FinancialBudget,
    FinancialDocument,
    Invoice,
    Supplier,
)
from crm.services.finance_operations import (
    FinanceOperationError,
    FinanceOperationWritesDisabled,
    UTILITY_ACCOUNT_KEYS,
    WORKFLOW_BY_SLUG,
    WORKFLOW_BY_TYPE,
    audit_operation,
    post_operation,
    review_operation,
    save_draft_operation,
    submit_operation,
    workflow_definition,
)
from crm.services.operations_permissions import ROLE_CEO, ROLE_FINANCE, operations_role_names
from crm.services.financial_permissions import (
    accessible_financial_sides,
    can_access_finance_operation,
    can_create_financial_adjustment,
    can_manage_financial_transactions,
    can_post_finance_operation,
    can_review_finance_operation,
    can_submit_finance_operation,
    can_view_bank_details,
    can_view_finance_approval_center,
    can_view_full_posting_preview,
    has_final_finance_approval_authority,
    require_financial_permission,
    scope_finance_operations_for_approval,
    scope_finance_operations_for_user,
    scope_invoices_for_user,
)


logger = logging.getLogger(__name__)


PRIMARY_CENTER_SLUGS = (
    "customer-payment",
    "customer-refund",
    "supplier-bill",
    "supplier-payment",
    "expense",
    "utility",
    "payroll",
    "production-cost",
    "factory-daily-cost",
    "bank-deposit",
    "bank-withdrawal",
    "cash-deposit",
    "cash-withdrawal",
    "money-transfer",
    "bank-fee",
    "owner-investment",
    "owner-withdrawal",
    "loan-received",
    "loan-principal",
    "asset-purchase",
    "inventory-adjustment",
)

AUDIT_ACTION_LABELS = {
    "TRANSACTION_CREATED": "Transaction Created",
    "DRAFT_SAVED": "Edited",
    "EVIDENCE_ATTACHED": "Evidence Attached",
    "SUBMITTED": "Submitted for Approval",
    "EVIDENCE_REQUIRED": "Returned for Information",
    "APPROVED": "Approved",
    "REJECTED": "Rejected",
    "POSTED": "Posted",
    "POST_BLOCKED": "Posting Blocked",
}

COUNTRY_CENTER_SLUGS = {
    "CA": (
        "customer-payment", "supplier-bill", "supplier-payment", "expense", "utility", "payroll",
        "bank-deposit", "bank-withdrawal", "cash-deposit", "cash-withdrawal", "money-transfer", "bank-fee",
        "asset-purchase", "loan-received", "owner-investment",
    ),
    "BD": (
        "customer-payment", "supplier-bill", "supplier-payment", "expense", "utility", "payroll",
        "production-cost", "factory-daily-cost", "bank-deposit", "bank-withdrawal", "cash-deposit",
        "cash-withdrawal", "money-transfer", "bank-fee", "asset-purchase", "inventory-adjustment",
    ),
}

ADVANCED_FORM_FIELDS = {
    "rate_to_cad", "rate_to_bdt", "destination_rate_to_cad", "destination_rate_to_bdt",
}

FORM_SECTION_LAYOUTS = {
    FinanceOperation.TYPE_CUSTOMER_PAYMENT: (
        ("Transaction Details", "Date, country, currency, and payment reference.", ("transaction_date", "currency", "reference")),
        ("Customer and Invoice", "Choose the customer first, then select an eligible outstanding invoice.", ("customer", "invoice")),
        ("Payment", "Enter the received amount and the account receiving the funds.", ("amount", "payment_method", "payment_account", "supporting_document")),
        ("Notes", "Record the business purpose and any useful review notes.", ("business_purpose", "notes")),
        ("Review", "Use these controls only when an exception requires approval.", ("allow_customer_credit", "duplicate_override", "duplicate_reason")),
    ),
    FinanceOperation.TYPE_SUPPLIER_BILL: (
        ("Bill Information", "Supplier bill number and dates.", ("transaction_date", "reference", "bill_date", "due_date", "currency")),
        ("Supplier", "Select the approved supplier for this country.", ("supplier",)),
        ("Expense Details", "Classify where the cost belongs.", ("category", "department", "production_order", "customer")),
        ("Amounts", "The total must equal subtotal plus tax.", ("amount_before_tax", "tax", "total")),
        ("Evidence", "Add the bill, purpose, or review notes when available.", ("supporting_document", "business_purpose", "notes")),
    ),
    FinanceOperation.TYPE_UTILITY_BILL: (
        ("Utility Information", "Utility, vendor, and service location.", ("utility_type", "vendor", "location", "meter_or_account")),
        ("Billing Period", "Dates covered by this utility bill.", ("billing_period_start", "billing_period_end")),
        ("Bill Details", "Bill date, due date, amount, and reference.", ("transaction_date", "reference", "bill_date", "due_date", "currency", "amount")),
        ("Payment", "Record whether the bill is paid and the account used.", ("payment_status", "payment_account")),
        ("Evidence", "Add the receipt, bill, or review notes when available.", ("supporting_document", "business_purpose", "notes")),
    ),
    FinanceOperation.TYPE_COMPANY_EXPENSE: (
        ("Transaction Details", "Date, country, currency, and receipt reference.", ("transaction_date", "currency", "reference")),
        ("Vendor", "Choose a configured supplier or provide the vendor name.", ("vendor", "vendor_name", "production_order")),
        ("Expense Details", "Classify the expense and responsible department.", ("category", "department", "recurring", "due_date")),
        ("Amounts", "The total must equal subtotal plus tax.", ("amount_before_tax", "tax", "total")),
        ("Payment", "Record payment status, method, and account.", ("payment_status", "payment_method", "payment_account")),
        ("Evidence", "Add the receipt, purpose, or review notes when available.", ("supporting_document", "business_purpose", "notes")),
    ),
    FinanceOperation.TYPE_ACCOUNT_TRANSFER: (
        (
            "Transfer Details",
            "Choose the direction, provider, date, and reference.",
            ("transfer_type", "transaction_date", "transfer_service", "other_transfer_service", "reference"),
        ),
        (
            "Money Sent",
            "Record the exact principal leaving the source company account.",
            ("from_account", "amount", "currency"),
        ),
        (
            "Money Received",
            "Save Pending or Cancelled as a draft. Confirm actual receipt before submitting for approval.",
            ("to_account", "expected_receiving_amount", "destination_amount", "receiving_currency", "provider_exchange_rate", "transfer_status", "receiving_confirmed"),
        ),
        (
            "Fees",
            "Record only the separate provider fee; the transfer principal is not an expense.",
            ("transfer_fee", "fee_currency"),
        ),
        (
            "Evidence and Notes",
            "Receipt is optional. Add the purpose and any useful review notes.",
            ("supporting_document", "business_purpose", "notes"),
        ),
    ),
}


def _form_sections(form, operation_type):
    layout = FORM_SECTION_LAYOUTS.get(operation_type)
    if layout is None:
        layout = (
            ("Transaction Details", "Core transaction information.", ("transaction_date", "currency", "reference")),
            ("Workflow Details", "Information required for this workflow.", tuple()),
            ("Evidence and Notes", "Optional supporting evidence and business context.", ("supporting_document", "business_purpose", "notes")),
        )
    visible_names = [
        name for name, field in form.fields.items()
        if not field.widget.is_hidden and name not in ADVANCED_FORM_FIELDS
    ]
    assigned = set()
    sections = []
    for title, help_text, names in layout:
        if title == "Workflow Details" and not names:
            names = tuple(
                name for name in visible_names
                if name not in assigned and name not in {"supporting_document", "business_purpose", "notes"}
            )
        fields = [form[name] for name in names if name in visible_names and name not in assigned]
        if fields:
            sections.append({"title": title, "help": help_text, "fields": fields})
            assigned.update(field.name for field in fields)
    remaining = [form[name] for name in visible_names if name not in assigned]
    if remaining:
        sections.append({"title": "Additional Details", "help": "Additional information required for this workflow.", "fields": remaining})
    return sections


def _requested_side(request):
    sides = accessible_financial_sides(request.user)
    requested = (request.GET.get("side") or "").upper().strip()
    if requested:
        if requested not in {"CA", "BD"} or requested not in sides:
            raise PermissionDenied("You do not have access to this business side.")
        return requested
    if len(sides) == 1:
        return next(iter(sides))
    return ""


def _can_use_finance_advanced(user):
    return bool(user.is_superuser or operations_role_names(user) & {ROLE_CEO, ROLE_FINANCE})


def _setup_snapshot():
    account_table = connection.ops.quote_name(FinancialAccount._meta.db_table)
    category_table = connection.ops.quote_name(ExpenseCategory._meta.db_table)
    cash_bank_table = connection.ops.quote_name(CashBankAccount._meta.db_table)
    supplier_table = connection.ops.quote_name(Supplier._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT
              (SELECT COUNT(*) FROM {account_table} WHERE is_active = TRUE),
              (SELECT COUNT(*) FROM {category_table} WHERE is_active = TRUE),
              (SELECT COUNT(*) FROM {cash_bank_table} WHERE is_active = TRUE),
              (SELECT COUNT(*) FROM {supplier_table} WHERE is_active = TRUE)
            """
        )
        values = cursor.fetchone()
    return {
        "financial_accounts": values[0],
        "expense_categories": values[1],
        "cash_bank_accounts": values[2],
        "suppliers": values[3],
        "payment_methods": len(PAYMENT_METHODS),
        "currencies": len(CURRENCIES),
        "business_sides": 2,
    }


def _query_without(request, *keys):
    query = request.GET.copy()
    for key in keys:
        query.pop(key, None)
    return query.urlencode()


def _common(request, **context):
    can_view_approvals = can_view_finance_approval_center(request.user)
    if can_view_approvals:
        pending_approval_count = context.get("pending_count")
        if pending_approval_count is None:
            record = context.get("operation") or context.get("editing_draft")
            pending_approval_count = getattr(record, "_finance_pending_count", None)
        if pending_approval_count is None:
            pending_approval_count = scope_finance_operations_for_approval(
                FinanceOperation.objects.filter(state=FinanceOperation.STATE_PENDING),
                request.user,
            ).count()
    else:
        pending_approval_count = 0
    from crm.services.management_workspace import finance_allowed
    context.update(
        modern_finance_allowed=finance_allowed(request.user),
        modern_bd_allowed='BD' in accessible_financial_sides(request.user),
        financial_core_writes_enabled=bool(getattr(settings, "FINANCIAL_CORE_WRITES_ENABLED", False)),
        financial_core_reporting_active=bool(getattr(settings, "FINANCIAL_CORE_REPORTING_ACTIVE", False)),
        can_view_full_posting=can_view_full_posting_preview(request.user),
        can_post_operations=can_post_finance_operation(request.user),
        can_view_bank_accounts=can_view_bank_details(request.user),
        can_view_approvals=can_view_approvals,
        finance_pending_approval_count=pending_approval_count,
        show_finance_pending_approval_count=can_view_approvals,
    )
    return context


def _document_count():
    # Avoid the cold ContentType lookup performed by the generic relation join.
    from django.db.models.functions import Coalesce
    documents = FinancialDocument.objects.filter(content_type__app_label="crm",
        content_type__model="financeoperation", object_id=OuterRef("pk")).order_by().values(
            bucket=Value(1)).annotate(total=Count("pk")).values("total")
    return Coalesce(Subquery(documents, output_field=IntegerField()), Value(0))


def _count_subquery(rows):
    from django.db.models.functions import Coalesce
    counts = rows.order_by().values(bucket=Value(1)).annotate(total=Count("pk", distinct=True)).values("total")
    return Coalesce(Subquery(counts, output_field=IntegerField()), Value(0))


def _financial_display_bundle(request, queries, counts=None):
    # Reuse the established SQLite display packer; all querysets are already permission scoped.
    from crm.services.platform_tools import display_rows_subquery, display_rows
    loaded = get_user_model().objects.filter(pk=request.user.pk).annotate(
        **{name: display_rows_subquery(qs) for name, qs in queries.items()},
        **{name: _count_subquery(qs) for name, qs in (counts or {}).items()},
    ).get()
    return ({name: display_rows(getattr(loaded, name), qs.model, annotations=qs.query.annotations)
             for name, qs in queries.items()},
            {name: getattr(loaded, name) for name in (counts or {})})


def _prepared_page(rows, count, number):
    paginator = Paginator(rows, 50)
    paginator.count = count
    number = paginator.get_page(number).number
    return paginator, number, rows[(number - 1) * 50:number * 50]


def _operation_queryset(request):
    queryset = FinanceOperation.objects.select_related(
        "customer",
        "invoice",
        "supplier",
        "supplier_bill",
        "employee__user",
        "department",
        "production_order",
        "opportunity",
        "expense_category__default_account",
        "from_account__gl_account",
        "to_account__gl_account",
        "submitted_by",
        "approved_by",
        "posted_by",
        "created_by__employee_profile",
        "submitted_by__employee_profile",
        "approved_by__employee_profile",
        "posted_by__employee_profile",
        "primary_journal",
    ).annotate(document_count=_document_count())
    return scope_finance_operations_for_user(annotate_financial_reference(queryset), request.user)


def _operations_for_side(queryset, side):
    if not side:
        return queryset
    return queryset.filter(
        Q(side=side)
        | Q(operation_type=FinanceOperation.TYPE_ACCOUNT_TRANSFER, to_account__side=side)
    )


def _get_operation(request, pk):
    queryset = _operation_queryset(request)
    if can_view_finance_approval_center(request.user):
        pending = scope_finance_operations_for_approval(
            FinanceOperation.objects.filter(state=FinanceOperation.STATE_PENDING), request.user
        ).order_by().values(bucket=Value(1)).annotate(total=Count("pk")).values("total")
        from django.db.models.functions import Coalesce
        queryset = queryset.annotate(_finance_pending_count=Coalesce(
            Subquery(pending, output_field=IntegerField()), Value(0)
        ))
    return get_object_or_404(queryset, pk=pk)


def _attach_document(operation, uploaded_file, *, actor, description):
    if not uploaded_file:
        return None
    content_type = ContentType.objects.get_for_model(operation, for_concrete_model=False)
    document = FinancialDocument(
        content_type=content_type,
        object_id=operation.pk,
        file=uploaded_file,
        document_type="FINANCE_OPERATION_EVIDENCE",
        description=(description or "Supporting evidence").strip(),
        created_by=actor,
        modified_by=actor,
    )
    document.full_clean()
    document.save()
    audit_operation(
        operation,
        "EVIDENCE_ATTACHED",
        actor,
        reason=document.description,
        after={"document_id": document.pk, "filename": uploaded_file.name},
    )
    return document


@never_cache
def _bangladesh_center(request, side):
    """Read-only overview/partials on the existing country-scoped Center route."""
    from django.http import HttpResponseNotAllowed
    from crm.services.financial_permissions import can_view_sensitive_financials, can_view_payroll_detail
    from crm.services.financial_reporting import ReportFilters, bangladesh_center_summary, bangladesh_center_panel
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "HEAD"])
    if "BD" not in accessible_financial_sides(request.user) or not can_view_sensitive_financials(request.user):
        raise PermissionDenied("Bangladesh financial reporting is not available for your role.")
    if side != "BD":
        raise Http404("Choose Bangladesh for this report.")
    today = timezone.localdate()
    try:
        start = parse_date(request.GET.get("start", "")) or today.replace(day=1)
        end = parse_date(request.GET.get("end", "")) or today
    except ValueError:
        raise Http404("Invalid reporting date.")
    if start > end:
        raise Http404("The start date must not follow the end date.")
    currency = request.GET.get("currency", "BDT")
    if currency not in ("BDT", "CAD", "USD"):
        raise Http404("Unsupported currency.")
    ids = {}
    for name in ("account", "supplier", "order"):
        raw = request.GET.get(name, "")
        if raw and (not raw.isdigit() or len(raw) > 10 or int(raw) < 1):
            raise Http404("Invalid filter.")
        ids[name + "_id"] = int(raw) if raw else None
    filters = ReportFilters(start_date=start, end_date=end, side="BD")
    params = request.GET.copy()
    params["side"] = "BD"
    params["start"], params["end"], params["currency"] = start.isoformat(), end.isoformat(), currency
    for key in ("bd_panel", "page"):
        params.pop(key, None)
    panel = request.GET.get("bd_panel", "")
    names = (("categories", "Expense categories", "Existing categories and GL accounts; each ledger cost appears once."),
             ("expenses", "Expense transactions", "Review posted costs and open the existing source or evidence controls."),
             ("funding", "Canada funding history", "Track receipts separately from local sales. Intercompany posting remains disabled."),
             ("production", "Production cost comparison", "Top 25 orders by recorded cost; estimates and actual ledger costs remain separate."),
             ("suppliers", "Supplier outstanding balances", "Current unpaid approved bills, kept in their original currency."),
             ("trend", "Monthly income & expenses", "Compare recorded local revenue, operating costs and production costs."),
             ("legacy", "Legacy records & payroll", "Review unreconciled history separately; these amounts are not added to ledger totals."))
    if panel:
        if panel not in {key for key, _, _ in names}:
            raise Http404("Unknown financial section.")
        data = bangladesh_center_panel(panel, filters, currency, page=request.GET.get("page", 1), **ids)
        if not can_view_payroll_detail(request.user):
            data.pop("payroll", None)
        data.update(currency=currency, filters=filters, bd_query=params.urlencode())
        return render(request, "crm/finance_operations/_bd_panel.html", data)
    summary = bangladesh_center_summary(filters, currency)
    if not can_view_payroll_detail(request.user):
        summary = [item for item in summary if item["label"] != "Staff salaries & payroll"]
    labels = {
        "expense": ("Record Business Expense", "Record a business cost and follow the existing approvals."),
        "supplier-bill": ("Record Supplier Bill", "Record a bill before recording its payment."),
        "supplier-payment": ("Record Supplier Payment", "Pay an existing supplier bill without recording the expense twice."),
        "payroll": ("Record Staff Payroll", "Record payroll through the existing restricted approval workflow."),
        "production-cost": ("Record Production Expense", "Link a direct cost to the relevant production order."),
        "customer-payment": ("Record Local Customer Payment", "Receive payment for a Bangladesh customer invoice."),
    }
    actions = []
    for slug, (title, description) in labels.items():
        workflow = WORKFLOW_BY_SLUG[slug]
        if can_submit_finance_operation(request.user, workflow["operation_type"]):
            actions.append(dict(title=title, description=description, icon=workflow["icon"],
                url=reverse("finance_operation_create", args=[slug])+"?side=BD"))
    return render(request, "crm/finance_operations/center.html", dict(
        bd_overview=True, bd_cards=summary, bd_actions=actions,
        can_prepare_balances=can_create_financial_adjustment(request.user),
        bd_bank_actions=[WORKFLOW_BY_SLUG[slug] for slug in ("bank-deposit", "bank-withdrawal", "cash-deposit", "cash-withdrawal", "bank-fee")
                         if can_submit_finance_operation(request.user, WORKFLOW_BY_SLUG[slug]["operation_type"])],
        bd_sections=[dict(key=key, title=title, description=description) for key,title,description in names],
        bd_query=params.urlencode(), bd_filters=ids, start=start, end=end, currency=currency,
        can_transfer=can_submit_finance_operation(request.user, FinanceOperation.TYPE_ACCOUNT_TRANSFER),
        can_view_bank_accounts=can_view_bank_details(request.user),
        can_view_approvals=can_view_finance_approval_center(request.user),
        can_view_payroll=can_view_payroll_detail(request.user),
    ))


@require_financial_permission("operations")
def finance_operations_center(request):
    """One existing landing screen; all data retains its existing user/side scope."""
    from decimal import Decimal
    from django.db.models import F, Sum
    from crm.services.financial_permissions import can_view_financial_core, scope_bank_accounts_for_user

    if request.GET.get('modern_panel'):
        from crm.views_management_workspace import management_panel
        return management_panel(request)
    if request.GET.get("setup") == "opening":
        from crm.views_financial_core import opening_balance_setup_context_view
        return opening_balance_setup_context_view(request)
    locked_side = _requested_side(request)
    from crm.services.financial_permissions import can_view_sensitive_financials
    can_bd_overview = "BD" in accessible_financial_sides(request.user) and can_view_sensitive_financials(request.user)
    if request.GET.get("bd_panel") or (locked_side == "BD" and can_bd_overview):
        return _bangladesh_center(request, locked_side)
    scoped = _operations_for_side(scope_finance_operations_for_user(FinanceOperation.objects.all(), request.user), locked_side)
    today = timezone.localdate()
    posted = Q(state=FinanceOperation.STATE_POSTED)
    funding = Q(operation_type=FinanceOperation.TYPE_ACCOUNT_TRANSFER, from_account__side="CA", to_account__side="BD")
    expressions = {
        "pending": Count("id", filter=Q(state=FinanceOperation.STATE_PENDING)),
        "approved": Count("id", filter=Q(state=FinanceOperation.STATE_APPROVED)),
        "evidence": Count("id", filter=Q(state=FinanceOperation.STATE_EVIDENCE_REQUIRED)),
        "today": Count("id", filter=Q(transaction_date=today)),
        "blocked": Count("id", filter=~Q(posting_error="")),
        "funding_pending": Count("id", filter=funding & Q(details__transfer_status="PENDING")),
        "funding_received": Count("id", filter=funding & Q(details__transfer_status="RECEIVED")),
        "funding_cancelled": Count("id", filter=funding & Q(details__transfer_status="CANCELLED")),
        "funding_legacy": Count("id", filter=funding & ~Q(details__has_key="transfer_status")),
    }
    for currency in ("CAD", "USD", "BDT"):
        expressions["received_" + currency] = Sum("total_amount", filter=posted & Q(currency=currency, operation_type=FinanceOperation.TYPE_CUSTOMER_PAYMENT))
        expressions["expenses_" + currency] = Sum("total_amount", filter=posted & Q(currency=currency, operation_type__in=(FinanceOperation.TYPE_COMPANY_EXPENSE, FinanceOperation.TYPE_UTILITY_BILL)))
    counts = scoped.aggregate(**expressions)
    invoices = scope_invoices_for_user(Invoice.objects.filter(is_archived=False).exclude(status="cancelled"), request.user)
    if locked_side == "CA":
        invoices = invoices.filter(Q(invoice_region="CA") | Q(invoice_region="", currency__in=("CAD", "USD")))
    elif locked_side == "BD":
        invoices = invoices.filter(Q(invoice_region="BD") | Q(invoice_region="", currency="BDT"))
    outstanding = invoices.filter(total_amount__gt=F("paid_amount")).aggregate(**{
        currency: Sum(F("total_amount") - F("paid_amount"), filter=Q(currency=currency)) for currency in ("CAD", "USD", "BDT")
    })
    card_slugs = COUNTRY_CENTER_SLUGS.get(locked_side, PRIMARY_CENTER_SLUGS)
    cards = [workflow for slug in card_slugs if can_submit_finance_operation(request.user, (workflow := WORKFLOW_BY_SLUG[slug])["operation_type"])]
    can_bank = can_view_bank_details(request.user)
    can_reports = can_view_financial_core(request.user)
    can_transfer = can_submit_finance_operation(request.user, FinanceOperation.TYPE_ACCOUNT_TRANSFER)
    def url(name, *args):
        value = reverse(name, args=args)
        return value + ("?side=" + locked_side if locked_side else "")
    actions = [
        ("receive", "Customer Payment", "wallet", "Record a partial or full payment against a customer invoice.", "Choose invoice", url("finance_operation_create", "customer-payment"), can_submit_finance_operation(request.user, FinanceOperation.TYPE_CUSTOMER_PAYMENT)),
        ("supplier", "Supplier Payment", "send", "Record money paid against an existing supplier bill.", "Record payment", url("finance_operation_create", "supplier-payment"), can_submit_finance_operation(request.user, FinanceOperation.TYPE_SUPPLIER_PAYMENT)),
        ("expense", "Business Expense", "receipt", "Record business costs and submit them for approval.", "Record expense", url("finance_operation_create", "expense"), can_submit_finance_operation(request.user, FinanceOperation.TYPE_COMPANY_EXPENSE)),
        ("bank", "Bank & Cash", "landmark", "Review account readiness and bank or cash transactions.", "Review accounts", "#bank-cash", can_bank),
        ("payroll", "Payroll", "users", "Record payroll costs through the existing approval workflow.", "Record payroll", url("finance_operation_create", "payroll"), can_submit_finance_operation(request.user, FinanceOperation.TYPE_PAYROLL)),
        ("approvals", "Pending Approvals", "list-checks", "Review evidence and authorize eligible transactions.", "Review approvals", url("finance_approval_center"), can_view_finance_approval_center(request.user)),
        ("reports", "Financial Reports", "chart-no-axes-combined", "Open existing reports with country and currency filters.", "View reports", "#financial-reports", can_reports),
        ("outstanding", "Outstanding Customer Balance", "file-clock", "Review unpaid invoices and their age by country and currency.", "View receivables", url("financial_core_ar_aging"), can_reports),
    ]
    actions.extend([
        ('transfer', 'International Money Transfer', 'arrow-left-right', 'Track sending and receiving amounts, fees and money in transit. Posting remains disabled.', 'Track transfer', url('finance_operation_create', 'money-transfer'), can_transfer),
        ('opening', 'Opening Balance Setup', 'clipboard-check', 'Prepare verified December 31 closing balances for January 1, 2027. No automatic posting.', 'Prepare balances', reverse('finance_operations_center') + '?setup=opening', can_create_financial_adjustment(request.user)),
    ])
    primary_actions = [dict(key=k, title=t, icon=i, description=d, button=b, url=u) for k,t,i,d,b,u,allowed in actions if allowed]
    for card in primary_actions:
        if card["key"] == "bank" and not getattr(settings, "FINANCIAL_BANK_TRACKING_ENABLED", False):
            card["notice"] = "Activation pending"
    bank_states = []
    if can_bank:
        from crm.services.chart_of_accounts import STEP9_INSTRUMENTS, STEP9_INSTRUMENT_KEYS
        rows = scope_bank_accounts_for_user(CashBankAccount.objects.filter(gl_account__system_key__in=STEP9_INSTRUMENT_KEYS), request.user).values("gl_account__system_key", "gl_account__code", "gl_account__account_type", "gl_account__subtype", "gl_account__is_active", "is_active", "side", "currency", "kind")
        configured = {row["gl_account__system_key"]: row for row in rows}
        for code, key, name, kind, side, currency in STEP9_INSTRUMENTS:
            if side not in accessible_financial_sides(request.user) or locked_side and side != locked_side:
                continue
            purpose = f'{side} / {currency} — separate native balance; verification pending'
            row = configured.get(key)
            active = bool(row and row["is_active"] and row["gl_account__is_active"] and row["gl_account__account_type"] == "ASSET" and row["gl_account__subtype"] == ("CASH" if kind == "CASH" else "BANK") and row["side"] == side and row["currency"] == currency and row["kind"] == kind and row["gl_account__code"] == code and getattr(settings, "FINANCIAL_BANK_TRACKING_ENABLED", False))
            bank_states.append(dict(name=name, code=row["gl_account__code"] if row else code, purpose=purpose, status="Available for eligible transactions" if active else "Inactive — verification required" if row else "Not configured", active=active))
    recent = _operations_for_side(scope_finance_operations_for_user(annotate_financial_reference(FinanceOperation.objects.select_related("customer", "supplier", "invoice")), request.user), locked_side).order_by("-created_at")[:8]
    setup = _setup_snapshot()
    bank_slugs = {"bank-deposit", "bank-withdrawal", "cash-deposit", "cash-withdrawal", "bank-fee"}
    return render(request, "crm/finance_operations/center.html", _common(request,
        can_bd_overview=can_bd_overview, primary_actions=primary_actions, cards=cards,
        can_prepare_balances=can_create_financial_adjustment(request.user),
        advanced_cards=[card for card in cards if card["slug"] not in bank_slugs | {"customer-payment", "expense", "money-transfer", "supplier-payment", "payroll"}],
        bank_cards=[card for card in cards if card["slug"] in bank_slugs],
        counts=counts, recent=recent, today=today, setup=setup,
        setup_required=not all(setup[key] for key in ("financial_accounts", "expense_categories", "cash_bank_accounts", "suppliers")),
        can_manage_setup=can_manage_financial_transactions(request.user),
        can_view_reports=can_reports, can_transfer=can_transfer,
        show_advanced=_can_use_finance_advanced(request.user), bank_states=bank_states,
        bank_tracking_active=bool(getattr(settings, "FINANCIAL_BANK_TRACKING_ENABLED", False)),
        factory_tracking_active=bool(getattr(settings, "FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED", False)),
        intercompany_posting_active=bool(getattr(settings, "FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED", False)),
        currency_rows=[dict(currency=c, received=counts["received_" + c] or Decimal("0"), outstanding=outstanding[c] or Decimal("0"), expenses=counts["expenses_" + c] or Decimal("0")) for c in ("CAD", "USD", "BDT")],
        locked_side=locked_side, country_name={"CA": "Canada", "BD": "Bangladesh"}.get(locked_side, ""),
    ))


def _form_for_request(request, workflow, *, bind=True, locked_side="", initial=None):
    form_class = FORM_BY_TYPE[workflow["operation_type"]]
    data = None
    if bind and request.method == "POST":
        data = request.POST.copy()
        if locked_side:
            data["side"] = locked_side
    kwargs = {
        "data": data,
        "files": request.FILES or None if bind else None,
        "user": request.user,
        "workflow": workflow,
        "locked_side": locked_side,
        "initial": initial,
    }
    if form_class is MoneyTransferOperationForm:
        kwargs['setup_tracking'] = not bool(request.GET.get('draft')) or bool((initial or {}).get('setup_tracking_only'))
    if form_class is CustomerAdjustmentOperationForm:
        kwargs["initial_kind"] = workflow["operation_type"]
    return form_class(**kwargs)


def _draft_form_initial(operation):
    saved = operation.details.get("_draft_form_values") if operation else None
    if saved:
        return {**saved, 'setup_tracking_only': bool(operation.details.get('setup_tracking_only'))}
    if not operation:
        return None
    return {
        "transaction_date": operation.transaction_date,
        "side": operation.side,
        "currency": operation.currency,
        "rate_to_cad": operation.rate_to_cad,
        "rate_to_bdt": operation.rate_to_bdt,
        "reference": operation.reference,
        "business_purpose": operation.business_purpose,
        "notes": operation.notes,
    }


def _draft_for_request(request, workflow):
    raw_id = request.POST.get("draft_id") if request.method == "POST" else request.GET.get("draft")
    if not raw_id:
        return None
    try:
        draft_id = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise Http404("Finance draft not found.") from exc
    draft = _get_operation(request, draft_id)
    if draft.state != FinanceOperation.STATE_DRAFT or draft.operation_type != workflow["operation_type"]:
        raise Http404("Finance draft not found.")
    if draft.created_by_id != request.user.pk and not can_manage_financial_transactions(request.user):
        raise Http404("Finance draft not found.")
    return draft


def _utility_context(request, form, *, locked_side=""):
    utility_type = form.data.get("utility_type") if form.is_bound else None
    if not utility_type:
        return {"utility_history": [], "utility_budgets": []}
    history = scope_finance_operations_for_user(FinanceOperation.objects.all(), request.user).filter(
        operation_type=FinanceOperation.TYPE_UTILITY_BILL,
        details__utility_type=utility_type,
    ).exclude(state=FinanceOperation.STATE_REJECTED)
    if locked_side:
        history = history.filter(side=locked_side)
    history = history.order_by("-transaction_date")[:12]
    account_key = UTILITY_ACCOUNT_KEYS.get(utility_type)
    budget_sides = Q(side=locked_side) | Q(side="") if locked_side else (
        Q(side__in=accessible_financial_sides(request.user)) | Q(side="")
    )
    budgets = FinancialBudget.objects.filter(
        budget_sides, account__system_key=account_key
    ).select_related("account").order_by(
        "-year", "-month"
    )[:12]
    return {"utility_history": history, "utility_budgets": budgets}


@require_http_methods(["GET", "POST"])
@require_financial_permission("operations")
def finance_operation_create(request, workflow_slug):
    try:
        workflow = workflow_definition(workflow_slug)
    except FinanceOperationError as exc:
        raise Http404(str(exc)) from exc
    if not can_submit_finance_operation(request.user, workflow["operation_type"]):
        raise Http404("Finance workflow not found.")
    editing_draft = _draft_for_request(request, workflow)
    if editing_draft and workflow["operation_type"] == FinanceOperation.TYPE_CUSTOMER_PAYMENT and editing_draft.details.get("invoice_payment_entry"):
        return redirect(reverse("invoice_payment_add", args=[editing_draft.invoice_id]) + f"?draft={editing_draft.pk}")
    locked_side = _requested_side(request)
    if editing_draft:
        if locked_side and editing_draft.side != locked_side:
            raise PermissionDenied("The draft belongs to a different business side.")
        locked_side = editing_draft.side
    if workflow["operation_type"] == FinanceOperation.TYPE_CUSTOMER_PAYMENT and not editing_draft:
        # New receipts have one entry screen. Existing drafts remain editable so
        # previously recorded work and its audit history are never discarded.
        invoice_id = request.POST.get("invoice") or request.GET.get("invoice")
        if invoice_id:
            if not str(invoice_id).isdigit():
                raise Http404("Invoice not found.")
            invoices = scope_invoices_for_user(Invoice.objects.all(), request.user)
            invoice = get_object_or_404(invoices, pk=invoice_id)
            if locked_side:
                from crm.views_invoice import _invoice_region
                if _invoice_region(invoice) != locked_side:
                    raise Http404("Invoice not found.")
            messages.info(request, "Record this payment on the invoice. It will await Finance verification.")
            return redirect("invoice_payment_add", pk=invoice.pk)
        messages.info(request, "Choose the customer invoice, then select Record payment.")
        target = reverse("invoice_list")
        return redirect(f"{target}?side={locked_side}" if locked_side else target)
    can_manage_categories = (
        workflow["operation_type"] == FinanceOperation.TYPE_COMPANY_EXPENSE
        and can_manage_financial_transactions(request.user)
    )
    category_post = request.method == "POST" and request.POST.get("action") == "category"
    category_form = ExpenseCategoryForm(
        request.POST if category_post else None,
        prefix="category",
        user=request.user,
    ) if can_manage_categories else None
    if category_post and category_form and category_form.is_valid():
        category = category_form.save(commit=False)
        category.created_by = category.modified_by = request.user
        category.change_reason = "Created from Finance Operations Center"
        category.save()
        messages.success(request, f"Expense category {category.name} created.")
        target = reverse("finance_operation_create", kwargs={"workflow_slug": workflow_slug})
        return redirect(f"{target}?side={locked_side}" if locked_side else target)
    form = _form_for_request(
        request,
        workflow,
        bind=not category_post,
        locked_side=locked_side,
        initial=_draft_form_initial(editing_draft),
    )
    missing_document_confirmation = False
    if request.method == "POST" and form.is_valid():
        action = request.POST.get("action") or "submit"
        if getattr(form, 'setup_tracking', False) and action != 'draft':
            form.add_error(None, 'Prepared transfers can be saved as drafts only. Posting and activation await accountant confirmation.')
            action = 'blocked'
        if action not in {"draft", "submit"}:
            form.add_error(None, "Please choose Save Draft or Submit for Approval.")
        else:
            uploaded_document = form.cleaned_data.get("supporting_document")
            has_existing_document = bool(editing_draft and editing_draft.document_count)
            if (
                action == "submit"
                and not uploaded_document
                and not has_existing_document
                and request.POST.get("confirm_missing_document") != "yes"
            ):
                missing_document_confirmation = True
            else:
                try:
                    with transaction.atomic():
                        candidate = form.build_operation()
                        if locked_side and candidate.side != locked_side:
                            raise ValidationError("The business side is locked for this transaction.")
                        candidate.details["_draft_form_values"] = form.draft_form_values()
                        if action == "draft" or editing_draft:
                            operation = save_draft_operation(
                                candidate,
                                actor=request.user,
                                existing=editing_draft,
                            )
                        else:
                            operation = candidate
                        if action == "submit":
                            operation = submit_operation(operation, actor=request.user)
                        _attach_document(
                            operation,
                            uploaded_document,
                            actor=request.user,
                            description=f"{workflow['title']} evidence",
                        )
                    if action == "draft":
                        messages.success(request, "Draft saved successfully.")
                    else:
                        messages.success(
                            request,
                            f"{operation.operation_number} submitted for approval. No journal was posted.",
                        )
                    return redirect("finance_operation_detail", pk=operation.pk)
                except (FinanceOperationError, ValidationError, ValueError, IntegrityError) as exc:
                    form.add_error(None, str(exc))
    recent = _operation_queryset(request).filter(operation_type=workflow["operation_type"])
    if locked_side:
        recent = _operations_for_side(recent, locked_side)
    recent = recent.order_by("-created_at")[:10]
    context = (
        _utility_context(request, form, locked_side=locked_side)
        if workflow["operation_type"] == FinanceOperation.TYPE_UTILITY_BILL else {}
    )
    if request.method == "GET" and workflow["operation_type"] == FinanceOperation.TYPE_COMPANY_EXPENSE:
        # Reuse Step 2D display batching for the existing dropdowns. Bound forms
        # keep their original querysets and always validate current permissions.
        from django import forms
        from crm.services.platform_tools import display_rows_subquery, display_rows
        choices = {f"choice_{i}_{name}": field for i, current in enumerate((form, category_form)) if current is not None
                   for name, field in current.fields.items() if isinstance(field, forms.ModelChoiceField)}
        loaded = get_user_model().objects.filter(pk=request.user.pk).annotate(**{
            name: display_rows_subquery(field.queryset) for name, field in choices.items()
        }).first()
        for name, field in choices.items():
            rows = display_rows(getattr(loaded, name), field.queryset.model, annotations=field.queryset.query.annotations)
            if isinstance(field, ExpenseCategoryChoiceField):
                field._display_choice_rows = rows
                field.choices = list(field.iterator(field))
            else:
                iterator = field.iterator(field)
                field.choices = ([('', field.empty_label)] if field.empty_label is not None else []) + [iterator.choice(row) for row in rows]
    context.update(
        workflow=workflow,
        form=form,
        form_sections=_form_sections(form, workflow["operation_type"]),
        recent=recent,
        category_form=category_form,
        can_manage_categories=can_manage_categories,
        locked_side=locked_side,
        country_name={"CA": "Canada", "BD": "Bangladesh"}.get(locked_side, ""),
        other_side="BD" if locked_side == "CA" else "CA",
        can_switch_side=bool(
            locked_side
            and accessible_financial_sides(request.user) == {"CA", "BD"}
            and _can_use_finance_advanced(request.user)
        ),
        can_view_form_advanced=_can_use_finance_advanced(request.user),
        can_manage_setup=can_manage_financial_transactions(request.user),
        editing_draft=editing_draft,
        missing_document_confirmation=missing_document_confirmation,
    )
    return render(request, "crm/finance_operations/form.html", _common(request, **context))


@require_financial_permission("operations")
def finance_operation_detail(request, pk):
    operation = _get_operation(request, pk)
    content_type = ContentType.objects.get_for_model(operation, for_concrete_model=False)
    audit_events = FinancialAuditEvent.objects.filter(
        content_type=content_type, object_id=operation.pk
    ).select_related("actor__employee_profile").order_by("-created_at")
    for event in audit_events:
        event.display_action = AUDIT_ACTION_LABELS.get(event.action, event.action.replace("_", " ").title())
    can_edit_draft = bool(
        operation.state == FinanceOperation.STATE_DRAFT
        and operation.transfer_receipt_status != "CANCELLED"
        and can_submit_finance_operation(request.user, operation.operation_type)
        and (
            operation.created_by_id == request.user.pk
            or can_manage_financial_transactions(request.user)
        )
    )
    return render(
        request,
        "crm/finance_operations/detail.html",
        _common(
            request,
            operation=operation,
            audit_events=audit_events,
            evidence_form=FinancialEvidenceUploadForm(),
            can_review=can_review_finance_operation(request.user, operation),
            is_self_approved=bool(
                operation.approved_by_id
                and operation.approved_by_id in {operation.created_by_id, operation.submitted_by_id}
            ),
            can_edit_draft=can_edit_draft,
            operation_workflow=WORKFLOW_BY_TYPE[operation.operation_type],
            can_attach=(
                operation.state in {
                    FinanceOperation.STATE_DRAFT,
                    FinanceOperation.STATE_PENDING,
                    FinanceOperation.STATE_EVIDENCE_REQUIRED,
                }
                and (
                    operation.created_by_id == request.user.pk
                    or operation.submitted_by_id == request.user.pk
                    or can_review_finance_operation(request.user, operation)
                )
            ),
        ),
    )


@require_POST
@require_financial_permission("operations")
def finance_operation_evidence(request, pk):
    operation = _get_operation(request, pk)
    allowed = (
        operation.state in {
            FinanceOperation.STATE_DRAFT,
            FinanceOperation.STATE_PENDING,
            FinanceOperation.STATE_EVIDENCE_REQUIRED,
        }
        and (
            operation.created_by_id == request.user.pk
            or operation.submitted_by_id == request.user.pk
            or can_review_finance_operation(request.user, operation)
        )
    )
    if not allowed:
        raise Http404("Finance operation not found.")
    form = FinancialEvidenceUploadForm(request.POST, request.FILES)
    if form.is_valid():
        _attach_document(
            operation,
            form.cleaned_data["evidence"],
            actor=request.user,
            description=form.cleaned_data["description"],
        )
        messages.success(request, "Supporting evidence attached.")
    else:
        messages.error(request, form.errors.as_text())
    return redirect("finance_operation_detail", pk=operation.pk)


@require_financial_permission("operations")
def finance_approval_center(request):
    if not can_view_finance_approval_center(request.user):
        raise Http404("Finance approval center not found.")
    rows = scope_finance_operations_for_approval(
        FinanceOperation.objects.select_related(
            "department", "created_by__employee_profile", "submitted_by__employee_profile", "customer", "supplier"
        ).annotate(document_count=_document_count()),
        request.user,
    ).filter(state__in=(FinanceOperation.STATE_PENDING, FinanceOperation.STATE_EVIDENCE_REQUIRED))
    rows = annotate_financial_reference(rows)
    query = (request.GET.get("q") or "").strip()
    if query:
        rows = rows.filter(Q(display_reference__icontains=query) | Q(operation_number__icontains=query) | Q(reference__icontains=query))
    summary_rows = rows
    filters = {
        "side": "side",
        "currency": "currency",
        "operation_type": "operation_type",
        "risk": "risk_level",
        "state": "state",
    }
    for parameter, field_name in filters.items():
        value = (request.GET.get(parameter) or "").strip()
        if value:
            rows = rows.filter(**{field_name: value})
    department = (request.GET.get("department") or "").strip()
    if department:
        rows = rows.filter(department_id=department)
    department_rows = Department.objects.filter(pk__in=rows.values("department_id")).order_by("name")
    if connection.vendor == "sqlite":
        loaded, counts = _financial_display_bundle(request, {"departments": department_rows}, {
            "total": rows, "pending": summary_rows.filter(state=FinanceOperation.STATE_PENDING),
            "returned": summary_rows.filter(state=FinanceOperation.STATE_EVIDENCE_REQUIRED)})
        paginator, number, selected = _prepared_page(rows.order_by("-risk_level", "transaction_date", "id"), counts["total"], request.GET.get("page"))
        content, _ = _financial_display_bundle(request, {"rows": selected})
        page = Page(content["rows"], number, paginator)
        departments, status_counts = loaded["departments"], counts
    else:
        status_counts = summary_rows.aggregate(pending=Count("pk", filter=Q(state=FinanceOperation.STATE_PENDING)), returned=Count("pk", filter=Q(state=FinanceOperation.STATE_EVIDENCE_REQUIRED)))
        page = Paginator(rows.order_by("-risk_level", "transaction_date", "id"), 50).get_page(request.GET.get("page"))
        departments = department_rows
    return render(
        request,
        "crm/finance_operations/approvals.html",
        _common(
            request,
            page=page,
            operation_types=FinanceOperation.TYPE_CHOICES,
            departments=departments,
            selected_filters=request.GET,
            page_query=_query_without(request, "page"),
            pending_count=status_counts["pending"],
            returned_count=status_counts["returned"],
        ),
    )


@require_http_methods(["GET", "POST"])
@require_financial_permission("operations")
def finance_operation_review(request, pk, action):
    operation = _get_operation(request, pk)
    if not can_review_finance_operation(request.user, operation):
        raise Http404("Finance operation not found.")
    action = action.upper()
    if action not in {"APPROVE", "REJECT", "EVIDENCE_REQUIRED"}:
        raise Http404("Unknown review action.")
    requires_self_approval_confirmation = bool(
        action == "APPROVE"
        and request.user.pk in {operation.created_by_id, operation.submitted_by_id}
        and has_final_finance_approval_authority(request.user)
    )
    if request.method == "POST":
        notes = (request.POST.get("notes") or "").strip()
        try:
            operation = review_operation(
                operation,
                actor=request.user,
                action=action,
                notes=notes,
                confirm_self_approval=request.POST.get("confirm_self_approval") == "yes",
            )
        except (FinanceOperationError, ValueError, ValidationError) as exc:
            messages.error(request, str(exc))
        except Exception as exc:
            if operation.operation_type != FinanceOperation.TYPE_CUSTOMER_PAYMENT:
                raise
            # review_operation rolls verification and posting back together.
            logger.exception(
                "Customer payment verification failed; transaction rolled back",
                extra={"finance_operation_id": operation.pk},
            )
            messages.error(request, f"Payment review failed. No payment was posted or balance changed: {exc}")
        else:
            if action == "APPROVE":
                if operation.state == FinanceOperation.STATE_POSTED:
                    messages.success(request, "Payment verified and posted successfully.")
                elif has_final_finance_approval_authority(request.user):
                    try:
                        operation = post_operation(operation, actor=request.user)
                    except (FinanceOperationWritesDisabled, FinanceOperationError, ValidationError, ValueError) as exc:
                        operation.refresh_from_db()
                        messages.warning(
                            request,
                            f"Transaction approved. Posting is waiting: {exc}",
                        )
                    except Exception as exc:
                        logger.exception(
                            "Unexpected Financial Core blocker after Finance approval",
                            extra={"finance_operation_id": operation.pk},
                        )
                        operation.refresh_from_db()
                        messages.warning(
                            request,
                            f"Transaction approved. Posting is waiting: {exc}",
                        )
                    else:
                        messages.success(request, "Transaction approved and posted successfully.")
                else:
                    messages.success(request, "Transaction approved successfully.")
            elif action == "EVIDENCE_REQUIRED":
                messages.success(request, "Transaction returned for more information.")
            else:
                messages.success(request, "Transaction rejected.")
            return redirect("finance_operation_detail", pk=operation.pk)
    return render(
        request,
        "crm/finance_operations/confirm.html",
        _common(
            request,
            operation=operation,
            action=action,
            mode="review",
            requires_self_approval_confirmation=requires_self_approval_confirmation,
        ),
    )


@require_financial_permission("operations")
def finance_posting_preview(request, pk):
    operation = _get_operation(request, pk)
    return render(
        request,
        "crm/finance_operations/posting_preview.html",
        _common(request, operation=operation, preview=operation.posting_preview),
    )


@require_http_methods(["GET", "POST"])
@require_financial_permission("operations")
def finance_operation_post(request, pk):
    operation = _get_operation(request, pk)
    if not can_post_finance_operation(request.user):
        raise Http404("Finance operation not found.")
    if request.method == "POST":
        try:
            operation = post_operation(operation, actor=request.user)
            messages.success(request, f"{operation.operation_number} posted to the General Ledger.")
            return redirect("finance_operation_detail", pk=operation.pk)
        except FinanceOperationWritesDisabled as exc:
            messages.error(request, str(exc))
            return redirect("finance_operation_detail", pk=operation.pk)
        except (FinanceOperationError, ValidationError, ValueError) as exc:
            messages.error(request, f"Posting failed safely: {exc}")
            return redirect("finance_operation_detail", pk=operation.pk)
    return render(
        request,
        "crm/finance_operations/confirm.html",
        _common(request, operation=operation, action="POST", mode="post"),
    )


@require_financial_permission("operations")
def finance_today_activity(request):
    scoped = _operation_queryset(request)
    rows = scoped
    query = (request.GET.get("q") or "").strip()
    if query:
        rows = rows.filter(Q(display_reference__icontains=query) | Q(operation_number__icontains=query) | Q(reference__icontains=query))
    selected_date = parse_date(request.GET.get("date", "")) or timezone.localdate()
    filters = {
        "side": "side",
        "currency": "currency",
        "operation_type": "operation_type",
        "department": "department_id",
        "user": "submitted_by_id",
    }
    for parameter, field_name in filters.items():
        value = (request.GET.get(parameter) or "").strip()
        if value:
            rows = rows.filter(**{field_name: value})
    filtered_scope = rows
    dated_rows = rows.filter(
        Q(created_at__date=selected_date)
        | Q(approved_at__date=selected_date)
        | Q(posted_at__date=selected_date)
        | Q(posting_attempted_at__date=selected_date)
    ).distinct()
    rows = dated_rows if not query or request.GET.get("date") else rows
    audit_rows = FinancialAuditEvent.objects.filter(
        content_type__app_label="crm", content_type__model="financeoperation",
        object_id__in=filtered_scope.values("pk"), created_at__date=selected_date,
    ).select_related("actor__employee_profile").order_by("-created_at", "-id")
    departments = Department.objects.filter(pk__in=scoped.exclude(department_id=None).values("department_id")).order_by("name")
    users = get_user_model().objects.filter(pk__in=scoped.exclude(submitted_by_id=None).values("submitted_by_id")).order_by("first_name", "last_name", "username")
    pending = scope_finance_operations_for_approval(FinanceOperation.objects.filter(state=FinanceOperation.STATE_PENDING), request.user)
    if connection.vendor == "sqlite":
        options, counts = _financial_display_bundle(request, {"departments": departments, "users": users},
            {"total": rows, "audit_total": audit_rows, "pending": pending})
        paginator, number, selected = _prepared_page(rows.order_by("-created_at"), counts["total"], request.GET.get("page"))
        audit_paginator, audit_number, selected_audit = _prepared_page(audit_rows, counts["audit_total"], request.GET.get("audit_page"))
        content, _ = _financial_display_bundle(request, {"rows": selected, "audits": selected_audit})
        page, audit_page = Page(content["rows"], number, paginator), Page(content["audits"], audit_number, audit_paginator)
        departments, users = options["departments"], options["users"]
        pending_count = counts["pending"]
    else:
        page = Paginator(rows.order_by("-created_at"), 50).get_page(request.GET.get("page"))
        audit_page = Paginator(audit_rows, 50).get_page(request.GET.get("audit_page"))
        pending_count = pending.count()
    return render(
        request,
        "crm/finance_operations/activity.html",
        _common(
            request,
            page=page,
            audit_page=audit_page,
            pending_count=pending_count,
            selected_date=selected_date if not query or request.GET.get("date") else None,
            operation_types=FinanceOperation.TYPE_CHOICES,
            departments=departments,
            users=users,
            selected_filters=request.GET,
            page_query=_query_without(request, "page"),
            audit_page_query=_query_without(request, "audit_page"),
        ),
    )
