"""Request-local batching for the existing lead GET presentation.

This extends the display-row pattern already used by opportunity detail. It has
no write paths: the legacy detail handler retains every POST and AI action.
"""
from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Count, Exists, OuterRef, Q, Subquery
from django.db.models.functions import Cast
from django.utils import timezone
from django.core.exceptions import ValidationError

from crm.models import (
    CRMAuditLog, Event, ExchangeRate, FavoriteRecord, Invoice, LeadActivity,
    LeadAIInsight, LeadComment, LeadContactPoint, LeadTask, Opportunity, OrderLifecycle,
    ProductReferenceImage, ProductionOrder,
)
from crm.services.platform_tools import display_rows, display_rows_subquery
from crm.services.product_reference_images import MAX_REFERENCE_IMAGES
from crm.services.workflow_visibility import (
    LIFECYCLE_SELECT_RELATED, workflow_display_annotations,
    workflow_lifecycle_annotations, workflow_relationship_annotations,
)


class ChatterCount:
    """Keep existing count-only summaries exact; the rail pages actual notes."""
    def __init__(self, count):
        self.total = int(count or 0)

    def __len__(self):
        return self.total


def linked_queries():
    return {
        'opportunities': Opportunity.objects.filter(lead_id=OuterRef('pk')),
        'production orders': ProductionOrder.objects.filter(Q(lead_id=OuterRef('pk')) | Q(opportunity__lead_id=OuterRef('pk'))),
        'invoices': Invoice.objects.filter(Q(order__lead_id=OuterRef('pk')) | Q(order__opportunity__lead_id=OuterRef('pk')) | Q(costing_header__opportunity__lead_id=OuterRef('pk')) | Q(quick_costing__opportunity__lead_id=OuterRef('pk'))),
        'activity history': LeadActivity.objects.filter(lead_id=OuterRef('pk')),
        'tasks': LeadTask.objects.filter(lead_id=OuterRef('pk')),
        'comments': LeadComment.objects.filter(lead_id=OuterRef('pk')),
        'calendar events': Event.objects.filter(lead_id=OuterRef('pk')),
        'reference images': ProductReferenceImage.objects.filter(lead_id=OuterRef('pk')),
    }


PAGE_SIZE = 25


def history_pages(request):
    pages = {}
    for name in ('opportunities', 'tasks', 'activities'):
        try:
            page = int(request.GET.get(name + '_page', '1'))
        except (ValueError, TypeError):
            raise ValidationError('Choose a valid lead history page.')
        if not 1 <= page <= 10000:
            raise ValidationError('Choose a valid lead history page.')
        pages[name] = page
    return pages


def history_context(request, lead, pages):
    result = {}
    anchors = {'opportunities': 'lead-convert', 'tasks': 'lead-tasks', 'activities': 'lead-outreach'}
    for name, page in pages.items():
        total = int(getattr(lead, '_display_count_' + name) or 0)
        def url(number):
            params = request.GET.copy()
            params[name + '_page'] = number
            return '?' + params.urlencode() + '#' + anchors[name]
        result[name] = {'number': page, 'total': total,
                        'previous_url': url(page - 1) if page > 1 else '',
                        'next_url': url(page + 1) if page * PAGE_SIZE < total else ''}
    return result


