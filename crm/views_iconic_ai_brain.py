import logging

from django.db.utils import OperationalError, ProgrammingError
from django.db.models import Count, Subquery, Value
from django.template.loader import render_to_string
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET

from .ai.lead_brain import build_iconic_ai_brain
from .ai.lead_brain_email_draft import build_iconic_ai_brain_email_draft
from .models import Lead
from .services.operations_permissions import scope_sales_lead_queue
from .views import _chatter_for_lead


logger = logging.getLogger(__name__)


def _safe_fetch(fetcher, fallback, label: str):
    try:
        return fetcher()
    except (OperationalError, ProgrammingError):
        logger.exception("iconic_ai_brain_refresh: failed to load %s", label)
        return fallback


def _iconic_ai_brain_related_data(lead):
    # The summary uses only these counts; do not load years of full related rows.
    def count_query(queryset):
        return Subquery(queryset.order_by().values(bucket=Value(1)).annotate(total=Count("pk", distinct=True)).values("total"))
    counts = _safe_fetch(lambda: Lead.objects.filter(pk=lead.pk).annotate(
        opportunity_count=count_query(lead.opportunities.all()),
        comment_count=count_query(_chatter_for_lead(lead)),
        task_count=count_query(lead.tasks.all()),
    ).values_list("opportunity_count", "comment_count", "task_count").get(), (0, 0, 0), "related counts")
    opportunities, comments, tasks = (range(count or 0) for count in counts)
    activities = _safe_fetch(lambda: list(lead.activities.all()[:3]), [], "activities")
    insights = _safe_fetch(lambda: list(lead.ai_insights.all()[:1]), [], "insights")
    return {
        "opportunities": opportunities,
        "comments": comments,
        "tasks": tasks,
        "activities": activities,
        "insights": insights,
    }


def _build_iconic_ai_brain_context(lead):
    return build_iconic_ai_brain(lead=lead, **_iconic_ai_brain_related_data(lead))


@require_GET
def iconic_ai_brain_refresh(request, pk):
    lead = get_object_or_404(scope_sales_lead_queue(Lead.objects.all(), getattr(request, "user", None)), pk=pk)

    try:
        brain = _build_iconic_ai_brain_context(lead)
    except Exception:
        logger.exception("iconic_ai_brain_refresh: build failed for lead %s", pk)
        return HttpResponse("Iconic AI Brain refresh failed.", status=500)

    # This read-only fragment has no navigation, user controls or CSRF form.
    # Rendering the full-page context processors here fetched invisible widgets.
    return HttpResponse(render_to_string(
        "crm/partials/iconic_ai_brain.html",
        {
            "brain": brain,
            "lead": lead,
        },
    ))


@require_GET
def iconic_ai_brain_email_draft(request, pk):
    lead = get_object_or_404(scope_sales_lead_queue(Lead.objects.all(), getattr(request, "user", None)), pk=pk)
    to_email = (getattr(lead, "email", "") or "").strip()

    if not to_email:
        return JsonResponse({"error": "Lead email is missing."}, status=400)

    try:
        brain = _build_iconic_ai_brain_context(lead)
        draft = build_iconic_ai_brain_email_draft(lead=lead, brain=brain)
    except Exception:
        logger.exception("iconic_ai_brain_email_draft: build failed for lead %s", pk)
        return JsonResponse({"error": "Iconic AI Brain email draft failed."}, status=500)

    return JsonResponse(draft)
