from collections import defaultdict
from decimal import Decimal

from django.db import connection
from django.db.models import Count, F, Q, Sum, Value
from django.utils import timezone

from crm.models import AccountingEntry, Invoice, ProductionOrder, QuickCosting, Shipment
from crm.services.ceo_briefing_metrics import (
    open_invoice_balance_queryset,
)
from crm.services.opportunity_stage_audit import build_workflow_integrity_dashboard_metrics
from crm.services.sales_attribution import build_ceo_sales_kpis


CURRENCIES = ("CAD", "USD", "BDT")
ACTIVE_PRODUCTION_STATUSES = {
    "planning",
    "pattern",
    "sample_development",
    "sample_sent",
    "approved",
    "fabric_sourcing",
    "cutting",
    "sewing",
    "printing",
    "finishing",
    "qc",
    "packing",
    "ready_to_ship",
    "on_hold",
}
PROFIT_EXPENSE_TYPES = {"COGS", "EXPENSE", "TAX", "OTHER"}


def modern_financial_summary(user, *, today, start_date=None, end_date=None):
    """Bounded native-currency presentation of existing invoices and posted GL.

    No currency conversion, synthetic balance, new posting or change to P&L.
    Unassigned legacy invoice regions stay unassigned, never inferred from money.
    """
    from crm.services.financial_permissions import accessible_financial_sides, scope_invoices_for_user
    from crm.services.financial_reporting import bangladesh_center_lines, ReportFilters
    from crm.services.historical_dates import with_invoice_reporting_date

    sides = accessible_financial_sides(user)
    month_start = start_date or today.replace(day=1)
    period_end = end_date or today
    invoices = with_invoice_reporting_date(scope_invoices_for_user(
        Invoice.objects.filter(is_archived=False).exclude(status="cancelled"), user))
    monthly = Q(_invoice_reporting_date__range=(month_start, period_end), status__in=("sent", "partial", "paid"))
    rows = invoices.values("invoice_region", "currency").annotate(
        sales=Sum("total_amount", filter=monthly),
        invoice_count=Count("id", filter=monthly),
        outstanding=Sum(F("total_amount") - F("paid_amount"), filter=Q(total_amount__gt=F("paid_amount"))),
    ).order_by()
    countries = {side: {"side": side, "name": {"CA": "Canada", "BD": "Bangladesh"}[side], "rows": {}} for side in ("CA", "BD") if side in sides}
    unassigned = {"side": "", "name": "Unassigned historical region", "rows": {}}
    for row in rows:
        currency = row["currency"]
        if currency not in CURRENCIES:
            continue
        bucket = countries.get(row["invoice_region"], unassigned)
        bucket["rows"][currency] = {"currency": currency, "sales": row["sales"] or Decimal("0"),
            "invoice_count": row["invoice_count"], "outstanding": row["outstanding"] or Decimal("0"),
            "revenue": None, "expenses": None}
    lines = bangladesh_center_lines(ReportFilters(start_date=month_start, end_date=period_end)).filter(journal__side__in=sides)
    for row in lines.values("journal__side", "journal__currency").annotate(
        revenue=Sum(F("native_credit") - F("native_debit"), filter=Q(account__account_type="REVENUE")),
        expenses=Sum(F("native_debit") - F("native_credit"), filter=Q(account__account_type__in=("COGS", "OPERATING_EXPENSE", "OTHER_EXPENSE"))),
        production_cost=Sum(F("native_debit") - F("native_credit"), filter=Q(account__account_type="COGS")),
        operating_cost=Sum(F("native_debit") - F("native_credit"), filter=Q(account__account_type__in=("OPERATING_EXPENSE", "OTHER_EXPENSE"))),
    ).order_by():
        currency = row["journal__currency"]
        if currency not in CURRENCIES:
            continue
        record = countries[row["journal__side"]]["rows"].setdefault(currency,
            {"currency": currency, "sales": Decimal("0"), "invoice_count": 0, "outstanding": Decimal("0")})
        record.update(revenue=row["revenue"], expenses=row["expenses"], production_cost=row["production_cost"],
            operating_cost=row["operating_cost"],
            recorded_result=(row["revenue"] or Decimal("0")) - (row["expenses"] or Decimal("0")),
            daily_operating_cost=(row["operating_cost"] / max(1, (period_end-month_start).days+1)) if row["operating_cost"] is not None else None)
    output = list(countries.values())
    if unassigned["rows"]:
        output.append(unassigned)
    for country in output:
        country["rows"] = [country["rows"][currency] for currency in CURRENCIES if currency in country["rows"]]
    return {"countries": output, "month_start": month_start, "period_end": period_end}