def display_annotations(user, pages=None):
    pages = pages or dict.fromkeys(('opportunities', 'tasks', 'activities'), 1)
    opportunities = Opportunity.objects.select_related(
        'customer', 'assigned_to', 'lead', 'lead__assigned_to',
    )
    workflow_opportunities = opportunities.annotate(**workflow_display_annotations(), **workflow_relationship_annotations())
    lifecycle = OrderLifecycle.objects.select_related(*LIFECYCLE_SELECT_RELATED).annotate(
        **workflow_lifecycle_annotations(),
        _display_opportunity=display_rows_subquery(workflow_opportunities.filter(pk=OuterRef('opportunity_id'))[:1]),
    ).filter(lead_id=OuterRef('pk')).order_by('-updated_at', '-id')[:1]
    panels = {
        'opportunities': opportunities.filter(lead_id=OuterRef('pk')).order_by('-created_date', '-id'),
        'tasks': LeadTask.objects.filter(lead_id=OuterRef('pk')).order_by('status', 'due_date', '-created_at', '-id'),
        'activities': LeadActivity.objects.filter(lead_id=OuterRef('pk')).order_by('-created_at', '-id'),
        'contacts': LeadContactPoint.objects.filter(lead_id=OuterRef('pk')),
        'latest_opportunity': workflow_opportunities.filter(lead_id=OuterRef('pk')).order_by('-created_date', '-id')[:1],
        'recent_activities': LeadActivity.objects.filter(lead_id=OuterRef('pk')).order_by('-created_at', '-id')[:3],
        'events': Event.objects.filter(lead_id=OuterRef('pk'), start_datetime__gte=timezone.now()).order_by('start_datetime')[:5],
        'insights': LeadAIInsight.objects.filter(lead_id=OuterRef('pk'))[:1],
        'images': ProductReferenceImage.objects.filter(lead_id=OuterRef('pk')).select_related('uploaded_by').order_by('slot', 'uploaded_at', 'id')[:MAX_REFERENCE_IMAGES],
        'timeline': CRMAuditLog.objects.filter(module='leads', record_id=Cast(OuterRef('pk'), output_field=CharField())).select_related('actor', 'actor__employee_profile')[:50],
        'lifecycle': lifecycle,
    }
    annotations = {
        '_display_cad_to_bdt': Subquery(ExchangeRate.objects.order_by('-updated_at').values('cad_to_bdt')[:1]),
        '_record_content_type_id': Subquery(ContentType.objects.filter(app_label='crm', model='lead').values('pk')[:1]),
        '_current_user_favorite': Exists(FavoriteRecord.objects.filter(user_id=user.pk, content_type__app_label='crm', content_type__model='lead', object_id=OuterRef('pk'))),
        **{f'_display_linked_{index}': Exists(query) for index, query in enumerate(linked_queries().values())},
    }
    for name, page in pages.items():
        query = panels[name]
        counts = query.order_by().values('lead_id').annotate(total=Count('pk')).values('total')
        annotations['_display_count_' + name] = Subquery(counts[:1])
        start = (page - 1) * PAGE_SIZE
        panels[name] = query[start:start + PAGE_SIZE]
    annotations.update({'_display_' + name: display_rows_subquery(query) for name, query in panels.items()})
    return annotations, panels


def panel(lead, panels, name):
    return display_rows(getattr(lead, '_display_' + name), panels[name].model)


def attach_contacts(lead, panels):
    # Keep related-manager .exists() and .all() semantics without requerying.
    contacts = LeadContactPoint.objects.filter(lead=lead)
    contacts._result_cache = panel(lead, panels, 'contacts')
    contacts._prefetch_done = True
    lead._prefetched_objects_cache = {'contact_points': contacts}


def workflow_inputs(lead, panels, opportunities):
    lifecycles = panel(lead, panels, 'lifecycle')
    lifecycle = lifecycles[0] if lifecycles else None
    opportunity = None
    if lifecycle and lifecycle.opportunity_id:
        loaded = display_rows(lifecycle._display_opportunity, Opportunity)
        opportunity = loaded[0] if loaded else lifecycle.opportunity
        lifecycle.opportunity = opportunity
    else:
        latest = panel(lead, panels, 'latest_opportunity')
        opportunity = latest[0] if latest else None
    lead._workflow_opportunity = lead._display_latest_opportunity
    relationships = None
    if opportunity:
        relationships = {key: getattr(opportunity, key) for key in workflow_relationship_annotations()}
        opportunity._display_relationship_summary = relationships
    return dict(lifecycle=lifecycle, lifecycle_resolved=True, opportunity=opportunity, relationship_summary=relationships)
