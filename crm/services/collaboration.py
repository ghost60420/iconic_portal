"""Reuse Chatter and stored attachment relationships; never copy legacy files."""
from pathlib import Path
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404
from crm.models import LeadComment, Customer, CostingHeader, QuickCosting, ProductionOrder, Opportunity
from crm.services.operations_permissions import (can_access_operations_module, scope_production_orders,
    operations_group_names, has_operations_role, scope_sales_opportunities)
from crm.services.restricted_production import is_restricted_production_user
from crm.services.financial_permissions import can_view_sensitive_financials

CATEGORIES=('design','technical','sampling','sales','finance','production','shipping','other')
TARGET_FIELDS={'lead':'lead','opportunity':'opportunity','production':'production','customer':'customer','quotation':'quotation','quick_quotation':'quick_quotation'}

def quotation_scope(user,model=CostingHeader):
    qs=model.objects.all()
    if has_operations_role(user,'Sales') and not has_operations_role(user,'CEO','Director','Admin'):
        if model is CostingHeader:return qs.filter(quoted_by=user)
        return qs.filter(opportunity__in=scope_sales_opportunities(Opportunity.objects.all(),user))
    return qs

def target_record(user,kind,pk):
    if kind not in TARGET_FIELDS or is_restricted_production_user(user):raise PermissionDenied
    if kind=='production':
        if not can_access_operations_module(user,'production'):raise PermissionDenied
        return get_object_or_404(scope_production_orders(ProductionOrder.objects.all(),user),pk=pk)
    if kind in ('quotation','quick_quotation'):
        if not can_access_operations_module(user,'quotations'):raise PermissionDenied
        return get_object_or_404(quotation_scope(user,QuickCosting if kind=='quick_quotation' else CostingHeader),pk=pk)
    from crm.services.platform_tools import permitted_record
    record=permitted_record(user,kind,pk)
    if not record:raise PermissionDenied
    return record

def extended_comment_visibility(user):
    q=Q(pk__in=[])
    if is_restricted_production_user(user):return q
    unlinked=Q(lead__isnull=True,opportunity__isnull=True,production__isnull=True)
    if can_access_operations_module(user,'customers'):q|=unlinked & Q(customer__isnull=False,quotation__isnull=True,quick_quotation__isnull=True)
    if can_access_operations_module(user,'quotations'):
        q|=unlinked & (Q(quotation__in=quotation_scope(user))|Q(quick_quotation__in=quotation_scope(user,QuickCosting)))
    return q

def comments_for(user,kind,record,*,shared=False):
    from crm.services.chatter_permissions import visible_chatter_comments
    qs=visible_chatter_comments(user)
    if kind=='customer':
        qs=qs.filter(Q(customer_id=record.pk)|Q(lead__customer_id=record.pk)|Q(opportunity__customer_id=record.pk)|Q(opportunity__lead__customer_id=record.pk)|Q(production__customer_id=record.pk)|Q(quotation__customer_id=record.pk)|Q(quick_quotation__opportunity__customer_id=record.pk))
    elif shared and kind=='lead':
        qs=qs.filter(Q(lead_id=record.pk)|Q(opportunity__lead_id=record.pk)|Q(production__lead_id=record.pk))
    elif shared and kind=='opportunity':
        scope=Q(opportunity_id=record.pk)|Q(production__opportunity_id=record.pk)
        if record.lead_id:scope|=Q(lead_id=record.lead_id,opportunity__isnull=True,production__isnull=True)
        qs=qs.filter(scope)
    elif shared and kind=='production':
        scope=Q(production_id=record.pk)
        if record.opportunity_id:scope|=Q(opportunity_id=record.opportunity_id)
        if record.lead_id:scope|=Q(lead_id=record.lead_id,opportunity__isnull=True,production__isnull=True)
        qs=qs.filter(scope)
    else:qs=qs.filter(**{TARGET_FIELDS[kind]+'_id':record.pk})
    return qs.select_related('author_user__employee_profile','reply_to__author_user__employee_profile').order_by('-pinned','-created_at','-pk')