def modern_production_summary(queryset, today):
    from crm.services.production_operational_status import OPERATIONAL_ACTIVE_STATUSES, OPERATIONAL_STATUS_LABELS

    rows = list(queryset.filter(is_archived=False).values("operational_status").annotate(
        count=Count("id"),
        late=Count("id", filter=Q(bulk_deadline__lt=today, operational_status__in=OPERATIONAL_ACTIVE_STATUSES)
            & ~Q(status__in=("done", "closed_won", "closed_lost", "cancelled"))),
    ).order_by("operational_status"))
    total = sum(row["count"] for row in rows)
    for row in rows:
        row["label"] = OPERATIONAL_STATUS_LABELS.get(row["operational_status"], row["operational_status"].replace("_", " ").title())
        row["percent"] = round(100 * row["count"] / total) if total else 0
    return {"production_rows": rows, "production_total": total, "production_late": sum(row["late"] for row in rows)}


def modern_team_summary(today):
    """Read existing lead assignment and conversion states; no revenue attribution."""
    from crm.models import Lead
    from django.db.models.functions import Coalesce, NullIf
    from django.db.models import Value

    return list(Lead.objects.filter(is_archived=False, assigned_to__isnull=False,
        created_date__range=(today.replace(day=1), today)).annotate(
            employee_label=Coalesce(NullIf("assigned_to__employee_profile__display_name", Value("")), "assigned_to__username"))
        .values("assigned_to_id", "employee_label", "market").annotate(
            leads=Count("id"), converted=Count("id", filter=Q(lead_status="Converted")))
        .order_by("-leads", "assigned_to_id", "market")[:10])


def build_modern_ceo_context(user, *, today):
    from crm.services.operations_dashboard import _approval_summary
    from crm.services.financial_permissions import can_view_bank_details

    return {**modern_financial_summary(user, today=today),
            **modern_production_summary(ProductionOrder.objects.all(), today),
            "approvals": _approval_summary(user), "team_rows": modern_team_summary(today),
            "can_view_setup_finance": can_view_bank_details(user)}


