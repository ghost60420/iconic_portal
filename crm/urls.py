# crm/urls.py

from functools import wraps
from django.urls import path, include
from django.shortcuts import redirect
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden

from . import views
from . import views_ai as ai
from . import views_ai_operations as ai_ops
from . import views_invoice as inv
from . import views_email
from . import views_accounting as acc
from . import views_financial_core as fin
from . import views_finance_operations as fin_ops
from . import views_access as access
from . import views_costing as costing
from . import views_iconic_ai_brain as iconic_ai_brain
from . import views_integrity as integrity
from . import views_order_lifecycle as lifecycle
from . import views_operations as operations
from . import views_people as people
from . import views_platform as platform

try:
    from . import views_whatsapp as wa
except Exception:
    wa = None
from .permissions import bd_blocked, require_access, require_any_access, require_ceo_tools


def home_redirect(request):
    if request.user.is_authenticated:
        return redirect("main_dashboard")
    return redirect("login")


def perm(flag_name, view_func):
    return login_required(require_access(flag_name)(view_func))


def ca_only(view_func):
    return login_required(require_access("can_accounting_ca")(bd_blocked(view_func)))


def acc_any(view_func):
    return login_required(require_any_access("can_accounting_ca", "can_accounting_bd")(view_func))


def invoice_list_access(view_func):
    """Keep accounting access; payment submitters get only their scoped selector."""
    accounting_view = acc_any(view_func)

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        inv.prepare_invoice_list_request(request.user)
        if not inv.can_manage_invoices(request.user) and inv.can_select_invoice_payment(request.user):
            return view_func(request, *args, **kwargs)
        return accounting_view(request, *args, **kwargs)

    return login_required(wrapper)


def production_read(view_func):
    return login_required(
        require_any_access(
            "can_production",
            "can_opportunities",
            "can_accounting_ca",
            "can_accounting_bd",
        )(view_func)
    )


def accounting_reports_redirect(request):
    return redirect("profit_loss_dashboard")


def wa_perm(view_func):
    return login_required(require_any_access("can_whatsapp", "can_leads")(view_func))


def ceo_perm(view_func):
    return login_required(require_ceo_tools(view_func))


def ai_ops_perm(view_func):
    return login_required(require_any_access("can_ai", "can_view_ceo_tools")(view_func))


def costing_perm(view_func):
    return login_required(require_access("can_costing")(require_access("can_view_internal_costing")(view_func)))