def initial_chatter_annotations(user, kind):
    """Pack the first authorized Chatter page into an existing detail SELECT.

    Reuses the same row and document scopes as the fragment endpoint. Counts and
    rows remain request-specific; no cross-user cache or new endpoint is used.
    """
    from django.db.models import Exists, OuterRef, Value, Count, Subquery, IntegerField
    from django.db.models.functions import Coalesce
    from crm.models import Lead
    from crm.services.platform_tools import display_rows_subquery, RECORD_CONFIGS, _base_queryset

    disabled = {'_compact_chatter_allowed': Value(False)}
    if kind not in TARGET_FIELDS or is_restricted_production_user(user):
        return disabled
    models = {'lead': Lead, 'opportunity': Opportunity, 'production': ProductionOrder,
              'customer': Customer, 'quotation': CostingHeader, 'quick_quotation': QuickCosting}
    model = models[kind]
    if kind == 'production':
        if not can_access_operations_module(user, 'production'):
            return disabled
        scope = scope_production_orders(model.objects.all(), user)
    elif kind in ('quotation', 'quick_quotation'):
        if not can_access_operations_module(user, 'quotations'):
            return disabled
        scope = quotation_scope(user, model)
    else:
        config = RECORD_CONFIGS[kind]
        if not can_access_operations_module(user, config.module):
            return disabled
        scope = _base_queryset(config, user)
    parent = model(pk=OuterRef('pk'))
    if kind in ('opportunity', 'production'):
        parent.lead_id = OuterRef('lead_id')
    if kind == 'production':
        parent.opportunity_id = OuterRef('opportunity_id')
    notes = comments_for(user, kind, parent, shared=True).select_related(None)
    count = notes.order_by().annotate(_group=Value(1)).values('_group').annotate(
        total=Count('pk', distinct=True)).values('total')
    # Keep joined author identity and parent text, not entire related business records.
    rows = notes.select_related('author_user__employee_profile', 'reply_to').only(
        *[field.attname for field in LeadComment._meta.concrete_fields],
        'author_user__id', 'author_user__username', 'author_user__first_name',
        'author_user__last_name', 'author_user__email',
        'author_user__employee_profile__id', 'author_user__employee_profile__user_id',
        'author_user__employee_profile__display_name', 'author_user__employee_profile__profile_photo',
        'author_user__employee_profile__position',
        'reply_to__id', 'reply_to__author', 'reply_to__content',
        'reply_to__document_category', 'reply_to__financial_side',
    )[:21]
    return {
        '_compact_chatter_allowed': Exists(scope.filter(pk=OuterRef('pk'))),
        '_compact_chatter_rows': display_rows_subquery(rows),
        '_compact_chatter_count': Coalesce(Subquery(count, output_field=IntegerField()), Value(0)),
    }


