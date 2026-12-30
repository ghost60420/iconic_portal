import json
import traceback

from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.utils.deprecation import MiddlewareMixin
from django.utils.cache import add_never_cache_headers, patch_vary_headers

from crm.audit_context import reset_current_actor, set_current_actor


class RestrictedProductionMiddleware(MiddlewareMixin):
    """Account-only deny boundary before any existing module view is invoked."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        from crm.services.restricted_production import (
            is_restricted_production_user, restricted_request_allowed,
        )

        if not is_restricted_production_user(getattr(request, "user", None)):
            return None
        if request.resolver_match.view_name in {"home", "main_dashboard"} and request.method in {"GET", "HEAD"}:
            return redirect("production_list")
        if not restricted_request_allowed(request):
            return HttpResponseForbidden("Your account is limited to assigned production orders.")
        return None

    def process_response(self, request, response):
        from crm.services.restricted_production import is_restricted_production_user

        if is_restricted_production_user(getattr(request, "user", None)):
            add_never_cache_headers(response)
            patch_vary_headers(response, ("Cookie",))
        return response


def _safe_get_user(request):
    try:
        user = getattr(request, "user", None)
        if user and getattr(user, "is_authenticated", False):
            return user
    except Exception:
        return None
    return None


class ExceptionLoggingMiddleware:
    """
    Capture unhandled exceptions, log them to SystemActivityLog, then re-raise.
    This is low-risk and helps identify 500s in production.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            return self.get_response(request)
        except Exception as exc:
            try:
                from crm.models import SystemActivityLog

                meta = {
                    "path": getattr(request, "path", ""),
                    "method": getattr(request, "method", ""),
                    "user": getattr(_safe_get_user(request), "username", ""),
                    "error": str(exc),
                    "traceback": traceback.format_exc()[-4000:],
                }
                SystemActivityLog.objects.create(
                    actor=_safe_get_user(request),
                    area="server",
                    action="exception",
                    level="error",
                    path=(getattr(request, "path", "") or "")[:255],
                    method=(getattr(request, "method", "") or "")[:10],
                    message=str(exc)[:255],
                    meta_json=json.dumps(meta, default=str)[:4000],
                )
            except Exception:
                pass
            raise


class AuditActorMiddleware:
    """Expose the authenticated request actor to non-blocking audit signals."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = set_current_actor(getattr(request, "user", None))
        try:
            return self.get_response(request)
        finally:
            reset_current_actor(token)


class ReadOnlyRoleMiddleware:
    """Enforce the additive Read Only role without changing existing view logic."""

    SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
    ALLOWED_POST_PATHS = {"/accounts/logout/"}
    BLOCKED_DOWNLOAD_MARKERS = ("/export/", "/pdf/", ".pdf", "/excel/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        # Prepare only the Step 2D surfaces; unrelated modules retain their path.
        if user and getattr(user, "is_authenticated", False) and request.method == "GET":
            from django.urls import resolve, Resolver404
            from crm.services.operations_permissions import prepare_request_permissions
            try:
                route = resolve(request.path_info).url_name
            except Resolver404:
                route = ""
            if route in {
                "opportunity_detail", "invoice_view", "quick_costing_detail", "invoice_list",
                "customers_list", "invoice_payment_add", "lead_iconic_ai_brain_refresh",
                "lead_iconic_ai_brain_email_draft", "ai_operations_assistant", "financial_exception_detail",
                "finance_operations_center", "finance_operation_create", "finance_operation_detail",
                "financial_expense_center", "financial_supplier_center", "financial_payroll", "financial_general_ledger",
                "accounting_entry_list", "accounting_list_export_csv", "accounting_list_export_excel",
                "finance_operation_review", "finance_operation_post", "finance_posting_preview", "finance_approval_center", "finance_today_activity", "invoice_add", "invoice_add_ca", "invoice_add_bd",
                "main_dashboard", "ceo_dashboard", "production_detail", "lead_detail", "customer_detail", "cost_sheet_detail",
            }:
                prepare_request_permissions(user)
        if user and getattr(user, "is_authenticated", False) and not user.is_superuser:
            from crm.permissions import operations_group_names

            if "read only" in operations_group_names(user):
                path = request.path.lower()
                if request.method not in self.SAFE_METHODS and path not in self.ALLOWED_POST_PATHS:
                    return HttpResponseForbidden("Read Only users cannot change CRM records.")
                if request.GET.get("export") or any(marker in path for marker in self.BLOCKED_DOWNLOAD_MARKERS):
                    return HttpResponseForbidden("Read Only users cannot export CRM records.")
        return self.get_response(request)
