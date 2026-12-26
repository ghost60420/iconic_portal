"""Reference metadata for the existing production Files & Photos workflow.

Uses ProductionOrder/Attachment, customer_documents and protected media. There
is no new page, storage backend, production transition or accounting operation.
"""
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from django import forms
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.http import HttpResponse
from django.middleware.csrf import get_token
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from crm.models import ProductionOrder, ProductionOrderAttachment, SystemActivityLog
from crm.services.collaboration import can_write, customer_documents, validate_file
from crm.services.operations_permissions import can_access_operations_module, scope_production_orders
from crm.services.restricted_production import is_restricted_production_user
from crm.services.product_reference_images import MAX_REFERENCE_IMAGES, MAX_REFERENCE_IMAGE_UPLOAD_BYTES

REFERENCE_TYPES = (
    ('design_mockup', 'Design Mockup'), ('reference_pictures', 'Reference Pictures'),
    ('tech_pack', 'Tech Pack'), ('approved_sample', 'Approved Sample'),
    ('fabric_reference', 'Fabric Reference'), ('color_reference', 'Color Reference'),
    ('measurement_chart', 'Measurement Chart'), ('print_reference', 'Print Reference'),
    ('embroidery_reference', 'Embroidery Reference'), ('accessories_reference', 'Accessories Reference'),
    ('label_packaging', 'Label and Packaging'), ('previous_production', 'Previous Production'),
    ('other', 'Other / Custom'),
)
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp'}
PAGE_SIZE = 20
TOKEN_SALT = 'production-reference-source-v1'