def collaboration_context(user, kind, record, notes, *, page=1, filter_name='all', category='', more=None):
    """One presentation contract for initial inline history and older-page fragments."""
    import uuid
    from django.urls import reverse
    from crm.services.financial_permissions import accessible_financial_sides
    sensitive = can_view_sensitive_financials(user)
    sides = sorted(accessible_financial_sides(user)) if sensitive else []
    notes = list(notes)
    if more is None:
        more = len(notes) > 20
    notes = notes[:20]
    routes = {'lead': 'lead_detail', 'opportunity': 'opportunity_detail',
              'production': 'production_detail', 'customer': 'customer_detail',
              'quotation': 'cost_sheet_detail', 'quick_quotation': 'quick_costing_detail'}
    for note in notes:
        if note.reply_to_id and note.reply_to.document_category == 'finance' and (
            not sensitive or note.reply_to.financial_side not in sides
        ):
            note.reply_to = None
        note.file_label = Path(note.attachment.name).name if note.attachment else ''
        note.preview_image = Path(note.file_label).suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp')
        note.source_kind = next((source for source in ('production', 'opportunity', 'lead', 'customer', 'quotation', 'quick_quotation') if getattr(note, source + '_id')), kind)
        source_id = getattr(note, note.source_kind + '_id') or record.pk
        note.reply_url = reverse('collaboration_panel', args=[note.source_kind, source_id])
        note.source_label = {'quick_quotation': 'Quick Quotation'}.get(note.source_kind, note.source_kind.title())
        note.source_url = reverse(routes[note.source_kind], args=[source_id])
    legacy_url = reverse(routes[kind], args=[record.pk]) if kind in ('lead', 'opportunity', 'production') else ''
    if kind == 'opportunity' and not record.lead_id:
        legacy_url = ''
    return {'kind': kind, 'record': record, 'notes': notes,
            'next_page': page + 1 if more else None, 'previous_page': page - 1 if page > 1 else None,
            'page': page, 'filter': filter_name, 'category': category,
            'categories': [x for x in CATEGORIES if x != 'finance' or sensitive],
            'can_write': can_write(user), 'financial_sides': sides,
            'submission_token': uuid.uuid4(), 'legacy_note_url': legacy_url,
            'collaboration_url': reverse('collaboration_panel', args=[kind, record.pk])}


def attach_initial_chatter(request, kind, record, context):
    """Hydrate only data already authorized and selected in this request's GET."""
    from crm.services.platform_tools import display_rows
    if request.method != 'GET' or not hasattr(record, '_compact_chatter_allowed'):
        return
    allowed = bool(record._compact_chatter_allowed)
    context['compact_chatter_blocked'] = not allowed
    if allowed:
        notes = display_rows(record._compact_chatter_rows, LeadComment)
        context['initial_collaboration_context'] = collaboration_context(request.user, kind, record, notes)

def visible_opportunity_documents(user,queryset):
    """Costing files retain sales access. Explicit finance files require scope.

    Old unclassified finance documents have no verified country relationship;
    only existing users authorized for both countries may read those files.
    """
    from crm.services.financial_permissions import accessible_financial_sides
    if not can_view_sensitive_financials(user) or set(accessible_financial_sides(user))!={'CA','BD'}:
        queryset=queryset.exclude(doc_type__in=('invoice','payment','financial'))
    return queryset

def can_write(user):
    return user.is_superuser or 'read only' not in operations_group_names(user)

def validate_file(upload):
    if not upload:return
    if upload.size>15*1024*1024:raise ValidationError('Files must be 15 MiB or smaller.')
    extension=Path(upload.name).suffix.lower()
    if extension not in {'.pdf','.png','.jpg','.jpeg','.webp','.docx','.xlsx','.txt','.csv'}:raise ValidationError('Use PDF, JPG, PNG, WEBP, DOCX, XLSX, TXT or CSV.')
    head=upload.read(12);upload.seek(0)
    if extension=='.pdf' and not head.startswith(b'%PDF-'):raise ValidationError('The file is not a valid PDF.')
    if extension in {'.png','.jpg','.jpeg','.webp'}:
        from PIL import Image
        try:
            im=Image.open(upload);im.verify()
        except Exception:raise ValidationError('The image could not be verified.')
        finally:upload.seek(0)
    if extension in {'.docx','.xlsx'}:
        from zipfile import ZipFile,BadZipFile
        try:
            with ZipFile(upload) as z:
                names=z.namelist();expected='word/document.xml' if extension=='.docx' else 'xl/workbook.xml'
                if expected not in names or '[Content_Types].xml' not in names or len(names)>5000 or sum(i.file_size for i in z.infolist())>100*1024*1024:raise ValidationError('The document package is invalid or too large.')
        except BadZipFile:raise ValidationError('The document package is invalid.')
        finally:upload.seek(0)

