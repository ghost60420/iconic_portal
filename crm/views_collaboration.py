"""Permission-scoped fragments for the existing Chatter and customer detail pages."""
import uuid
from pathlib import Path
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied,ValidationError
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponse
from django.conf import settings
from django.shortcuts import get_object_or_404,render
from django.urls import reverse
from django.views.decorators.http import require_http_methods
from crm.models import LeadComment,SystemActivityLog
from crm.services.collaboration import target_record,comments_for,can_write,validate_file,CATEGORIES,TARGET_FIELDS
from crm.services.financial_permissions import can_view_sensitive_financials,accessible_financial_sides
from crm.services.employee_profiles import employee_display_name

@login_required
@require_http_methods(['GET','POST'])
def collaboration_panel(request,kind,pk):
    from crm.services.operations_permissions import prepare_request_permissions
    prepare_request_permissions(request.user)
    record=target_record(request.user,kind,pk)
    if request.method=='POST' and (Path(settings.BASE_DIR)/'.modernization-release-hold').exists():
        return HttpResponse('Collaboration updates are temporarily paused while release verification finishes. Your draft has not been submitted; please retry shortly.',status=503)
    # Read the existing shared history without broadening any write target.
    qs=comments_for(request.user,kind,record,shared=request.method=='GET')
    try:
        if request.method=='POST':
            if not can_write(request.user):raise PermissionDenied
            action=request.POST.get('action','add')
            if action=='pin':
                if not request.POST.get('note_id','').isdigit():raise ValidationError('Choose a valid note.')
                note=get_object_or_404(qs,pk=request.POST.get('note_id'))
                if note.author_user_id!=request.user.pk and not request.user.is_superuser and not request.user.has_perm('crm.change_leadcomment'):raise PermissionDenied
                note.pinned=not note.pinned;note.save(update_fields=['pinned','updated_at'])
                SystemActivityLog.objects.create(actor=request.user,area='chatter',action='pin',object_id=str(note.pk),message='Pinned instruction changed')
            elif action=='add':
                content=request.POST.get('content','').strip();attachment=request.FILES.get('attachment');category=request.POST.get('category','other')
                if category not in CATEGORIES:raise ValidationError('Choose a valid category.')
                side=request.POST.get('financial_side','') if category=='finance' else ''
                if category=='finance' and (not can_view_sensitive_financials(request.user) or side not in accessible_financial_sides(request.user)):raise PermissionDenied
                if not content and not attachment:raise ValidationError('Add a note or a file.')
                if len(content)>20000:raise ValidationError('Notes may contain at most 20,000 characters.')
                validate_file(attachment)
                try:token=uuid.UUID(request.POST.get('submission_token',''))
                except ValueError:raise ValidationError('The draft token is invalid. Reload this panel.')
                if request.POST.get('reply_to') and not request.POST['reply_to'].isdigit():raise ValidationError('Choose a valid reply.')
                parent=get_object_or_404(qs,pk=request.POST['reply_to']) if request.POST.get('reply_to') else None
                # A reply cannot turn a confidential thread into a public note.
                if parent and parent.document_category=='finance':
                    category='finance';side=parent.financial_side
                target={TARGET_FIELDS[kind]:record}
                with transaction.atomic():
                    note,created=LeadComment.objects.get_or_create(submission_token=token,defaults=dict(target,author_user=request.user,author=employee_display_name(request.user),content=content or attachment.name,attachment=attachment,reply_to=parent,document_category=category,financial_side=side))
                    if note.author_user_id!=request.user.pk or getattr(note,TARGET_FIELDS[kind]+'_id')!=record.pk:raise PermissionDenied
                    if created:
                        from crm.services.chatter_mentions import notify_chatter_mentions,notify_chatter_reply
                        notify_chatter_mentions(note,request.user)
                        if parent:notify_chatter_reply(note,request.user)
                        SystemActivityLog.objects.create(actor=request.user,area='chatter',action='reply' if parent else 'note',object_id=str(note.pk),message='Record-linked note saved')
            else:raise ValidationError('Unknown note action.')
        filter_name=request.GET.get('filter','all')
        if filter_name=='files':qs=qs.exclude(attachment='').exclude(attachment__isnull=True)
        if filter_name=='pinned':qs=qs.filter(pinned=True)
        category=request.GET.get('category','')
        if category:
            if category not in CATEGORIES:raise ValidationError('Unknown document category.')
            qs=qs.filter(document_category=category)
        try:page=max(1,min(10000,int(request.GET.get('page','1'))))
        except ValueError:raise ValidationError('Invalid page.')
        if kind == 'customer' and filter_name in ('library', 'journey'):
            from crm.services.collaboration import customer_documents, customer_journey
            rows, more = customer_documents(request.user,record,category,page) if filter_name=='library' else customer_journey(request.user,record,page)
            return render(request,'crm/modernization/_customer_records.html',{'rows':rows,'filter':filter_name,'next_page':page+1 if more else None,'page':page,'category':category,'categories':CATEGORIES,'record':record})
        notes=list(qs[(page-1)*20:page*20+1]);more=len(notes)>20;notes=notes[:20]
        for note in notes:
            # Never quote confidential parent text through an older mixed thread.
            if note.reply_to_id and note.reply_to.document_category=='finance' and (not can_view_sensitive_financials(request.user) or note.reply_to.financial_side not in accessible_financial_sides(request.user)):
                note.reply_to=None
            note.file_label=Path(note.attachment.name).name if note.attachment else ''
            note.preview_image=Path(note.file_label).suffix.lower() in ('.jpg','.jpeg','.png','.webp')
            note.source_kind=next((source for source in ('production','opportunity','lead','customer','quotation','quick_quotation') if getattr(note,source+'_id')),kind)
            source_id=getattr(note,note.source_kind+'_id') or record.pk
            note.reply_url=reverse('collaboration_panel',args=[note.source_kind,source_id])
            note.source_label={'quick_quotation':'Quick Quotation'}.get(note.source_kind,note.source_kind.title())
            routes={'lead':'lead_detail','opportunity':'opportunity_detail','production':'production_detail','customer':'customer_detail','quotation':'cost_sheet_detail','quick_quotation':'quick_costing_detail'}
            note.source_url=reverse(routes[note.source_kind],args=[source_id])
        legacy_routes={'lead':'lead_detail','opportunity':'opportunity_detail','production':'production_detail'}
        legacy_url=reverse(legacy_routes[kind],args=[record.pk]) if kind in legacy_routes else ''
        if kind=='opportunity' and not record.lead_id:
            legacy_url=''  # The original opportunity note handler requires a linked lead.
        return render(request,'crm/modernization/_collaboration.html',{'kind':kind,'record':record,'notes':notes,'next_page':page+1 if more else None,'previous_page':page-1 if page>1 else None,'page':page,'filter':filter_name,'category':category,'categories':[x for x in CATEGORIES if x!='finance' or can_view_sensitive_financials(request.user)],'can_write':can_write(request.user),'financial_sides':sorted(accessible_financial_sides(request.user)) if can_view_sensitive_financials(request.user) else [],'submission_token':uuid.uuid4(),'legacy_note_url':legacy_url,'collaboration_url':reverse('collaboration_panel',args=[kind,record.pk])})
    except ValidationError as exc:return HttpResponseBadRequest('; '.join(exc.messages))
