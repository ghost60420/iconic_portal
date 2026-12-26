import io
import json
import tempfile
from pathlib import Path
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from PIL import Image
from crm.models import Customer, Lead, LeadComment, ProductionOrder, ProductionOrderAttachment, UserAccess, SystemActivityLog
from crm.services.production_references import REFERENCE_TYPES, revision


class ProductionReferenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users=get_user_model()
        cls.ceo=users.objects.create_superuser('reference-ceo', password='isolated-test')
        cls.manager=users.objects.create_user('reference-manager');cls.manager.groups.add(Group.objects.get_or_create(name='Production')[0])
        cls.sales=users.objects.create_user('reference-sales');cls.sales.groups.add(Group.objects.get_or_create(name='Sales')[0])
        cls.finance=users.objects.create_user('reference-finance');cls.finance.groups.add(Group.objects.get_or_create(name='Finance')[0])
        cls.restricted=users.objects.create_user(pk=16,username='reference-restricted');cls.restricted.groups.add(Group.objects.get_or_create(name='Assigned Production Only')[0])
        cls.restricted.groups.add(Group.objects.get_or_create(name='Production')[0])
        for user in (cls.manager,cls.sales,cls.finance,cls.restricted):
            UserAccess.objects.filter(user=user).update(**{f.name:False for f in UserAccess._meta.fields if f.name.startswith('can_')})
        cls.customer=Customer.objects.create(account_brand='Reference training customer')
        cls.other_customer=Customer.objects.create(account_brand='Other reference customer')
        cls.order=ProductionOrder.objects.create(title='Reference test order',customer=cls.customer,assigned_production_manager=cls.manager,style_name='Original manual style',notes='Original historical notes',extra_order_note='Keep original instructions',style_image='production_styles/original.png')
        cls.restricted_order=ProductionOrder.objects.create(title='Assigned order',customer=cls.customer,assigned_production_manager=cls.restricted)
        cls.legacy=ProductionOrderAttachment.objects.create(order=cls.order,file='production_attachments/legacy.pdf',name='Historical manual reference')
        cls.customer_note=LeadComment.objects.create(customer=cls.customer,content='Existing technical reference',attachment='chatter_attachments/customer.pdf',document_category='technical',author_user=cls.ceo)
        cls.financial_note=LeadComment.objects.create(customer=cls.customer,content='Confidential financial evidence',attachment='chatter_attachments/financial.pdf',document_category='finance',financial_side='CA',author_user=cls.ceo)
        cls.other_note=LeadComment.objects.create(customer=cls.other_customer,content='Other customer document',attachment='chatter_attachments/other.pdf',document_category='technical',author_user=cls.ceo)

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.settings=override_settings(MEDIA_ROOT=self.temp.name);self.settings.enable();self.addCleanup(self.settings.disable)
        for path in ('production_attachments/legacy.pdf','chatter_attachments/customer.pdf','chatter_attachments/financial.pdf','chatter_attachments/other.pdf'):
            p=Path(self.temp.name)/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'%PDF-1.4\n%%EOF')
        p=Path(self.temp.name)/'production_styles/original.png';p.parent.mkdir(exist_ok=True);p.write_bytes(self.image().read())
        self.client.force_login(self.ceo)

    def image(self,name='reference.png',color='navy'):
        stream=io.BytesIO();Image.new('RGB',(40,40),color).save(stream,'PNG')
        return SimpleUploadedFile(name,stream.getvalue(),content_type='image/png')

    def post(self,data,order=None):
        return self.client.post(reverse('production_attachment_add',args=[(order or self.order).pk]),data,HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def setup_payload(self,**kwargs):
        self.order.refresh_from_db()
        return {'reference_action':'setup','types':['reference_pictures','tech_pack'],'notes':'Exact reference instructions','custom_type':'','revision':revision(self.order.reference_setup),**kwargs}

    def library(self,**params):
        return self.client.get(reverse('production_detail',args=[self.order.pk]),{'production_panel':'files','reference_library':'1',**params})

    def source_token(self,source='Chatter',pk=None):
        response=self.library();self.assertEqual(response.status_code,200)
        return next(row['source_token'] for row in response.context['reference_library_rows'] if row['doc_source']==source and row['pk']==(pk or self.customer_note.pk))

    def test_standard_types_and_save_without_attachments_preserves_historical_fields(self):
        before=ProductionOrder.objects.values().get(pk=self.order.pk);files=list(self.order.attachments.values())
        response=self.post(self.setup_payload(types=[key for key,label in REFERENCE_TYPES],custom_type='Custom cutting board'))
        self.assertEqual(response.status_code,200)
        after=ProductionOrder.objects.values().get(pk=self.order.pk)
        self.assertEqual(after.pop('reference_setup')['types'],[key for key,label in REFERENCE_TYPES]);before.pop('reference_setup')
        self.assertEqual(before,after);self.assertEqual(files,list(self.order.attachments.values()))
        response=self.client.get(reverse('production_detail',args=[self.order.pk]),{'production_panel':'files'})
        for key,label in REFERENCE_TYPES:self.assertContains(response,label)
        self.assertContains(response,'Exact reference instructions')

    def test_other_type_and_notes_validation_does_not_write_or_discard_client_values(self):
        response=self.post(self.setup_payload(types=['other'],notes='Preserve typed notes'))
        self.assertEqual(response.status_code,400);self.assertIn('custom_type',response.json()['errors'])
        self.order.refresh_from_db();self.assertEqual(self.order.reference_setup,{})
        self.assertEqual(self.post(self.setup_payload(types=['not-a-type'])).status_code,400)
        self.assertEqual(self.post(self.setup_payload(types=[],custom_type='Kept for later')).status_code,200)
        self.order.refresh_from_db();self.assertEqual(self.order.reference_setup['custom_type'],'Kept for later')

    def test_stale_setup_does_not_overwrite_newer_instructions(self):
        first=self.setup_payload();self.assertEqual(self.post(first).status_code,200)
        self.assertEqual(self.post({**first,'notes':'stale overwrite'}).status_code,400)
        self.order.refresh_from_db();self.assertEqual(self.order.reference_setup['notes'],first['notes'])

    def test_multiple_images_pdf_and_retry_deduplicate_bytes(self):
        before=len(list(Path(self.temp.name).rglob('*.*')))
        payload=lambda:{'file':[self.image(),self.image('second.png','green'),SimpleUploadedFile('tech.pdf',b'%PDF-1.4\nnew technical reference\n%%EOF')],'category':'tech_pack'}
        self.assertEqual(self.post(payload()).status_code,200);self.assertEqual(self.order.attachments.count(),4)
        self.assertEqual(self.post(payload()).status_code,200);self.assertEqual(self.order.attachments.count(),4)
        self.assertEqual(len(list(Path(self.temp.name).rglob('*.*'))),before+3)

    def test_invalid_upload_batch_is_atomic_and_file_limits_are_kept(self):
        response=self.post({'file':[self.image(),SimpleUploadedFile('bad.pdf',b'not a PDF')]})
        self.assertEqual(response.status_code,400);self.assertEqual(self.order.attachments.count(),1)
        self.assertEqual(self.post({'file':SimpleUploadedFile('script.html',b'<script>bad</script>')}).status_code,400)
        self.assertEqual(self.post({'file':[self.image(f'{n}.png') for n in range(7)]}).status_code,400)
        huge=SimpleUploadedFile('large.png',self.image().read()+b'\0'*(8*1024*1024),content_type='image/png')
        self.assertEqual(self.post({'file':huge}).status_code,400)
        self.assertEqual(self.order.attachments.count(),1)

    def test_customer_approval_requires_evidence_not_type_name(self):
        self.assertEqual(self.post({'file':self.image(),'category':'approved_sample'}).status_code,200)
        item=self.order.attachments.exclude(pk=self.legacy.pk).get();self.assertFalse(item.reference_metadata['customer_approved'])
        self.assertEqual(self.post({'file':self.image('different.png','red'),'customer_approved':'on'}).status_code,400)
        payload={'reference_action':'update','reference_id':item.pk,'reference_revision':revision(item.reference_metadata),f'ref-{item.pk}-category':'approved_sample',f'ref-{item.pk}-customer_approved':'on',f'ref-{item.pk}-approval_reference':'Customer email dated 2026-12-20',f'ref-{item.pk}-instructions':'Use approved print placement'}
        self.assertEqual(self.post(payload).status_code,200);item.refresh_from_db()
        self.assertTrue(item.reference_metadata['customer_approved']);self.assertEqual(item.reference_metadata['approval_recorded_by'],self.ceo.pk)
        self.assertEqual(self.post(payload).status_code,400)
        self.assertTrue(SystemActivityLog.objects.filter(action='reference_file').exists())

    def test_legacy_file_can_receive_metadata_without_changing_original_file(self):
        payload={'reference_action':'update','reference_id':self.legacy.pk,'reference_revision':revision({}),f'ref-{self.legacy.pk}-category':'other',f'ref-{self.legacy.pk}-custom_type':'Historic sample',f'ref-{self.legacy.pk}-instructions':'Original reference retained'}
        old=list(self.order.attachments.values_list('file','name','created_at'))
        self.assertEqual(self.post(payload).status_code,200)
        self.assertEqual(old,list(self.order.attachments.values_list('file','name','created_at')))

    def test_existing_customer_file_is_linked_without_copy_or_duplicate(self):
        token=self.source_token();before={str(p) for p in Path(self.temp.name).rglob('*')}
        data={'reference_action':'link','source_token':token}
        self.assertEqual(self.post(data).status_code,200);self.assertEqual(self.post(data).status_code,200)
        self.assertEqual(self.order.attachments.count(),2)
        self.assertEqual(before,{str(p) for p in Path(self.temp.name).rglob('*')})
        self.assertEqual(self.order.attachments.exclude(pk=self.legacy.pk).get().file.name,self.customer_note.attachment.name)

    def test_financial_other_customer_and_tampered_sources_are_rejected(self):
        response=self.library();self.assertNotContains(response,'Confidential financial evidence');self.assertNotContains(response,'Other customer document')
        token=self.source_token()
        self.assertEqual(self.post({'reference_action':'link','source_token':token+'x'}).status_code,400)
        self.assertEqual(self.post({'reference_action':'link','source_token':token},order=self.restricted_order).status_code,403)
        self.assertEqual(self.post({'reference_action':'update','reference_id':'not-an-id'}).status_code,400)

    def test_reused_link_does_not_grant_customer_file_access_to_production_only_user(self):
        self.assertEqual(self.post({'reference_action':'link','source_token':self.source_token()}).status_code,200)
        self.client.force_login(self.manager)
        response=self.client.get(reverse('production_detail',args=[self.order.pk]),{'production_panel':'files'})
        self.assertNotContains(response,'Existing technical reference')
        download=self.client.get('/media/'+self.customer_note.attachment.name)
        self.assertEqual(download.status_code,404)

    def test_five_role_permissions_and_restricted_direct_download(self):
        for user,allowed in [(self.ceo,True),(self.manager,True),(self.sales,False),(self.finance,False),(self.restricted,False)]:
            self.client.force_login(user)
            response=self.post(self.setup_payload())
            self.assertEqual(response.status_code,200 if allowed else 403,user.username)
        self.assertEqual(self.library().status_code,403)
        self.assertEqual(self.client.get('/media/'+self.legacy.file.name).status_code,404)
        self.assertEqual(self.client.get(reverse('production_detail',args=[self.order.pk])).status_code,404)
        self.assertEqual(self.client.get(reverse('production_detail',args=[self.restricted_order.pk])).status_code,200)

    def test_removing_link_preserves_source_and_file_bytes(self):
        self.post({'reference_action':'link','source_token':self.source_token()});item=self.order.attachments.exclude(pk=self.legacy.pk).get()
        response=self.client.post(reverse('production_attachment_delete',args=[self.order.pk,item.pk]))
        self.assertEqual(response.status_code,302);self.assertTrue(LeadComment.objects.filter(pk=self.customer_note.pk).exists())
        self.assertTrue((Path(self.temp.name)/self.customer_note.attachment.name).exists())

    def test_bounded_pagination_and_query_growth(self):
        url=reverse('production_detail',args=[self.order.pk]);params={'production_panel':'files'}
        self.client.get(url,params)
        with CaptureQueriesContext(connection) as small:self.client.get(url,params)
        ProductionOrderAttachment.objects.bulk_create([ProductionOrderAttachment(order=self.order,file=f'production_attachments/test-{i}.pdf',name=f'Reference {i}') for i in range(100)])
        with CaptureQueriesContext(connection) as large:response=self.client.get(url,params)
        self.assertEqual(response.status_code,200);self.assertLessEqual(len(large),8);self.assertEqual(len(small),len(large))
        self.assertContains(response,'More Files');self.assertEqual(response.content.count(b'class="p10c2-file-card"'),20)
        response=self.client.get(url,{**params,'reference_page':6});self.assertEqual(response.content.count(b'class="p10c2-file-card"'),1)
        self.assertEqual(self.client.get(url,{**params,'reference_page':'bad'}).status_code,400)

    def test_library_is_paginated_bounded_and_access_rechecked_after_selection(self):
        token=self.source_token()
        LeadComment.objects.filter(pk=self.customer_note.pk).update(customer=self.other_customer)
        self.assertEqual(self.post({'reference_action':'link','source_token':token}).status_code,403)
        LeadComment.objects.bulk_create([LeadComment(customer=self.customer,content=f'Document {i}',attachment=f'chatter_attachments/doc-{i}.pdf',document_category='technical') for i in range(45)])
        with CaptureQueriesContext(connection) as queries:response=self.library()
        self.assertLessEqual(len(queries),8);self.assertEqual(len(response.context['reference_library_rows']),20)
        self.assertIsNotNone(response.context['reference_next_page'])

    def test_long_existing_reference_caption_and_image_are_preserved_without_duplicate_thumbnail(self):
        from crm.models import ProductReferenceImage
        caption = 'Historic reference instruction ' + 'A' * 125
        name = 'product_reference_images/long-caption.png'
        path = Path(self.temp.name) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.image().read())
        reference = ProductReferenceImage.objects.create(production_order=self.order, image=name, caption=caption)
        token = self.source_token('Product reference', reference.pk)
        self.assertEqual(self.post({'reference_action': 'link', 'source_token': token}).status_code, 200)
        reference.refresh_from_db()
        self.assertEqual(reference.caption, caption)
        self.assertEqual(self.order.attachments.get(file=name).name, caption)
        response = self.client.get(reverse('production_detail', args=[self.order.pk]), {'production_panel': 'files'})
        self.assertContains(response, caption)
        self.assertNotContains(response, 'class="product-reference-card')

    def test_missing_original_document_cannot_be_linked(self):
        token = self.source_token()
        (Path(self.temp.name) / self.customer_note.attachment.name).unlink()
        self.assertEqual(self.post({'reference_action': 'link', 'source_token': token}).status_code, 400)
        self.assertEqual(self.order.attachments.count(), 1)

    def test_customer_library_cold_and_warm_query_budget(self):
        from django.core.cache import cache
        from django.contrib.contenttypes.models import ContentType
        cache.clear()
        ContentType.objects.clear_cache()
        for _ in range(2):
            with CaptureQueriesContext(connection) as queries:
                response = self.library()
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(queries), 8)