def customer_documents(user,customer,category='',page=1,*,reference_only=False,document_keys=None):
    """One UNION query over authorized stored files; categories never copy bytes."""
    from django.db.models import F,Value,CharField
    from crm.models import Opportunity,OpportunityFile,OpportunityDocument,ProductionOrderAttachment,ProductReferenceImage
    from crm.services.operations_permissions import scope_sales_opportunities,scope_sales_leads
    from crm.services.chatter_permissions import visible_chatter_comments
    from crm.models import Lead
    def rows(qs,path,label,stamp,source,cat):
        return qs.order_by().annotate(doc_path=F(path),doc_label=F(label),doc_date=F(stamp),doc_source=Value(source,output_field=CharField()),doc_category=F(cat[1:]) if cat.startswith('@') else Value(cat,output_field=CharField())).values('pk','doc_path','doc_label','doc_date','doc_source','doc_category')
    notes=comments_for(user,'customer',customer).exclude(attachment='').exclude(attachment__isnull=True)
    if reference_only:notes=notes.exclude(document_category='finance')
    streams=[rows(notes,'attachment','content','created_at','Chatter','@document_category')]
    if can_access_operations_module(user,'leads'):
        leads=scope_sales_leads(Lead.objects.filter(customer=customer),user).exclude(attachment='').exclude(attachment__isnull=True)
        streams.append(rows(leads,'attachment','account_brand','created_date','Lead attachment','other'))
    if can_access_operations_module(user,'opportunities'):
        opportunities=scope_sales_opportunities(Opportunity.objects.filter(Q(customer=customer)|Q(lead__customer=customer)),user)
        streams.append(rows(OpportunityFile.objects.filter(opportunity__in=opportunities),'file','original_name','uploaded_at','Opportunity file','other'))
        docs=OpportunityDocument.objects.filter(opportunity__in=opportunities)
        docs=visible_opportunity_documents(user,docs)
        if reference_only:docs=docs.exclude(doc_type__in=('invoice','payment','financial'))
        streams.append(rows(docs,'file','original_name','uploaded_at','Opportunity document','sales'))
    if can_access_operations_module(user,'production'):
        orders=scope_production_orders(ProductionOrder.objects.filter(customer=customer),user)
        # Reused links are already represented by their original authorized source.
        streams.append(rows(ProductionOrderAttachment.objects.filter(order__in=orders).exclude(reference_metadata__has_key='source'),'file','name','created_at','Production','production'))
    references=Q(pk__in=[])
    if can_access_operations_module(user,'leads'):
        references|=Q(lead__in=scope_sales_leads(Lead.objects.filter(customer=customer),user))
    if can_access_operations_module(user,'opportunities'):
        references|=Q(opportunity__in=opportunities)
    if can_access_operations_module(user,'production'):
        references|=Q(production_order__in=orders)
    streams.append(rows(ProductReferenceImage.objects.filter(references),'image','caption','uploaded_at','Product reference','design'))
    from crm.services.financial_permissions import can_download_financial_document,scope_invoices_for_user,scope_finance_operations_for_user
    if not reference_only and can_download_financial_document(user):
        from crm.models import FinancialDocument,Invoice,FinanceOperation
        invoices=scope_invoices_for_user(Invoice.objects.filter(customer=customer),user)
        operations=scope_finance_operations_for_user(FinanceOperation.objects.filter(customer=customer),user)
        linked=Q(content_type__app_label='crm',content_type__model='invoice',object_id__in=invoices.values('pk'))|Q(content_type__app_label='crm',content_type__model='financeoperation',object_id__in=operations.values('pk'))
        streams.append(rows(FinancialDocument.objects.filter(linked),'file','description','created_at','Financial evidence','finance'))
    if category:streams=[qs.filter(doc_category=category) for qs in streams]
    if document_keys is not None:
        selected=Q(pk__in=[])
        for source,ids in document_keys.items():selected|=Q(doc_source=source,pk__in=ids)
        streams=[qs.filter(selected) for qs in streams]
    query=streams[0]
    if len(streams)>1:query=query.union(*streams[1:])
    result=list(query.order_by('-doc_date','pk')[(page-1)*20:page*20+1])
    from django.urls import reverse
    from urllib.parse import quote
    for row in result:
        row['doc_label']=row['doc_label'][:255 if reference_only else 100] or Path(row['doc_path']).name
        row['doc_url']=reverse('financial_document_download',args=[row['pk']]) if row['doc_source']=='Financial evidence' else '/media/'+quote(row['doc_path'])
    return result[:20],len(result)>20