def financial_setup_summary(user, *, start, end):
    """One batched read for the existing optional finance widget, never balances inferred from drafts."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import PermissionDenied
    from crm.models import CashBankAccount, SupplierBill, FinanceOperation, QuickCostingTimelineSnapshot
    from crm.services.financial_permissions import (accessible_financial_sides, can_view_bank_details,
        can_view_payroll_detail, scope_supplier_bills_for_user, scope_finance_operations_for_user)
    from crm.services.financial_reporting import _line_scope, ReportFilters
    from crm.services.platform_tools import display_rows_subquery, display_rows, display_values
    if not can_view_bank_details(user):
        raise PermissionDenied("Existing bank and financial reporting permission is required.")
    sides = accessible_financial_sides(user)
    banks = CashBankAccount.objects.filter(side__in=sides, gl_account__account_type='ASSET').select_related('gl_account').order_by('side', 'currency', 'name')
    payables = scope_supplier_bills_for_user(SupplierBill.objects.all(), user).filter(
        approval_status='APPROVED', bill_date__lte=end).values('side', 'currency').annotate(amount=Sum('remaining_amount')).order_by()
    salaries = _line_scope(ReportFilters(as_of_date=end)).filter(journal__side__in=sides,
        account__system_key='PAYROLL_PAYABLE').values('journal__side', 'journal__currency').annotate(
        amount=Sum(F('native_credit') - F('native_debit'))).order_by()
    funding = scope_finance_operations_for_user(FinanceOperation.objects.all(), user).filter(
        operation_type=FinanceOperation.TYPE_ACCOUNT_TRANSFER, from_account__side='CA', to_account__side='BD',
        transaction_date__range=(start, end)).exclude(state__in=('REJECTED', 'REVERSED')).values(
        'currency', 'details__transfer_status').annotate(amount=Sum('total_amount'), transfers=Count('pk')).order_by()
    costing_fields = ('quick_costing_id', 'source_default__side', 'quick_costing__currency', 'daily_cost_currency',
        'estimated_timeline_cost', 'actual_timeline_cost', 'estimated_profit', 'actual_profit')
    costing = QuickCostingTimelineSnapshot.objects.filter(source_default__side__in=sides,
        locked_at__isnull=False).values(*costing_fields).order_by('-locked_at', '-pk')[:25]
    packed = {'banks': display_rows_subquery(banks), 'payables': display_rows_subquery(payables, values=('side', 'currency', 'amount')),
        'funding': display_rows_subquery(funding, values=('currency', 'details__transfer_status', 'amount', 'transfers')),
        'costing': display_rows_subquery(costing, values=costing_fields)}
    if can_view_payroll_detail(user):
        packed['salaries'] = display_rows_subquery(salaries, values=('journal__side', 'journal__currency', 'amount'))
    payload = get_user_model().objects.filter(pk=user.pk).annotate(**packed).values(*packed).get()
    return {'setup_banks': display_rows(payload['banks'], CashBankAccount),
        'setup_payables': display_values(payload['payables'], payables),
        'setup_salaries': display_values(payload.get('salaries'), salaries),
        'setup_payroll_permitted': can_view_payroll_detail(user),
        'setup_costing': display_values(payload['costing'], costing),
        'setup_funding': display_values(payload['funding'], funding)}


def _decimal(value):
    return value if isinstance(value, Decimal) else Decimal(str(value or 0))


def _currency_rows(amounts=None):
    amounts = amounts or {}
    return [{"currency": currency, "amount": _decimal(amounts.get(currency))} for currency in CURRENCIES]


def _sum_by_currency(queryset, field_name):
    return {
        row["currency"]: _decimal(row["amount"])
        for row in queryset.values("currency").annotate(amount=Sum(field_name))
        if row.get("currency") in CURRENCIES
    }


def _cash_by_currency():
    amounts = defaultdict(Decimal)
    rows = (
        AccountingEntry.objects.exclude(main_type="TRANSFER")
        .exclude(status__iexact="CANCELLED")
        .values("currency", "direction")
        .annotate(amount=Sum("amount_original"))
    )
    for row in rows:
        currency = (row.get("currency") or "").upper()
        if currency not in CURRENCIES:
            continue
        amount = _decimal(row["amount"])
        amounts[currency] += amount if row["direction"] == AccountingEntry.DIR_IN else -amount
    return amounts


def _production_groups_and_broken_count(today):
    production_table = ProductionOrder._meta.db_table
    opportunity_table = "crm_opportunity"
    user_table = "auth_user"
    employee_profile_table = "crm_employeeprofile"
    active_placeholders = ", ".join(["%s"] * len(ACTIVE_PRODUCTION_STATUSES))
    sql = f"""
        SELECT
            prod.assigned_production_manager_id,
            COALESCE(
                NULLIF(profile.display_name, ''),
                NULLIF(TRIM(manager.first_name || ' ' || manager.last_name), ''),
                manager.username,
                'Unassigned'
            ) AS manager_label,
            COUNT(prod.id) AS total,
            SUM(CASE WHEN prod.operational_status IN ({active_placeholders}) THEN 1 ELSE 0 END) AS active,
            SUM(
                CASE
                    WHEN prod.bulk_deadline < %s
                     AND prod.operational_status IN ({active_placeholders})
                     AND prod.status NOT IN ('done', 'closed_won', 'closed_lost', 'cancelled')
                    THEN 1 ELSE 0
                END
            ) AS late,
            0 AS broken_count
        FROM {production_table} prod
        LEFT JOIN {user_table} manager
          ON manager.id = prod.assigned_production_manager_id
        LEFT JOIN {employee_profile_table} profile
          ON profile.user_id = prod.assigned_production_manager_id
        WHERE prod.is_archived = %s
        GROUP BY prod.assigned_production_manager_id, manager_label
        UNION ALL
        SELECT
            NULL AS assigned_production_manager_id,
            NULL AS manager_label,
            0 AS total,
            0 AS active,
            0 AS late,
            COUNT(opp.id) AS broken_count
        FROM {opportunity_table} opp
        WHERE opp.stage = %s
          AND NOT EXISTS (
              SELECT 1
              FROM {production_table} prod
              WHERE prod.opportunity_id = opp.id
          )
    """
    params = [
        *ACTIVE_PRODUCTION_STATUSES,
        today,
        *ACTIVE_PRODUCTION_STATUSES,
        False,
        "Production",
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    production_groups = []
    broken_count = 0
    for assigned_id, manager_label, total, active, late, row_broken_count in rows:
        if row_broken_count:
            broken_count += int(row_broken_count or 0)
            continue
        production_groups.append(
            {
                "assigned_production_manager_id": assigned_id,
                "manager_label": manager_label or "Unassigned",
                "total": int(total or 0),
                "active": int(active or 0),
                "late": int(late or 0),
            }
        )
    return production_groups, broken_count


def _revenue_profit_by_currency(month_start, today):
    revenue = defaultdict(Decimal)
    expenses = defaultdict(Decimal)
    rows = (
        AccountingEntry.objects.filter(date__range=(month_start, today))
        .exclude(main_type="TRANSFER")
        .exclude(status__iexact="CANCELLED")
        .values("currency", "direction", "main_type")
        .annotate(amount=Sum("amount_original"))
    )
    for row in rows:
        currency = (row.get("currency") or "").upper()
        if currency not in CURRENCIES:
            continue
        amount = _decimal(row["amount"])
        main_type = (row.get("main_type") or "").upper()
        if row["direction"] == AccountingEntry.DIR_IN and main_type == "INCOME":
            revenue[currency] += amount
        elif row["direction"] == AccountingEntry.DIR_OUT and main_type in PROFIT_EXPENSE_TYPES:
            expenses[currency] += amount
    profit = {currency: revenue[currency] - expenses[currency] for currency in CURRENCIES}
    return revenue, profit


def _cash_summary_queryset(month_start, today):
    return (
        AccountingEntry.objects.exclude(main_type="TRANSFER")
        .exclude(status__iexact="CANCELLED")
        .values("currency", "direction", "main_type")
        .annotate(
            amount=Sum("amount_original"),
            monthly_amount=Sum(
                "amount_original",
                filter=Q(date__range=(month_start, today)),
            ),
        )
    )

def _cash_revenue_profit_by_currency(month_start, today, *, rows=None):
    cash = defaultdict(Decimal)
    revenue = defaultdict(Decimal)
    expenses = defaultdict(Decimal)
    if rows is None:
        rows = _cash_summary_queryset(month_start, today)
    for row in rows:
        currency = (row.get("currency") or "").upper()
        if currency not in CURRENCIES:
            continue
        amount = _decimal(row["amount"])
        monthly_amount = _decimal(row["monthly_amount"])
        direction = row["direction"]
        main_type = (row.get("main_type") or "").upper()

        cash[currency] += amount if direction == AccountingEntry.DIR_IN else -amount
        if direction == AccountingEntry.DIR_IN and main_type == "INCOME":
            revenue[currency] += monthly_amount
        elif direction == AccountingEntry.DIR_OUT and main_type in PROFIT_EXPENSE_TYPES:
            expenses[currency] += monthly_amount

    profit = {currency: revenue[currency] - expenses[currency] for currency in CURRENCIES}
    return cash, revenue, profit


def quick_revision_aggregates():
    return {
        "total_active_revisions": Count("id", filter=~Q(status__in=QuickCosting.INACTIVE_REPORTING_STATUSES)),
        "superseded_revisions": Count("id", filter=Q(status=QuickCosting.STATUS_SUPERSEDED)),
        "recalled_revisions": Count("id", filter=Q(status=QuickCosting.STATUS_RECALLED)),
    }


def _executive_summary_rows(today, month_start, live_invoices):
    """Batch independent display summaries; retain existing scopes and formulas.

    Reuses the existing SQLite display adapter. There is no shared result cache,
    permission change, write, or join between independently aggregated balances.
    """
    import json
    from crm.services.ceo_approval_queue import build_ceo_approval_queue_querysets
    from crm.services.local_sewing import production_business_aggregates
    from crm.services.platform_tools import display_rows_subquery, display_values, display_rows

    def aggregate_rows(queryset, expressions):
        return queryset.order_by().values(_summary=Value(1)).annotate(**expressions).values(*expressions)

    approvals = build_ceo_approval_queue_querysets()
    querysets = {
        "ar": open_invoice_balance_queryset(live_invoices).values("currency").annotate(amount=Sum("briefing_balance")),
        "ap": AccountingEntry.objects.filter(direction=AccountingEntry.DIR_OUT).exclude(main_type="TRANSFER")
            .exclude(Q(status__iexact="PAID") | Q(status__iexact="CANCELLED") | Q(status__iexact="VOID"))
            .values("currency").annotate(amount=Sum("amount_original")),
        "cash": _cash_summary_queryset(month_start, today),
        "advanced_approvals": aggregate_rows(approvals.advanced_qs, {"count": Count("pk")}),
        "quick_approvals": aggregate_rows(approvals.quick_qs, {"count": Count("pk")}),
        "business": aggregate_rows(ProductionOrder.objects.filter(is_archived=False), production_business_aggregates()),
        "revisions": aggregate_rows(QuickCosting.objects.all(), quick_revision_aggregates()),
        "shipments": Shipment.objects.filter(ship_date__gte=today).exclude(status__in=["delivered", "cancelled"])
            .select_related("order", "customer").order_by("ship_date", "id")[:8],
    }
    compiler = Invoice.objects.all().query.get_compiler(connection=connection)
    fragments, params = [], []
    for name, queryset in querysets.items():
        fields = None if name == "shipments" else list(queryset.query.selected)
        sql, arguments = compiler.compile(display_rows_subquery(queryset, values=fields))
        fragments.append(sql)
        params.extend(arguments)
    with connection.cursor() as cursor:
        cursor.execute("SELECT " + ", ".join(fragments), params)
        payloads = cursor.fetchone()
    return {name: (display_rows(json.loads(payload), Shipment) if name == "shipments"
                   else display_values(json.loads(payload), querysets[name]))
            for name, payload in zip(querysets, payloads)}


def build_ceo_executive_context():
    today = timezone.localdate()
    month_start = today.replace(day=1)
    live_invoices = Invoice.objects.filter(is_archived=False).exclude(status="cancelled")

    sales_kpis = build_ceo_sales_kpis(today)
    summary = _executive_summary_rows(today, month_start, live_invoices)
    outstanding_ar = {(row["currency"] or "CAD").upper(): row["amount"] for row in summary["ar"]}
    outstanding_ap = {row["currency"]: row["amount"] for row in summary["ap"] if row["currency"] in CURRENCIES}
    current_cash, revenue, profit = _cash_revenue_profit_by_currency(month_start, today, rows=summary["cash"])

    production_groups, broken_production_states = _production_groups_and_broken_count(today)
    workflow_integrity_metrics = build_workflow_integrity_dashboard_metrics()
    production = {
        key: sum(int(row[key] or 0) for row in production_groups)
        for key in ("total", "active", "late")
    }
    pending_approvals = sum(summary[key][0]["count"] for key in ("advanced_approvals", "quick_approvals"))

    top_production_managers = [
        {
            "assigned_production_manager_id": row["assigned_production_manager_id"],
            "label": row["manager_label"],
            "count": int(row["total"] or 0),
        }
        for row in sorted(
            (row for row in production_groups if row["assigned_production_manager_id"]),
            key=lambda row: (-int(row["total"] or 0), row["assigned_production_manager_id"]),
        )[:5]
    ]

    upcoming_shipments = summary["shipments"]
    from crm.services.local_sewing import summarize_production_business_models
    production_business = summarize_production_business_models(totals=summary["business"][0])

    return {
        **production_business,
        "local_sewing_summary": production_business["local_sewing"],
        "quick_revision_metrics": summary["revisions"][0],
        "today": today,
        "month_start": month_start,
        "today_sales": sales_kpis["today_sales"],
        "monthly_sales": sales_kpis["monthly_sales"],
        "outstanding_ar": _currency_rows(outstanding_ar),
        "outstanding_ap": _currency_rows(outstanding_ap),
        "current_cash": _currency_rows(current_cash),
        "revenue_by_currency": _currency_rows(revenue),
        "profit_by_currency": _currency_rows(profit),
        "open_pipeline_count": sales_kpis["open_pipeline_count"],
        "open_pipeline_rows": sales_kpis["open_pipeline_rows"],
        "awaiting_payment_count": workflow_integrity_metrics["awaiting_payment_count"],
        "awaiting_payment_customer_count": workflow_integrity_metrics["awaiting_payment_customer_count"],
        "awaiting_payment_rows": workflow_integrity_metrics["awaiting_payment_rows"],
        "awaiting_payment_display": workflow_integrity_metrics["awaiting_payment_display"],
        "workflow_errors": workflow_integrity_metrics["workflow_errors"],
        "broken_opportunities": workflow_integrity_metrics["broken_opportunities"],
        "broken_production_links": workflow_integrity_metrics["broken_production_links"],
        "broken_invoice_links": workflow_integrity_metrics["broken_invoice_links"],
        "legacy_test_records": workflow_integrity_metrics["legacy_test_records"],
        "last_integrity_audit_time": workflow_integrity_metrics["last_audit_time"],
        "crm_integrity_status": {
            "workflow_errors": workflow_integrity_metrics["workflow_errors"],
            "broken_opportunities": workflow_integrity_metrics["broken_opportunities"],
            "broken_production_links": workflow_integrity_metrics["broken_production_links"],
            "broken_invoice_links": workflow_integrity_metrics["broken_invoice_links"],
            "legacy_test_records": workflow_integrity_metrics["legacy_test_records"],
            "workflow_errors_health": workflow_integrity_metrics["workflow_errors_health"],
            "broken_opportunities_health": workflow_integrity_metrics["broken_opportunities_health"],
            "broken_production_links_health": workflow_integrity_metrics["broken_production_links_health"],
            "broken_invoice_links_health": workflow_integrity_metrics["broken_invoice_links_health"],
            "legacy_test_records_health": workflow_integrity_metrics["legacy_test_records_health"],
            "last_audit_time": workflow_integrity_metrics["last_audit_time"],
        },
        "production_total": int(production["total"] or 0),
        "production_active": int(production["active"] or 0),
        "late_production_orders": int(production["late"] or 0),
        "broken_production_states": broken_production_states,
        "pending_ceo_approvals": pending_approvals,
        "top_customers": sales_kpis["top_customers"],
        "top_salespeople": sales_kpis["top_salespeople"],
        "top_production_managers": top_production_managers,
        "upcoming_shipments": upcoming_shipments,
    }