def library_perm(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if user.is_authenticated and views._can_open_catalog_module(user):
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("No access")

    return login_required(wrapper)


urlpatterns = [
    path("", home_redirect, name="home"),
    path("accounts/", include("django.contrib.auth.urls")),
    path("lead-brain/", include("leadbrain.urls")),

    path("main-dashboard/", login_required(views.main_dashboard), name="main_dashboard"),
    path("notifications/", operations.notification_list, name="notification_list"),
    path("notifications/<int:pk>/open/", operations.notification_open, name="notification_open"),
    path("notifications/<int:pk>/read/", operations.notification_mark_read, name="notification_mark_read"),
    path("notifications/read-all/", operations.notification_mark_all_read, name="notification_mark_all_read"),
    path("notifications/read-selected/", operations.notification_mark_selected_read, name="notification_mark_selected_read"),
    path("notifications/delete-read/", operations.notification_delete_read, name="notification_delete_read"),
    path("search/", operations.global_search, name="global_search"),
    path("search/suggestions/", operations.global_search_suggestions, name="global_search_suggestions"),
    path("operations/queue/<slug:queue_key>/", operations.operations_queue, name="operations_queue"),
    path("audit-log/", operations.audit_log, name="crm_audit_log"),
    path("role-management/", operations.role_management, name="role_management"),
    path("employees/", people.employee_list, name="employee_list"),
    path("employees/new/", people.employee_create, name="employee_create"),
    path("employees/<int:user_id>/edit/", people.employee_edit, name="employee_edit"),
    path("employees/<int:user_id>/deactivate/", people.employee_deactivate, name="employee_deactivate"),
    path("employees/<int:user_id>/archive/", people.employee_archive, name="employee_archive"),
    path("employees/<int:user_id>/restore/", people.employee_restore, name="employee_restore"),
    path("sales/profile/", people.salesperson_profile, name="salesperson_profile"),
    path("sales/profile/<int:user_id>/", people.salesperson_profile, name="salesperson_profile_user"),
    path("sales/team/", people.team_performance, name="team_performance"),
    path("chatter/mentions/", people.mention_suggestions_view, name="mention_suggestions"),
    path("dashboard/preferences/", platform.dashboard_preferences, name="dashboard_preferences"),
    path("filters/save/", platform.saved_filter_save, name="saved_filter_save"),
    path("filters/<int:pk>/delete/", platform.saved_filter_delete, name="saved_filter_delete"),
    path("favorites/<slug:record_type>/<int:object_id>/toggle/", platform.favorite_toggle, name="favorite_toggle"),
    path("records/<slug:record_type>/<int:object_id>/archive/", platform.archive_record, name="archive_record"),
    path("system-health/", platform.system_health, name="system_health"),
    path("settings/", platform.crm_settings, name="crm_settings"),
    path("ceo-dashboard/", ceo_perm(views.ceo_dashboard), name="ceo_dashboard"),
    path("ceo-dashboard/operations/", ceo_perm(views.ceo_operations_dashboard), name="ceo_operations_dashboard"),
    path("ceo-dashboard/crm-integrity/export.csv/", ceo_perm(integrity.crm_integrity_export_csv), name="crm_integrity_export_csv"),
    path("ceo/quotation-approvals/", login_required(costing.ceo_quotation_approval_queue), name="ceo_quotation_approval_queue"),
    path("ai-operations-assistant/", ai_ops_perm(ai_ops.ai_operations_assistant), name="ai_operations_assistant"),
    path("ai-executive-advisor/", ceo_perm(views.ai_executive_advisor), name="ai_executive_advisor"),
    path("daily-ceo-briefing/", ceo_perm(views.daily_ceo_briefing), name="daily_ceo_briefing"),
    path("daily-ceo-briefing/email-draft/", ceo_perm(views.daily_ceo_briefing_email_draft), name="daily_ceo_briefing_email_draft"),

    # AI Hub
    path("ai/", perm("can_ai", ai.ai_hub), name="ai_hub"),
    path("ai/assistant/", perm("can_ai", ai.ai_assistant), name="ai_assistant"),
    path("ai/assistant/ask/", perm("can_ai", ai.ai_assistant_ask), name="ai_assistant_ask"),
    path("ai/health/", perm("can_ai", ai.ai_health_monitor), name="ai_health_monitor"),
    path("ai/system-status/", perm("can_ai", ai.ai_system_status), name="ai_system_status"),

    path("leads/", perm("can_leads", views.leads_list), name="leads_list"),
    path("leads/dashboard/", perm("can_leads", views.leads_dashboard), name="leads_dashboard"),
    path("leads/intake/", perm("can_leads", views.lead_intake_dashboard), name="lead_intake_dashboard"),
    path("leads/add/", perm("can_leads", views.add_lead), name="lead_add"),
    path("leads/quick-add/", perm("can_leads", views.quick_add_outbound_lead), name="lead_quick_add"),
    path("leads/import/", perm("can_leads", views.lead_import_outbound), name="lead_import_outbound"),
    path("leads/import/jobs/<int:job_id>/", perm("can_leads", views.lead_import_job_detail), name="lead_import_job_detail"),
    path("leads/research/", perm("can_leads", views.lead_research_start), name="lead_research_start"),
    path("leads/research/<int:job_id>/", perm("can_leads", views.lead_research_job_detail), name="lead_research_job_detail"),
    path("leads/bulk-update/", perm("can_leads", views.lead_bulk_update), name="lead_bulk_update"),
    path("leads/<int:pk>/claim/", perm("can_leads", views.lead_claim), name="lead_claim"),
    path("leads/<int:pk>/release/", perm("can_leads", views.lead_release), name="lead_release"),
    path("leads/<int:pk>/", perm("can_leads", views.lead_detail), name="lead_detail"),
    path(
        "leads/<int:pk>/iconic-ai-brain/",
        perm("can_leads", iconic_ai_brain.iconic_ai_brain_refresh),
        name="lead_iconic_ai_brain_refresh",
    ),
    path(
        "leads/<int:pk>/iconic-ai-brain/email-draft/",
        perm("can_leads", iconic_ai_brain.iconic_ai_brain_email_draft),
        name="lead_iconic_ai_brain_email_draft",
    ),
    path("leads/<int:pk>/merge/", perm("can_leads", views.lead_merge), name="lead_merge"),
    path("leads/<int:pk>/archive/", perm("can_leads", views.lead_archive), name="lead_archive"),
    path("leads/<int:pk>/delete/", perm("can_leads", views.lead_delete), name="lead_delete"),
    path("leads/<int:pk>/reference-images/", perm("can_leads", views.lead_reference_images_update), name="lead_reference_images_update"),
    path("leads/<int:pk>/auto-score/", perm("can_leads", views.lead_auto_score), name="lead_auto_score"),
    path("leads/<int:pk>/edit/", perm("can_leads", views.edit_lead), name="lead_edit"),
    path("leads/<int:pk>/convert/", perm("can_leads", views.convert_lead_to_opportunity), name="convert_lead_to_opportunity"),

    path("leads/ai/overview/", perm("can_ai", views.leads_ai_overview), name="leads_ai_overview"),
    path("leads/<int:pk>/ai/", perm("can_ai", views.lead_ai_detail), name="lead_ai_detail"),
    path("leads/<int:pk>/ai/suggest/", perm("can_ai", ai.ai_lead_suggest), name="ai_lead_suggest"),
    path("leads/<int:pk>/ai/outbound/", perm("can_ai", ai.ai_lead_outbound), name="ai_lead_outbound"),
    path("leads/<int:pk>/ai/thank-you/", perm("can_ai", ai.ai_lead_send_thankyou), name="ai_lead_send_thankyou"),
    path("leads/<int:pk>/ai/meeting-confirm/", perm("can_ai", ai.ai_lead_send_meeting_confirm), name="ai_lead_send_meeting_confirm"),

    path("opportunities/", perm("can_opportunities", views.opportunities_list), name="opportunities_list"),
    path("opportunities/add/", perm("can_opportunities", views.add_opportunity), name="add_opportunity"),
    path("opportunities/<int:pk>/", perm("can_opportunities", views.opportunity_detail), name="opportunity_detail"),
    path("opportunities/<int:pk>/edit/", perm("can_opportunities", views.opportunity_edit), name="opportunity_edit"),
    path("opportunities/<int:pk>/delete/", perm("can_opportunities", views.opportunity_delete), name="opportunity_delete"),
    path("opportunities/<int:pk>/ai/", perm("can_ai", views.opportunity_ai_detail), name="opportunity_ai_detail"),
    path("opportunities/<int:pk>/ai/suggest/", perm("can_ai", ai.ai_opportunity_suggest), name="ai_opportunity_suggest"),

    # Costing
    path("costing/", costing_perm(costing.cost_sheet_list), name="cost_sheet_list"),
    path("costing/add/", costing_perm(costing.cost_sheet_create), name="cost_sheet_create"),
    path("costing/add/opportunity/<int:opportunity_id>/", costing_perm(costing.cost_sheet_create), name="cost_sheet_create_for_opportunity"),
    path("costing/quick/<int:pk>/", costing_perm(costing.quick_costing_detail), name="quick_costing_detail"),
    path("costing/quick/<int:pk>/edit/", costing_perm(costing.quick_costing_edit), name="quick_costing_edit"),
    path("costing/quick/<int:pk>/submit-approval/", costing_perm(costing.quick_costing_submit_for_approval), name="quick_costing_submit_for_approval"),
    path("costing/quick/<int:pk>/approve/", costing_perm(costing.quick_costing_approve), name="quick_costing_approve"),
    path("costing/quick/<int:pk>/reject/", costing_perm(costing.quick_costing_reject), name="quick_costing_reject"),
    path("costing/quick/<int:pk>/recall/request/", costing_perm(costing.quick_costing_request_recall), name="quick_costing_request_recall"),
    path("costing/quick/<int:pk>/recall/approve/", costing_perm(costing.quick_costing_approve_recall), name="quick_costing_approve_recall"),
    path("costing/quick/<int:pk>/recall/reject/", costing_perm(costing.quick_costing_reject_recall), name="quick_costing_reject_recall"),
    path("costing/quick/<int:pk>/revision-copy/", costing_perm(costing.quick_costing_create_revision_copy), name="quick_costing_create_revision_copy"),
    path("costing/quick/<int:pk>/convert/production/", costing_perm(costing.quick_costing_convert_to_production), name="quick_costing_convert_to_production"),
    path("costing/quick/<int:pk>/convert/quotation/", login_required(costing.quick_costing_convert_to_quotation), name="quick_costing_convert_to_quotation"),
    path("costing/quick/<int:pk>/convert/invoice/", login_required(costing.quick_costing_convert_to_invoice), name="quick_costing_convert_to_invoice"),
    path("costing/quick/<int:pk>/quotation/", costing_perm(costing.quick_costing_client_quotation), name="quick_costing_client_quotation"),
    path("costing/quick/<int:pk>/export/pdf/", costing_perm(costing.quick_costing_export_pdf), name="quick_costing_export_pdf"),
    path("costing/quick/<int:pk>/export/excel/", costing_perm(costing.quick_costing_export_excel), name="quick_costing_export_excel"),
    path("costing/quick/<int:pk>/factory-timeline/", costing_perm(fin.financial_quick_costing_timeline), name="financial_quick_costing_timeline"),
    path("costing/<int:pk>/", costing_perm(costing.cost_sheet_detail), name="cost_sheet_detail"),
    path("costing/<int:pk>/convert/quotation/", costing_perm(costing.cost_sheet_convert_to_quotation), name="cost_sheet_convert_to_quotation"),
    path("costing/<int:pk>/quotation/", costing_perm(costing.cost_sheet_client_quotation), name="cost_sheet_client_quotation"),
    path("costing/<int:pk>/quotation/approve/", costing_perm(costing.cost_sheet_quotation_approve), name="cost_sheet_quotation_approve"),
    path("costing/<int:pk>/quotation/reject/", costing_perm(costing.cost_sheet_quotation_reject), name="cost_sheet_quotation_reject"),
    path("costing/<int:pk>/quotation/resubmit/", costing_perm(costing.cost_sheet_quotation_resubmit), name="cost_sheet_quotation_resubmit"),
    path("costing/<int:pk>/quotation/pdf/", costing_perm(costing.cost_sheet_quotation_pdf), name="cost_sheet_quotation_pdf"),
    path("costing/<int:pk>/convert/invoice/", login_required(costing.cost_sheet_convert_to_invoice), name="cost_sheet_convert_to_invoice"),
    path("costing/<int:pk>/duplicate/", costing_perm(costing.cost_sheet_duplicate), name="cost_sheet_duplicate"),
    path("costing/<int:pk>/export/pdf/", costing_perm(costing.cost_sheet_export_pdf), name="cost_sheet_export_pdf"),
    path("costing/<int:pk>/export/excel/", costing_perm(costing.cost_sheet_export_excel), name="cost_sheet_export_excel"),
    path("costing/dashboard/", costing_perm(costing.cost_sheet_dashboard), name="cost_sheet_dashboard"),
    path("costing/reports/", costing_perm(costing.cost_sheet_reports), name="cost_sheet_reports"),
    path("costing/guide/", costing_perm(costing.cost_sheet_guide), name="cost_sheet_guide"),

    path("chatter/", login_required(views.chatter_feed), name="chatter_feed"),
    path("order-lifecycle/<int:pk>/", login_required(lifecycle.order_lifecycle_detail), name="order_lifecycle_detail"),

    path("customers/", perm("can_customers", views.customers_list), name="customers_list"),
    path("customers/<int:pk>/", perm("can_customers", views.customer_detail), name="customer_detail"),
    path("customers/<int:pk>/archive/", perm("can_customers", views.customer_archive), name="customer_archive"),
    path("customers/<int:pk>/ai/", perm("can_ai", views.customer_ai_detail), name="customer_ai_detail"),
    path("customers/ai/overview/", perm("can_ai", views.customer_ai_overview), name="customer_ai_overview"),
    path("customers/ai/focus/", perm("can_ai", views.customer_ai_focus), name="customer_ai_focus"),
    path("customers/<int:pk>/ai-insight/", perm("can_ai", views.customer_ai_insight), name="customer_ai_insight"),

    path("inventory/", perm("can_inventory", views.inventory_list), name="inventory_list"),
    path("inventory/add/", perm("can_inventory", views.inventory_add), name="inventory_add"),
    path("inventory/<int:pk>/", perm("can_inventory", views.inventory_detail), name="inventory_detail"),
    path("inventory/<int:pk>/edit/", perm("can_inventory", views.inventory_edit), name="inventory_edit"),
    path("inventory/<int:pk>/delete/", perm("can_inventory", views.inventory_delete), name="inventory_delete"),
    path("inventory/<int:pk>/pdf/", perm("can_inventory", views.inventory_detail_pdf), name="inventory_detail_pdf"),
    path("inventory/<int:pk>/quick-reorder/", perm("can_inventory", views.inventory_quick_reorder), name="inventory_quick_reorder"),
    path("inventory/ai-overview/", perm("can_ai", views.inventory_ai_overview), name="inventory_ai_overview"),

    # Library
    path("library/", library_perm(views.library_home), name="library_home"),
    path("library/<str:section>/<int:pk>/safe.json", library_perm(views.library_item_safe_json), name="library_item_safe_json"),
    path("library/<str:section>/<int:pk>/archive/", library_perm(views.catalog_archive), name="catalog_archive"),
    path("library/<str:section>/<int:pk>/restore/", library_perm(views.catalog_restore), name="catalog_restore"),

    # Products
    path("library/products/", library_perm(views.products_list), name="products_list"),
    path("library/products/add/", library_perm(views.product_add), name="product_add"),
    path("library/products/<int:pk>/", library_perm(views.product_detail), name="product_detail"),
    path("library/products/<int:pk>/edit/", library_perm(views.product_edit), name="product_edit"),
    path("library/products/<int:pk>/presentation/", library_perm(views.product_presentation), name="product_presentation"),
    path("library/products/<int:pk>/ai/", library_perm(views.product_ai_detail), name="product_ai_detail"),
    path("library/products/ai-suggest/", library_perm(views.product_ai_suggest), name="product_ai_suggest"),

    # Fabrics
    path("library/fabrics/", library_perm(views.fabrics_list), name="fabrics_list"),
    path("library/fabrics/add/", library_perm(views.fabric_add), name="fabric_add"),
    path("library/fabrics/<int:pk>/", library_perm(views.fabric_detail), name="fabric_detail"),
    path("library/fabrics/<int:pk>/edit/", library_perm(views.fabric_edit), name="fabric_edit"),
    path("library/fabrics/<int:pk>/presentation/", library_perm(views.fabric_presentation), name="fabric_presentation"),
    path("library/fabrics/<int:pk>/ai/", library_perm(views.fabric_ai_detail), name="fabric_ai_detail"),
    path("library/fabrics/ai-suggest/", library_perm(views.fabric_ai_suggest), name="fabric_ai_suggest"),
    path("library/fabrics/ai-focus/<int:pk>/", library_perm(views.fabric_ai_focus), name="fabric_ai_focus"),

    # Accessories
    path("library/accessories/", library_perm(views.accessories_list), name="accessories_list"),
    path("library/accessories/add/", library_perm(views.accessory_add), name="accessory_add"),
    path("library/accessories/<int:pk>/", library_perm(views.accessory_detail), name="accessory_detail"),
    path("library/accessories/<int:pk>/edit/", library_perm(views.accessory_edit), name="accessory_edit"),
    path("library/accessories/<int:pk>/presentation/", library_perm(views.accessory_presentation), name="accessory_presentation"),
    path("library/accessories/ai-suggest/", library_perm(views.accessory_ai_suggest), name="accessory_ai_suggest"),

    # Trims
    path("library/trims/", library_perm(views.trims_list), name="trims_list"),
    path("library/trims/add/", library_perm(views.trim_add), name="trim_add"),
    path("library/trims/<int:pk>/", library_perm(views.trim_detail), name="trim_detail"),
    path("library/trims/<int:pk>/edit/", library_perm(views.trim_edit), name="trim_edit"),
    path("library/trims/<int:pk>/presentation/", library_perm(views.trim_presentation), name="trim_presentation"),
    path("library/trims/ai-suggest/", library_perm(views.trim_ai_suggest), name="trim_ai_suggest"),

    # Threads
    path("library/threads/", library_perm(views.threads_list), name="threads_list"),
    path("library/threads/add/", library_perm(views.thread_add), name="thread_add"),
    path("library/threads/<int:pk>/", library_perm(views.thread_detail), name="thread_detail"),
    path("library/threads/<int:pk>/edit/", library_perm(views.thread_edit), name="thread_edit"),
    path("library/threads/<int:pk>/presentation/", library_perm(views.thread_presentation), name="thread_presentation"),
    path("library/threads/ai-suggest/", library_perm(views.thread_ai_suggest), name="thread_ai_suggest"),

    path("world-dashboard/", login_required(views.world_dashboard), name="world_dashboard"),
    path("world-tools/", login_required(views.world_tools), name="world_tools"),
    path("world-tools/ai-fashion/", perm("can_ai", views.world_ai_fashion_news), name="world_ai_fashion_news"),

    path("calendar/", perm("can_calendar", views.calendar_list), name="calendar_list"),
    path("calendar/add/", perm("can_calendar", views.calendar_add), name="calendar_add"),
    path("calendar/<int:pk>/edit/", perm("can_calendar", views.calendar_edit), name="calendar_edit"),
    path("calendar/event/<int:pk>/", perm("can_calendar", views.calendar_event_detail), name="calendar_event_detail"),
    path("calendar/event/<int:pk>/ai/", perm("can_ai", views.calendar_event_ai), name="calendar_event_ai"),
    path("calendar/drag-update/", perm("can_calendar", views.calendar_drag_update), name="calendar_drag_update"),
    path("calendar/toggle-done/<int:pk>/", perm("can_calendar", views.calendar_toggle_done), name="calendar_toggle_done"),
    path("calendar/dismiss-reminder/<int:pk>/", perm("can_calendar", views.calendar_dismiss_reminder), name="calendar_dismiss_reminder"),

    path("production/", perm("can_production", views.production_list), name="production_list"),
    path("production/add/", perm("can_production", views.production_add), name="production_add"),
    path("production/<int:pk>/", production_read(views.production_detail), name="production_detail"),
    path("production/<int:pk>/edit/", perm("can_production", views.production_edit), name="production_edit"),
    path("production/<int:pk>/archive/", perm("can_production", views.production_archive), name="production_archive"),
    path("production/<int:pk>/delete/", perm("can_production", views.production_delete), name="production_delete"),
    path("production/<int:pk>/next-stage/", perm("can_production", views.production_next_stage), name="production_next_stage"),
    path("production/<int:pk>/ai-help/", perm("can_ai", views.production_ai_help), name="production_ai_help"),
    path("production/<int:pk>/ai/suggest/", perm("can_ai", ai.ai_production_suggest), name="ai_production_suggest"),
    path("production/<int:pk>/dpr/", perm("can_production", views.production_dpr), name="production_dpr"),
    path("production/<int:pk>/order-sheet.pdf", perm("can_production", views.production_order_sheet_pdf), name="production_order_sheet_pdf"),
    path("production/<int:pk>/packing-list.pdf", perm("can_production", views.production_packing_list_pdf), name="production_packing_list_pdf"),
    path("production/stage/<int:stage_id>/click/", perm("can_production", views.production_stage_click), name="production_stage_click"),
    path("production/stage/<int:stage_id>/edit/", perm("can_production", views.production_stage_edit), name="production_stage_edit"),
    path("production/from-opportunity/<int:pk>/", perm("can_production", views.production_from_opportunity), name="production_from_opportunity"),
    path("production/<int:pk>/attachment/add/", perm("can_production", views.production_attachment_add), name="production_attachment_add"),
    path("production/<int:pk>/attachment/<int:att_pk>/delete/", perm("can_production", views.production_attachment_delete), name="production_attachment_delete"),

    path("shipments/", perm("can_shipping", views.shipment_list), name="shipment_list"),
    path("shipments/add/", perm("can_shipping", views.shipment_add), name="shipment_add"),
    path("shipments/add/order/<int:pk>/", perm("can_shipping", views.shipping_add_for_order), name="shipping_add_for_order"),
    path("shipments/add/opportunity/<int:pk>/", perm("can_shipping", views.shipping_add_for_opportunity), name="shipping_add_for_opportunity"),
    path("shipments/<int:pk>/", perm("can_shipping", views.shipment_detail), name="shipment_detail"),
    path("shipments/<int:pk>/edit/", perm("can_shipping", views.shipment_edit), name="shipment_edit"),
    path("shipments/<int:pk>/delete/", perm("can_shipping", views.shipment_delete), name="shipment_delete"),
    path("shipments/<int:pk>/refresh-tracking/", perm("can_shipping", views.shipment_refresh_tracking), name="shipment_refresh_tracking"),
    path("shipments/<int:pk>/notify/", perm("can_shipping", views.shipment_notify_customer), name="shipment_notify_customer"),

    # Accounting
    path("accounting/", acc_any(acc.accounting_home), name="accounting_home"),

    path("accounting/ca-master/", ca_only(acc.accounting_ca_master), name="accounting_ca_master"),
    path("accounting/ca-grid/", ca_only(acc.accounting_ca_grid), name="accounting_ca_grid"),

    path("accounting/entries/add/ca/", ca_only(acc.accounting_entry_add_ca), name="accounting_entry_add_ca"),
    path("accounting/docs/upload/ca/", ca_only(acc.accounting_doc_upload), name="accounting_docs_upload_ca"),

    path("accounting/entries/add/bd/", perm("can_accounting_bd", acc.accounting_entry_add_bd), name="accounting_entry_add_bd"),
    path("accounting/bd-dashboard/", perm("can_accounting_bd", acc.accounting_bd_dashboard), name="accounting_bd_dashboard"),
    path("accounting/bd-grid/", perm("can_accounting_bd", acc.accounting_bd_grid), name="accounting_bd_grid"),
    path("accounting/bd-daily/", perm("can_accounting_bd", acc.accounting_bd_daily), name="accounting_bd_daily"),
    path("accounting/docs/upload/bd/", perm("can_accounting_bd", acc.accounting_doc_upload), name="accounting_docs_upload_bd"),

    # Shared accounting pages (CA or BD)
    path("accounting/accounts-payable/", acc_any(acc.accounts_payable_dashboard), name="accounts_payable_dashboard"),
    path("accounting/reports/", acc_any(accounting_reports_redirect), name="accounting_reports"),
    path("accounting/profit-loss/", acc_any(acc.profit_loss_dashboard), name="profit_loss_dashboard"),
    path("accounting/executive-dashboard/", acc_any(acc.executive_financial_dashboard), name="executive_financial_dashboard"),
    path("accounting/balance-sheet/", acc_any(acc.balance_sheet_dashboard), name="balance_sheet_dashboard"),
    path("accounting/cash-flow/", acc_any(acc.cash_flow_dashboard), name="cash_flow_dashboard"),
    path("accounting/budget-vs-actual/", acc_any(acc.budget_vs_actual_dashboard), name="budget_vs_actual_dashboard"),
    path("accounting/kpi-scorecard/", acc_any(acc.kpi_scorecard_dashboard), name="kpi_scorecard_dashboard"),
    path("accounting/financial-forecast/", acc_any(acc.financial_forecast_dashboard), name="financial_forecast_dashboard"),
    # Production Finance Operations entry and approval workflows.
    path("accounting/operations/", fin_ops.finance_operations_center, name="finance_operations_center"),
    path("accounting/operations/new/<slug:workflow_slug>/", fin_ops.finance_operation_create, name="finance_operation_create"),
    path("accounting/operations/approvals/", fin_ops.finance_approval_center, name="finance_approval_center"),
    path("accounting/operations/activity/", fin_ops.finance_today_activity, name="finance_today_activity"),
    path("accounting/operations/<int:pk>/", fin_ops.finance_operation_detail, name="finance_operation_detail"),
    path("accounting/operations/<int:pk>/evidence/", fin_ops.finance_operation_evidence, name="finance_operation_evidence"),
    path("accounting/operations/<int:pk>/review/<slug:action>/", fin_ops.finance_operation_review, name="finance_operation_review"),
    path("accounting/operations/<int:pk>/posting-preview/", fin_ops.finance_posting_preview, name="finance_posting_preview"),
    path("accounting/operations/<int:pk>/post/", fin_ops.finance_operation_post, name="finance_operation_post"),
    # Finance ledger, reporting, master data, and reconciliation views.
    path("accounting/core/", fin.financial_core_dashboard, name="financial_core_dashboard"),
    path("accounting/core/chart/", fin.financial_chart, name="financial_chart"),
    path("accounting/core/general-ledger/", fin.financial_general_ledger, name="financial_general_ledger"),
    path("accounting/core/trial-balance/", fin.financial_trial_balance, name="financial_trial_balance"),
    path("accounting/core/profit-loss/", fin.financial_profit_loss, name="financial_core_profit_loss"),
    path("accounting/core/balance-sheet/", fin.financial_balance_sheet, name="financial_core_balance_sheet"),
    path("accounting/core/cash-flow/", fin.financial_cash_flow, name="financial_core_cash_flow"),
    path("accounting/core/receivables/", fin.financial_ar_aging, name="financial_core_ar_aging"),
    path("accounting/core/payables/", fin.financial_ap_aging, name="financial_core_ap_aging"),
    path("accounting/core/budget/", fin.financial_budget_actual, name="financial_budget_actual"),
    path("accounting/core/budget/add/", fin.financial_budget_add, name="financial_budget_add"),
    path("accounting/core/expenses/", fin.financial_expense_center, name="financial_expense_center"),
    path("accounting/core/expenses/<int:pk>/submit/", fin.financial_expense_submit, name="financial_expense_submit"),
    path("accounting/core/expenses/<int:pk>/approve/", fin.financial_expense_approve, name="financial_expense_approve"),
    path("accounting/core/suppliers/", fin.financial_supplier_center, name="financial_supplier_center"),
    path("accounting/core/supplier-bills/<int:pk>/approve/", fin.financial_supplier_bill_approve, name="financial_supplier_bill_approve"),
    path("accounting/core/customer-receipts/", fin.financial_customer_receipts, name="financial_customer_receipts"),
    path("accounting/core/recurring/", fin.financial_recurring_expenses, name="financial_recurring_expenses"),
    path("accounting/core/recurring/generate/", fin.financial_recurring_generate, name="financial_recurring_generate"),
    path("accounting/core/currency/", fin.financial_currency_center, name="financial_currency_center"),
    path("accounting/core/reconciliations/", fin.financial_bank_reconciliations, name="financial_bank_reconciliations"),
    path("accounting/core/reconciliations/<int:pk>/", fin.financial_bank_reconciliation_detail, name="financial_bank_reconciliation_detail"),
    path("accounting/core/reconciliations/<int:pk>/action/", fin.financial_bank_reconciliation_action, name="financial_bank_reconciliation_action"),
    path("accounting/core/production-costs/", fin.financial_production_costs, name="financial_production_costs"),
    path("accounting/core/production-costs/<int:pk>/approve/", fin.financial_production_cost_approve, name="financial_production_cost_approve"),
    path("accounting/core/payroll/", fin.financial_payroll, name="financial_payroll"),
    path("accounting/core/payroll/<int:pk>/line/", fin.financial_payroll_add_line, name="financial_payroll_add_line"),
    path("accounting/core/payroll/<int:pk>/approve/", fin.financial_payroll_approve, name="financial_payroll_approve"),
    path("accounting/core/payroll/<int:pk>/pay/", fin.financial_payroll_pay, name="financial_payroll_pay"),
    path("accounting/core/exceptions/", fin.financial_exception_center, name="financial_exception_center"),
    path("accounting/core/exceptions/<int:pk>/", fin.financial_exception_detail, name="financial_exception_detail"),
    path("accounting/core/exceptions/<int:pk>/decision/", fin.financial_exception_decide, name="financial_exception_decide"),
    path("accounting/core/exceptions/<int:pk>/evidence/", fin.financial_exception_evidence, name="financial_exception_evidence"),
    path("accounting/core/exceptions/<int:pk>/adjustment/", fin.financial_exception_propose_adjustment, name="financial_exception_propose_adjustment"),
    path("accounting/core/adjustments/<int:pk>/decision/", fin.financial_adjustment_decide, name="financial_adjustment_decide"),
    path("accounting/core/permission-controls/", fin.financial_permission_controls, name="financial_permission_controls"),
    path("accounting/core/documents/<int:pk>/download/", fin.financial_document_download, name="financial_document_download"),
    path("accounting/entries/", acc_any(acc.accounting_entry_list), name="accounting_entry_list"),
    path("accounting/entries/add/", acc_any(acc.accounting_entry_add), name="accounting_entry_add"),
    path("accounting/entries/<int:pk>/edit/", acc_any(acc.accounting_entry_edit), name="accounting_entry_edit"),
    path("accounting/entries/<int:pk>/delete/", acc_any(acc.accounting_entry_delete), name="accounting_entry_delete"),
    path("accounting/entries/<int:pk>/attach/", acc_any(acc.accounting_entry_attach), name="accounting_entry_attach"),
    path("accounting/docs/", acc_any(acc.accounting_doc_list), name="accounting_doc_list"),
    path("accounting/docs/upload/", acc_any(acc.accounting_doc_upload), name="accounting_doc_upload"),
    path("accounting/production-profit/", acc_any(acc.production_profit_report), name="production_profit_report"),
    path("accounting/export/csv/", acc_any(acc.accounting_list_export_csv), name="accounting_list_export_csv"),
    path("accounting/export/xlsx/", acc_any(acc.accounting_list_export_xlsx), name="accounting_list_export_xlsx"),
    path("accounting/month/close/", acc_any(acc.accounting_close_month), name="accounting_close_month"),
    path("accounting/month/open/", acc_any(acc.accounting_open_month), name="accounting_open_month"),
    path("accounting/files/", acc_any(acc.accounting_files), name="accounting_files"),
    path("accounting/files/<int:pk>/download/", login_required(acc.accounting_attachment_download), name="accounting_attachment_download"),
    path("accounting/documents/<int:pk>/download/", login_required(acc.accounting_document_download), name="accounting_document_download"),
    path("accounting/audit-trail/", acc_any(acc.accounting_audit_trail), name="accounting_audit_trail"),
    path("accounting/ai-suggest/", acc_any(acc.accounting_ai_suggest), name="accounting_ai_suggest"),

    # BD only exports
    path("accounting/bd-grid/export/csv/", perm("can_accounting_bd", acc.accounting_bd_grid_export_csv), name="accounting_bd_grid_export_csv"),
    path("accounting/bd-grid/export/xlsx/", perm("can_accounting_bd", acc.accounting_bd_grid_export_xlsx), name="accounting_bd_grid_export_xlsx"),

    # BD staff (BD only)
    path("bd-staff/", perm("can_accounting_bd", acc.bd_staff_list), name="bd_staff_list"),
    path("bd-staff/add/", perm("can_accounting_bd", acc.bd_staff_add), name="bd_staff_add"),
    path("bd-staff/<int:pk>/edit/", perm("can_accounting_bd", acc.bd_staff_edit), name="bd_staff_edit"),
    path("bd-staff/months/", perm("can_accounting_bd", acc.bd_staff_month_list), name="bd_staff_month_list"),
    path("bd-staff/months/generate/", perm("can_accounting_bd", acc.bd_staff_month_generate), name="bd_staff_month_generate"),
    path("bd-staff/months/<int:pk>/edit/", perm("can_accounting_bd", acc.bd_staff_month_edit), name="bd_staff_month_edit"),

    # Email sync
    path("email-sync/", login_required(views_email.email_sync_dashboard), name="email_sync_dashboard"),
    path("email-sync/run/", login_required(views_email.email_sync_run), name="email_sync_run"),

    # Invoices
    path("accounting/accounts-receivable/", acc_any(inv.accounts_receivable_dashboard), name="accounts_receivable_dashboard"),
    path("accounting/payment-audit/", acc_any(inv.payment_audit_log), name="payment_audit_log"),
    path("invoices/", invoice_list_access(inv.invoice_list), name="invoice_list"),
    path("invoices/ca/", acc_any(getattr(inv, "invoice_list_ca", inv.invoice_list)), name="invoice_list_ca"),
    path("invoices/bd/", acc_any(getattr(inv, "invoice_list_bd", inv.invoice_list)), name="invoice_list_bd"),
    path("invoice/settings/", acc_any(inv.invoice_settings), name="invoice_settings"),
    path("invoice/settings/preview/<slug:preview_type>/", acc_any(inv.invoice_settings_preview), name="invoice_settings_preview"),
    path("invoices/add/", login_required(inv.invoice_add), name="invoice_add"),
    path("invoices/ca/add/", acc_any(getattr(inv, "invoice_add_ca", inv.invoice_add)), name="invoice_add_ca"),
    path("invoices/bd/add/", acc_any(getattr(inv, "invoice_add_bd", inv.invoice_add)), name="invoice_add_bd"),
    path("invoices/<int:pk>/", login_required(inv.invoice_view), name="invoice_view"),
    path("invoices/<int:pk>/archive/", login_required(inv.invoice_archive), name="invoice_archive"),
    path("invoices/<int:pk>/delete/", login_required(inv.invoice_delete_or_void), name="invoice_delete_or_void"),
    path("invoices/<int:pk>/client/", acc_any(inv.invoice_client_view), name="invoice_client_view"),
    path("invoices/<int:pk>/pdf/", login_required(inv.invoice_pdf), name="invoice_pdf"),
    path("invoices/<int:pk>/payments/add/", inv.invoice_payment_add, name="invoice_payment_add"),
    path("invoices/<int:pk>/payments/<int:payment_pk>/delete/", login_required(inv.invoice_payment_delete), name="invoice_payment_delete"),
    path("invoices/<int:pk>/edit/", acc_any(inv.invoice_edit), name="invoice_edit"),
    path("invoices/<int:pk>/approve/", acc_any(getattr(inv, "invoice_approve", inv.invoice_view)), name="invoice_approve"),
    path("invoices/<int:pk>/convert/production/", acc_any(inv.invoice_convert_to_production_order), name="invoice_convert_to_production_order"),

    # Access
    path("access/", login_required(access.access_list), name="access_list"),
    path("access/<int:user_id>/", login_required(access.access_edit), name="access_edit"),
]

if wa:
    urlpatterns += [
        # WhatsApp webhook (Meta Cloud API legacy)
        path("whatsapp-api/webhook/", wa.wa_webhook, name="wa_api_webhook"),
        path("api/whatsapp/webhook/", wa.wa_webhook, name="api_wa_webhook"),
        path("webhooks/whatsapp/infobip/", wa.wa_infobip_webhook, name="wa_infobip_webhook"),

        # WhatsApp inbox UI (Meta Cloud API legacy)
        path("whatsapp-api/", wa_perm(wa.wa_inbox), name="wa_api_inbox"),
        path("whatsapp-api/<int:pk>/", wa_perm(wa.wa_thread), name="wa_api_thread"),
        path("whatsapp-api/<int:pk>/messages/", wa_perm(wa.wa_thread_messages_json), name="wa_api_thread_messages"),
        path("whatsapp-api/threads/", wa_perm(wa.wa_threads_json), name="wa_api_threads"),
        path("whatsapp-api/media/<int:msg_id>/", wa_perm(wa.wa_media), name="wa_api_media"),
        path("whatsapp-api/<int:pk>/send/", wa_perm(wa.wa_send), name="wa_api_send"),
        path("whatsapp-api/<int:pk>/send-ai/", wa_perm(wa.wa_send_ai_draft), name="wa_api_send_ai_draft"),
        path("whatsapp-api/<int:pk>/toggle-ai/", wa_perm(wa.wa_toggle_ai), name="wa_api_toggle_ai"),
        path("whatsapp-api/<int:pk>/follow-up/", wa_perm(wa.wa_follow_up), name="wa_api_follow_up"),
        path("whatsapp-api/start/", wa_perm(wa.wa_start), name="wa_api_start"),
        path("whatsapp-api/test-send/", wa_perm(wa.wa_send_test), name="wa_api_test_send"),
        path("whatsapp-api/web/status/", wa_perm(wa.wa_web_status), name="wa_web_status"),
        path("whatsapp-api/web/qr/", wa_perm(wa.wa_web_qr), name="wa_web_qr"),
        path("whatsapp-api/web/ingest/", wa.wa_web_ingest, name="wa_web_ingest"),
        path("whatsapp-api/infobip/events/", wa_perm(wa.wa_infobip_events), name="wa_infobip_events"),
    ]

# Embedded fragment, justified in docs/modernization/IMPLEMENTATION_PLAN.md.
from . import views_collaboration
urlpatterns += [path("collaboration/<str:kind>/<int:pk>/", views_collaboration.collaboration_panel, name="collaboration_panel")]