def customer_journey(user,customer,page=1):
    """Paginated UNION of actual timestamps, scoped independently per source."""
    from django.db.models import F,Value,CharField
    from crm.models import CustomerEvent,CustomerNote,Lead,Invoice,InvoicePayment,Shipment,ProductionStage
    from crm.services.operations_permissions import scope_sales_leads
    from crm.services.financial_permissions import scope_invoices_for_user
    def events(qs,label,stamp,source):
        return qs.filter(**{stamp+'__isnull':False}).order_by().annotate(event_text=F(label),event_date=F(stamp),event_source=Value(source,output_field=CharField()),event_precision=Value('date' if qs.model._meta.get_field(stamp).get_internal_type()=='DateField' else 'datetime',output_field=CharField())).values('pk','event_text','event_date','event_source','event_precision')
    opportunities=scope_sales_opportunities(Opportunity.objects.filter(Q(customer=customer)|Q(lead__customer=customer)),user) if can_access_operations_module(user,'opportunities') else Opportunity.objects.none()
    orders=scope_production_orders(ProductionOrder.objects.filter(customer=customer),user) if can_access_operations_module(user,'production') else ProductionOrder.objects.none()
    recorded=CustomerEvent.objects.filter(customer=customer).filter(Q(opportunity__isnull=True)|Q(opportunity__in=opportunities)).filter(Q(production__isnull=True)|Q(production__in=orders))
    streams=[events(recorded,'title','created_at','Recorded customer event'),events(CustomerNote.objects.filter(customer=customer),'content','created_at','Customer note'),events(comments_for(user,'customer',customer),'content','created_at','Communication')]
    if can_access_operations_module(user,'leads'):
        streams.append(events(scope_sales_leads(Lead.objects.filter(customer=customer),user),'account_brand','created_date','Inquiry record created'))
    if can_access_operations_module(user,'opportunities'):
        streams.append(events(opportunities,'opportunity_id','created_date','Opportunity created'))
    if can_access_operations_module(user,'quotations'):
        quotes=quotation_scope(user).filter(customer=customer)
        streams.extend([events(quotes,'quotation_number','quoted_at','Quotation issued'),events(quotes,'quotation_number','quotation_approved_at','Quotation approved')])
    if can_access_operations_module(user,'production'):
        streams.append(events(orders,'title','created_at','Production order created'))
        stages=ProductionStage.objects.filter(order__in=orders)
        streams.extend([events(stages,'display_name','actual_started_at','Production stage started'),events(stages,'display_name','actual_completed_at','Production stage completed')])
    if can_access_operations_module(user,'invoices'):
        invoices=scope_invoices_for_user(Invoice.objects.filter(customer=customer),user)
        streams.append(events(invoices,'invoice_number','created_at','Invoice record created'))
        streams.append(events(InvoicePayment.objects.filter(invoice__in=invoices),'invoice__invoice_number','created_at','Payment recorded · see authorized invoice'))
    if can_access_operations_module(user,'shipping'):
        shipments=Shipment.objects.filter(customer=customer).filter(Q(order__in=orders)|Q(opportunity__in=opportunities)|Q(order__isnull=True,opportunity__isnull=True))
        streams.extend([events(shipments,'tracking_number','created_at','Shipment record created'),events(shipments,'tracking_number','delivered_at','Delivery recorded')])
    result=list(streams[0].union(*streams[1:]).order_by('-event_date','event_source','pk')[(page-1)*20:page*20+1])
    return result[:20],len(result)>20