def revision(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class ReferenceSetupForm(forms.Form):
    types = forms.MultipleChoiceField(label='Reference Image Style', choices=REFERENCE_TYPES,
                                     required=False, widget=forms.CheckboxSelectMultiple)
    custom_type = forms.CharField(label='Custom reference type', max_length=160, required=False)
    notes = forms.CharField(label='Reference Notes and Instructions', max_length=10000,
                           required=False, widget=forms.Textarea(attrs={'rows': 3}))
    revision = forms.CharField(widget=forms.HiddenInput)

    def clean(self):
        cleaned = super().clean()
        if 'other' in cleaned.get('types', []) and not cleaned.get('custom_type'):
            self.add_error('custom_type', 'Describe the custom reference type.')
        return cleaned


class ReferenceFileForm(forms.Form):
    category = forms.ChoiceField(label='Reference category', choices=(('', 'Not categorized'),) + REFERENCE_TYPES, required=False)
    custom_type = forms.CharField(label='Custom reference type', max_length=160, required=False)
    instructions = forms.CharField(label='Instructions for this reference', max_length=5000,
                                  required=False, widget=forms.Textarea(attrs={'rows': 2}))
    customer_approved = forms.BooleanField(label='Customer approval received', required=False)
    approval_reference = forms.CharField(label='Customer approval evidence / reference', max_length=500, required=False,
                                        help_text='Identify the customer message, dated approval or approved document. Selecting a reference type does not approve it.')

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('category') == 'other' and not cleaned.get('custom_type'):
            self.add_error('custom_type', 'Describe the custom reference type.')
        if cleaned.get('customer_approved') and not cleaned.get('approval_reference'):
            self.add_error('approval_reference', 'Record the customer approval evidence before marking this reference approved.')
        return cleaned


def can_manage(user):
    return (not is_restricted_production_user(user) and
            can_access_operations_module(user, 'production') and can_write(user))


def page_number(raw):
    try:
        value = int(raw or 1)
    except (TypeError, ValueError):
        raise ValidationError('Choose a valid file page.')
    if not 1 <= value <= 10000:
        raise ValidationError('Choose a valid file page.')
    return value


def _customer(order):
    return order.customer if order.customer_id else None


def _source_rows(user, order, attachments):
    keys = defaultdict(list)
    for attachment in attachments:
        source = attachment.reference_metadata.get('source')
        if source:
            keys[source['kind']].append(source['id'])
    if not keys or not order.customer_id:
        return {}
    rows, _ = customer_documents(user, _customer(order), reference_only=True, document_keys=keys)
    return {(row['doc_source'], row['pk']): row for row in rows}


def reference_context(order, attachments, user, page=1, *, images=()):
    """At most one additional library query for twenty reused links, never N+1."""
    more = len(attachments) > PAGE_SIZE
    attachments = attachments[:PAGE_SIZE]
    sources = _source_rows(user, order, attachments)
    files = []
    for attachment in attachments:
        meta = attachment.reference_metadata
        source = meta.get('source')
        if source:
            authorized = sources.get((source['kind'], source['id']))
            if not authorized or authorized['doc_path'] != attachment.file.name:
                continue
        files.append({
            'record': attachment, 'meta': meta, 'image': Path(attachment.file.name).suffix.lower() in IMAGE_EXTENSIONS,
            'category': dict(REFERENCE_TYPES).get(meta.get('category'), 'Not categorized'),
            'form': ReferenceFileForm(initial=meta, prefix=f'ref-{attachment.pk}'),
            'revision': revision(meta),
        })
    setup = dict(order.reference_setup)
    setup['revision'] = revision(order.reference_setup)
    return {'reference_setup_form': ReferenceSetupForm(initial=setup),
            'reference_file_form': ReferenceFileForm(auto_id='p10c2-upload-%s'), 'reference_files': files,
            'reference_type_labels': [(key, label) for key, label in REFERENCE_TYPES if key in setup.get('types', [])],
            'reference_images': [image for image in images if image.image.name not in {item['record'].file.name for item in files}],
            'can_manage_references': can_manage(user), 'reference_page': page,
            'reference_next_page': page + 1 if more else None,
            'reference_previous_page': page - 1 if page > 1 else None}


def library_response(request, pk):
    if not can_manage(request.user):
        raise PermissionDenied
    order = get_object_or_404(scope_production_orders(ProductionOrder.objects.select_related('customer'), request.user), pk=pk)
    # This is part of the open production visit, not another recent-record event.
    request._crm_record_descriptor = ((request.user.pk, 'production', str(order.pk)), None)
    page = page_number(request.GET.get('reference_page'))
    rows, more = customer_documents(request.user, _customer(order), page=page, reference_only=True) if order.customer_id else ([], False)
    for row in rows:
        row['source_token'] = signing.dumps({'order': order.pk, 'customer': order.customer_id,
                                            'kind': row['doc_source'], 'id': row['pk'], 'path': row['doc_path']}, salt=TOKEN_SALT)
        row['image'] = Path(row['doc_path']).suffix.lower() in IMAGE_EXTENSIONS
    return HttpResponse(render_to_string('crm/partials/production_reference_library.html', {
        'request': request, 'user': request.user, 'csrf_token': get_token(request),
        'order': order, 'reference_library_rows': rows, 'reference_page': page,
        'reference_next_page': page + 1 if more else None,
        'reference_previous_page': page - 1 if page > 1 else None,
    }))


def _audit(request, order, action, before, after):
    if before == after:
        return
    SystemActivityLog.objects.create(actor=request.user, area='production', action=action,
        model_label='crm.ProductionOrder', object_id=str(order.pk), path=request.path,
        method='POST', message='Production reference information updated',
        meta_json=json.dumps({'before': before, 'after': after}, ensure_ascii=False))


def _metadata(form, user, previous=None):
    previous = previous or {}
    result = {**previous, **form.cleaned_data}
    approval_changed = any(result.get(key) != previous.get(key) for key in ('customer_approved', 'approval_reference'))
    if result.get('customer_approved') and (approval_changed or not previous.get('approval_recorded_at')):
        result.update(approval_recorded_at=timezone.now().isoformat(), approval_recorded_by=user.pk)
    elif not result.get('customer_approved'):
        result.pop('approval_recorded_at', None)
        result.pop('approval_recorded_by', None)
    return result


class ReferenceSubmissionError(ValidationError):
    def __init__(self, form):
        self.form = form
        super().__init__('Review the highlighted reference fields.')


def save_reference_action(request, pk):
    """Existing attachment POST endpoint; all writes are scoped and audited."""
    if not can_manage(request.user):
        raise PermissionDenied
    written_files = []
    try:
        with transaction.atomic():
            order = get_object_or_404(scope_production_orders(
                ProductionOrder.objects.select_related('customer').select_for_update(), request.user), pk=pk)
            action = request.POST.get('reference_action', 'upload')
            if action == 'setup':
                form = ReferenceSetupForm(request.POST)
                if not form.is_valid():
                    raise ReferenceSubmissionError(form)
                before = order.reference_setup
                if form.cleaned_data['revision'] != revision(before):
                    raise ValidationError('Reference instructions changed in another session. Reload and review before saving.')
                after = {key: form.cleaned_data[key] for key in ('types', 'custom_type', 'notes')}
                if not ProductionOrder.objects.filter(pk=pk, reference_setup=before).update(reference_setup=after):
                    raise ValidationError('Reference instructions changed. Reload before saving.')
                _audit(request, order, 'reference_setup', before, after)
                return {'message': 'Reference types and instructions saved.', 'revision': revision(after)}
            if action == 'update':
                try:
                    attachment_id = int(request.POST.get('reference_id', ''))
                    if not 0 < attachment_id < 2**63: raise ValueError
                except (TypeError, ValueError):
                    raise ValidationError('Choose a valid reference.')
                attachment = get_object_or_404(ProductionOrderAttachment, order=order, pk=attachment_id)
                if attachment.reference_metadata.get('source'):
                    source = attachment.reference_metadata['source']
                    row = _source_rows(request.user, order, [attachment]).get((source['kind'], source['id']))
                    if not row or row['doc_path'] != attachment.file.name:
                        raise PermissionDenied
                form = ReferenceFileForm(request.POST, prefix=f'ref-{attachment.pk}')
                if not form.is_valid():
                    raise ReferenceSubmissionError(form)
                before = attachment.reference_metadata
                if request.POST.get('reference_revision') != revision(before):
                    raise ValidationError('This reference changed in another session. Reload before saving.')
                after = _metadata(form, request.user, before)
                if not ProductionOrderAttachment.objects.filter(pk=attachment.pk, reference_metadata=before).update(reference_metadata=after):
                    raise ValidationError('This reference changed. Reload before saving.')
                _audit(request, order, 'reference_file', {'id': attachment.pk, **before}, {'id': attachment.pk, **after})
                return {'message': 'Reference instructions saved.', 'revision': revision(after)}
            if action not in {'upload', 'link'}:
                raise ValidationError('Unknown reference action.')
            form = ReferenceFileForm(request.POST)
            if not form.is_valid():
                raise ReferenceSubmissionError(form)
            metadata = _metadata(form, request.user)
            if action == 'link':
                try:
                    token = signing.loads(request.POST.get('source_token', ''), salt=TOKEN_SALT, max_age=3600)
                except signing.BadSignature:
                    raise ValidationError('The file selection expired. Open the customer library again.')
                if token['order'] != order.pk or token['customer'] != order.customer_id:
                    raise PermissionDenied
                rows, _ = customer_documents(request.user, _customer(order), reference_only=True,
                    document_keys={token['kind']: [token['id']]})
                row = next((row for row in rows if row['doc_path'] == token['path']), None)
                if not row:
                    raise PermissionDenied
                storage = ProductionOrderAttachment._meta.get_field('file').storage
                if not storage.exists(row['doc_path']):
                    raise ValidationError('The original file is missing. Ask the document owner to restore it before linking.')
                # An existing local attachment is reused directly, not linked twice.
                if ProductionOrderAttachment.objects.filter(order=order, file=row['doc_path']).exists():
                    return 'This reference is already attached; no duplicate was created.'
                metadata['source'] = {'kind': token['kind'], 'id': token['id']}
                key = revision({'order': order.pk, 'path': row['doc_path']})
                attachment, created = ProductionOrderAttachment.objects.get_or_create(reference_key=key,
                    defaults={'order': order, 'file': row['doc_path'], 'name': row['doc_label'], 'reference_metadata': metadata})
                if created:
                    _audit(request, order, 'reference_link', None, {'id': attachment.pk, **metadata})
                return 'Existing customer file linked without another upload.' if created else 'This reference is already linked.'
            uploads = request.FILES.getlist('file')
            if not uploads or len(uploads) > MAX_REFERENCE_IMAGES:
                raise ValidationError(f'Select between 1 and {MAX_REFERENCE_IMAGES} files per upload.')
            prepared = []
            for upload in uploads:
                validate_file(upload)
                if Path(upload.name).suffix.lower() in IMAGE_EXTENSIONS and upload.size > MAX_REFERENCE_IMAGE_UPLOAD_BYTES:
                    raise ValidationError('Reference images must be 8 MiB or smaller.')
                digest = hashlib.sha256()
                for chunk in upload.chunks():
                    digest.update(chunk)
                upload.seek(0)
                prepared.append((upload, digest.hexdigest()))
            created_count = 0
            for upload, digest in prepared:
                key = revision({'order': order.pk, 'sha256': digest})
                attachment, created = ProductionOrderAttachment.objects.get_or_create(reference_key=key,
                    defaults={'order': order, 'file': '', 'name': (request.POST.get('name') or Path(upload.name).name)[:255],
                              'reference_metadata': {**metadata, 'sha256': digest}})
                if created:
                    # Reserve the unique key before writing bytes; retries do not write a second file.
                    attachment.file.save(Path(upload.name).name, upload, save=False)
                    written_files.append((attachment.file.storage, attachment.file.name))
                    attachment.save(update_fields=['file'])
                    created_count += 1
                    _audit(request, order, 'reference_upload', None, {'id': attachment.pk, **metadata})
            return f'{created_count} file(s) added. Existing duplicate files were retained without another upload.'
    except Exception:
        for storage, name in written_files:
            if not ProductionOrderAttachment.objects.filter(file=name).exists():
                storage.delete(name)
        raise
