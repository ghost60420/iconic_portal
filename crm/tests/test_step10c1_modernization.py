"""Staging modernization: permission boundaries, idempotency and bounded reads."""
import json
import tempfile
import uuid
from pathlib import Path
from decimal import Decimal
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from crm.tests import test_step6_themes_bd as fixture
from crm.tests import test_invoice_payment_live_fix as payments
from crm.models import (Lead,Opportunity,LeadComment,JournalEntry,CRMSetting,AutomationNotification,
    UserDashboardPreference,ProductionOrder,OpportunityFile,OpportunityDocument,LeadTask)
from crm.services import management_workspace as planning
from crm.services.collaboration import validate_file,customer_documents,customer_journey
from crm.services.chatter_permissions import visible_chatter_comments
from crm.services.operations_notifications import visible_notifications

@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True,FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False,FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False,FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False)
class ModernizationTests(TestCase):
    setUpTestData=classmethod(fixture.Step6BangladeshTests.setUpTestData.__func__)
    invoice=payments.InvoicePaymentLiveFixTests.invoice
    def setUp(self):
        fixture.Step6BangladeshTests.setUp(self)
        self.sales=self.roles['sales'];self.finance=self.roles['finance'];self.pm=self.roles['production'];self.restricted=self.roles['restricted']
        self.pm.groups.add(Group.objects.get_or_create(name='Production')[0])
        self.lead=Lead.objects.create(account_brand='Synthetic only',customer=self.customer,assigned_to=self.sales)
        self.opportunity=Opportunity.objects.create(lead=self.lead,customer=self.customer,assigned_to=self.sales)
        self.order.assigned_production_manager=self.pm;self.order.save(update_fields=['assigned_production_manager'])
        self.media=tempfile.TemporaryDirectory();self.addCleanup(self.media.cleanup)
        self.override=override_settings(MEDIA_ROOT=self.media.name);self.override.enable();self.addCleanup(self.override.disable)
    def url(self,kind='lead',pk=None):return reverse('collaboration_panel',args=[kind,pk or self.lead.pk])
    def data(self,**changes):return {'content':'Synthetic note','submission_token':str(uuid.uuid4()),'category':'other',**changes}
    def panel(self,panel,user=None,**params):
        self.client.force_login(user or self.ceo)
        return self.client.get(reverse('main_dashboard'),{'modern_panel':panel,**params})
    def test_five_roles_cannot_obtain_management_or_finance_by_switching(self):
        for role,user in self.roles.items():
            with self.subTest(role=role):
                response=self.panel('health',user)
                if role=='restricted':
                    self.assertEqual(response.status_code,302);self.assertEqual(response.url,reverse('production_list'));continue
                self.assertEqual(response.status_code,200 if role=='ceo' else 403)
                self.assertEqual(self.panel('forecast',user).status_code,200 if role in ('ceo','finance') else 403)
                self.assertEqual(self.panel('work',user).status_code,403 if role=='restricted' else 200)
    def test_note_retries_are_idempotent_and_do_not_change_business_records(self):
        self.client.force_login(self.sales);data=self.data()
        before=list(Lead.objects.values());journals=JournalEntry.objects.count()
        for _ in range(2):self.assertEqual(self.client.post(self.url(),data).status_code,200)
        self.assertEqual(LeadComment.objects.filter(submission_token=data['submission_token']).count(),1)
        self.assertEqual(list(Lead.objects.values()),before);self.assertEqual(JournalEntry.objects.count(),journals)
        self.client.force_login(self.ceo);self.assertEqual(self.client.post(self.url(),data).status_code,403)
    def test_cross_record_reply_is_rejected(self):
        other=Lead.objects.create(account_brand='Other',assigned_to=self.ceo)
        note=LeadComment.objects.create(lead=other,content='private',author_user=self.ceo)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.post(self.url(),self.data(reply_to=note.pk)).status_code,404)
    def test_finance_reply_retains_country_and_confidentiality(self):
        url=self.url('customer',self.customer.pk)
        self.client.force_login(self.ceo)
        self.assertEqual(self.client.post(url,self.data(category='finance',financial_side='CA',content='Confidential Canada')).status_code,200)
        parent=LeadComment.objects.get(content='Confidential Canada')
        self.assertEqual(self.client.post(url,self.data(reply_to=parent.pk,content='Confidential reply')).status_code,200)
        reply=LeadComment.objects.get(content='Confidential reply')
        self.assertEqual((reply.document_category,reply.financial_side),('finance','CA'))
        for user in (self.sales,self.finance):
            self.client.force_login(user);response=self.client.get(url)
            if response.status_code==200:self.assertNotContains(response,'Confidential')
            self.assertFalse(visible_chatter_comments(user).filter(pk__in=(parent.pk,reply.pk)).exists())
    def test_old_mixed_reply_does_not_quote_confidential_parent(self):
        parent=LeadComment.objects.create(lead=self.lead,content='Secret parent',document_category='finance',financial_side='CA',author_user=self.ceo)
        LeadComment.objects.create(lead=self.lead,content='Ordinary response',reply_to=parent,author_user=self.ceo)
        self.client.force_login(self.sales);self.assertNotContains(self.client.get(self.url()),'Secret parent')
    def test_mentions_and_replies_deduplicate_and_follow_current_access(self):
        self.sales.employee_profile.display_name='MentionSales';self.sales.employee_profile.save()
        self.client.force_login(self.ceo);data=self.data(content='@MentionSales please review')
        self.assertEqual(self.client.post(self.url(),data).status_code,200)
        self.assertEqual(self.client.post(self.url(),data).status_code,200)
        note=LeadComment.objects.get(submission_token=data['submission_token'])
        self.assertEqual(AutomationNotification.objects.filter(source_key=f'chatter-mention:{note.pk}:user:{self.sales.pk}').count(),1)
        self.lead.assigned_to=self.ceo;self.lead.owner='';self.lead.save(update_fields=['assigned_to','owner'])
        self.assertFalse(visible_notifications(self.sales).filter(source_key__contains=f'chatter-mention:{note.pk}:').exists())
    def test_production_notifications_follow_assignment(self):
        notification=AutomationNotification.objects.create(source_key='synthetic-production',rule_type='production',title='Private order',assigned_user=self.pm,record_content_type=ContentType.objects.get_for_model(self.order),record_object_id=self.order.pk)
        self.assertTrue(visible_notifications(self.pm).filter(pk=notification.pk).exists())
        self.order.assigned_production_manager=self.ceo;self.order.save(update_fields=['assigned_production_manager'])
        self.assertFalse(visible_notifications(self.pm).filter(pk=notification.pk).exists())
    def test_restricted_user_cannot_open_any_new_collaboration_path(self):
        self.client.force_login(self.restricted)
        for kind,pk in [('lead',self.lead.pk),('opportunity',self.opportunity.pk),('production',self.order.pk),('customer',self.customer.pk)]:
            self.assertIn(self.client.get(self.url(kind,pk)).status_code,(403,404))
    def test_chatter_files_recheck_permissions_including_legacy_path(self):
        path=Path(self.media.name)/'legacy/private.txt';path.parent.mkdir();path.write_text('Private file')
        LeadComment.objects.create(lead=self.lead,author_user=self.ceo,content='file',attachment='legacy/private.txt')
        url=reverse('protected_media',kwargs={'path':'legacy/private.txt'})
        self.client.logout();self.assertEqual(self.client.get(url).status_code,302)
        self.client.force_login(self.sales);response=self.client.get(url);self.assertEqual(response.status_code,200);response.close()
        self.client.force_login(self.restricted);self.assertEqual(self.client.get(url).status_code,404)
    def test_upload_validation_blocks_active_files_and_bad_signatures(self):
        for name,data in [('attack.html',b'<script>'),('fake.pdf',b'not PDF'),('fake.png',b'not PNG'),('fake.docx',b'not zip')]:
            with self.subTest(name=name),self.assertRaises(ValidationError):validate_file(SimpleUploadedFile(name,data))
        validate_file(SimpleUploadedFile('note.txt',b'Authorized text'))
        with self.assertRaises(ValidationError):validate_file(SimpleUploadedFile('huge.txt',b'a'*(15*1024*1024+1)))
    def test_customer_library_and_journey_are_paginated_and_do_not_copy_files(self):
        OpportunityFile.objects.create(opportunity=self.opportunity,file='opportunity_files/a.txt',original_name='Existing design')
        before=OpportunityFile.objects.count()
        for i in range(25):LeadComment.objects.create(lead=self.lead,content=f'Existing note {i}',author_user=self.ceo)
        rows,more=customer_journey(self.ceo,self.customer);self.assertEqual(len(rows),20);self.assertTrue(more)
        docs,_=customer_documents(self.ceo,self.customer);self.assertIn('opportunity_files/a.txt',[r['doc_path'] for r in docs]);self.assertEqual(OpportunityFile.objects.count(),before)
    def test_library_includes_scoped_lead_and_financial_evidence(self):
        from crm.models import FinancialDocument
        self.lead.attachment.save('synthetic-note.txt',SimpleUploadedFile('synthetic-note.txt',b'Synthetic only'))
        invoice=self.invoice('LIBRARY-EVIDENCE','100',status='sent')
        document=FinancialDocument.objects.create(content_type=ContentType.objects.get_for_model(invoice),object_id=invoice.pk,file='financial_core/synthetic.txt',description='Invoice evidence',created_by=self.ceo)
        rows,_=customer_documents(self.ceo,self.customer)
        self.assertIn(self.lead.attachment.name,[r['doc_path'] for r in rows])
        self.assertIn(reverse('financial_document_download',args=[document.pk]),[r['doc_url'] for r in rows])
        rows,_=customer_documents(self.finance,self.customer)
        self.assertNotIn(document.file.name,[r['doc_path'] for r in rows])
        url=self.lead.attachment.url
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code,302)
        self.client.force_login(self.sales);self.assertEqual(self.client.get(url).status_code,200)
        self.client.force_login(self.restricted);self.assertEqual(self.client.get(url).status_code,404)

    def test_query_growth_is_bounded_with_distinct_actors_and_missing_profiles(self):
        self.client.force_login(self.ceo)
        for size in (1,35):
            for i in range(size):
                actor=get_user_model()(username=f'actor-{size}-{i}')
                if i%2:get_user_model().objects.bulk_create([actor]) # synthetic legacy user without a profile
                else:actor.save()
                LeadComment.objects.create(lead=self.lead,author_user=actor,content='Synthetic actor')
            cache.clear();ContentType.objects.clear_cache()
            for mode in ('cold','warm'):
                with CaptureQueriesContext(connection) as queries:response=self.client.get(self.url())
                self.assertEqual(response.status_code,200);self.assertLessEqual(len(queries),8,(size,mode,len(queries)))
    def test_optional_panels_bounded_cold_and_warm(self):
        self.client.force_login(self.ceo)
        for panel in ('health','forecast','analysis','trends','alerts','transactions','customer_contribution','briefing','work','my_customers','checklist'):
            cache.clear();ContentType.objects.clear_cache()
            for mode in ('cold','warm'):
                with CaptureQueriesContext(connection) as queries:response=self.client.get(reverse('main_dashboard'),{'modern_panel':panel})
                self.assertEqual(response.status_code,200,(panel,response.content[:200]));self.assertLessEqual(len(queries),10,(panel,mode,len(queries)))
    def test_health_missing_data_never_publishes_an_overall_score(self):
        data=planning.health_context(self.ceo);self.assertIsNone(data['health_score']);self.assertEqual(sum(data['weights'].values()),100)
        before=JournalEntry.objects.count()
        bad={f'weight_{i}':100 for i in range(6)}
        self.assertEqual(self.client.post(reverse('main_dashboard')+'?modern_panel=health',bad).status_code,400)
        good={f'weight_{i}':v for i,v in enumerate(planning.HEALTH_WEIGHTS.values())};good['health_threshold']=70
        self.assertEqual(self.client.post(reverse('main_dashboard')+'?modern_panel=health',good).status_code,200)
        self.assertEqual(JournalEntry.objects.count(),before)
    def test_forecast_missing_cash_stays_missing_and_native_currency_stays_separate(self):
        ca=self.invoice('FORECAST-CAD','100',status='sent');us=self.invoice('FORECAST-USD','200',currency='USD',status='sent')
        for invoice in (ca,us):invoice.due_date=timezone.localdate();invoice.save(update_fields=['due_date'])
        rows=planning.forecast_context(self.ceo,{})['forecast_rows']
        cad=next(r for r in rows if r['side']=='CA' and r['currency']=='CAD' and r['days']==30)
        usd=next(r for r in rows if r['side']=='CA' and r['currency']=='USD' and r['days']==30)
        self.assertEqual((cad['receipts'],usd['receipts']),(Decimal('100'),Decimal('200')));self.assertIsNone(cad['closing'])
        self.assertTrue(all(r['side']=='BD' for r in planning.forecast_context(self.finance,{})['forecast_rows']))
    def test_forecast_requires_overlap_review_and_zero_is_a_real_assumption(self):
        CRMSetting.objects.create(category='management_planning',key='modernization',label='Planning',value={'forecast':{'CA_CAD':{'cash':'0','additional_payroll':'0','fixed_cost':'100','contribution_margin':'25'}}})
        rows=planning.forecast_context(self.ceo,{})['forecast_rows'];self.assertIsNone(rows[0]['closing'])
        row=CRMSetting.objects.get(category='management_planning');row.value['forecast_nonoverlap']=True;row.save()
        row=planning.forecast_context(self.ceo,{})['forecast_rows'][0];self.assertEqual(row['closing'],0);self.assertEqual(row['breakeven'],400)
    def test_zero_planning_assumptions_and_selected_period_render_correctly(self):
        CRMSetting.objects.create(category='management_planning',key='modernization',label='Planning',value={'collection_percent':0,'factory_daily':0})
        response=self.panel('forecast')
        self.assertContains(response,'name="collection_percent" value="0"')
        self.assertContains(response,'name="factory_daily" value="0"')
        self.assertContains(self.panel('analysis',period='weekly'),'<option value="weekly" selected>Weekly</option>',html=True)

    def test_checklist_is_personal_audited_and_never_approval(self):
        self.client.force_login(self.finance);url=reverse('main_dashboard')+'?modern_panel=checklist'
        self.assertEqual(self.client.post(url,{'completed':['0','2']}).status_code,200)
        row=UserDashboardPreference.objects.get(user=self.finance)
        self.assertEqual(row.workspace_state['finance_checklist'][timezone.localdate().isoformat()],['0','2'])
        self.assertEqual(JournalEntry.objects.count(),0)
        self.client.force_login(self.sales);self.assertEqual(self.client.post(url,{'completed':['0']}).status_code,403)
    def test_bad_periods_and_unknown_sections_are_rejected(self):
        self.assertEqual(self.panel('analysis',period='custom',start='2027-01-01',end='2026-01-01').status_code,400)
        self.assertEqual(self.panel('unknown').status_code,400)
    def test_transaction_register_search_and_country_scope(self):
        operation=fixture.Step6BangladeshTests.operation(self,'SYNTHETIC-CA-TRANSFER',state='DRAFT')
        operation.operation_type='COMPANY_EXPENSE';operation.to_account=None;operation.save(update_fields=['operation_type','to_account'])
        self.client.force_login(self.ceo)
        url=reverse('main_dashboard')+'?modern_panel=transactions'
        self.assertContains(self.client.get(url,{'modern_panel':'transactions','period':'custom','start':'2026-12-01','end':'2026-12-31','q':'SYNTHETIC-CA'}),'SYNTHETIC-CA-TRANSFER')
        self.client.force_login(self.finance)
        self.assertNotContains(self.client.get(url,{'modern_panel':'transactions','period':'custom','start':'2026-12-01','end':'2026-12-31','side':'CA'}),'SYNTHETIC-CA-TRANSFER')
        self.assertEqual(JournalEntry.objects.count(),0)
    def test_forecast_query_count_does_not_grow_with_invoice_volume(self):
        from crm.models import Invoice
        self.client.force_login(self.ceo);counts=[]
        for count in (1,100):
            Invoice.objects.bulk_create([Invoice(customer=self.customer,invoice_number=f'SYNTHETIC-GROW-{count}-{i}',invoice_region='CA',currency='CAD',total_amount=100,paid_amount=0,status='sent',due_date=timezone.localdate(),issue_date=timezone.localdate()) for i in range(count)])
            cache.clear();ContentType.objects.clear_cache()
            with CaptureQueriesContext(connection) as q:response=self.client.get(reverse('main_dashboard'),{'modern_panel':'forecast'})
            self.assertEqual(response.status_code,200);self.assertLessEqual(len(q),10);counts.append(len(q))
        self.assertEqual(counts[0],counts[1])
    def test_bad_note_identifiers_fail_validation_without_writing(self):
        self.client.force_login(self.ceo)
        for data in ({'action':'pin','note_id':'invalid'},self.data(reply_to='invalid')):
            self.assertEqual(self.client.post(self.url(),data).status_code,400)
        self.assertEqual(LeadComment.objects.count(),0)

    def test_legacy_panels_also_enforce_finance_note_scope(self):
        from crm.views import _chatter_for_lead,_chatter_for_opportunity,_chatter_for_production
        private=LeadComment.objects.create(lead=self.lead,opportunity=self.opportunity,production=self.order,content='Financial secret',document_category='finance',financial_side='CA')
        self.assertFalse(_chatter_for_lead(self.lead,self.sales).filter(pk=private.pk).exists())
        self.assertFalse(_chatter_for_opportunity(self.opportunity,self.sales).filter(pk=private.pk).exists())
        self.assertFalse(_chatter_for_production(self.order,self.pm).filter(pk=private.pk).exists())
        self.assertTrue(_chatter_for_production(self.order,self.ceo).filter(pk=private.pk).exists())

    def test_previous_release_inserts_omit_new_columns_safely(self):
        # Reproduce the SQL shape of the previous model, including its omission
        # of every new field. Database defaults are required for code rollback.
        note=LeadComment.objects.create(lead=self.lead,content='Rollback compatibility',author_user=self.ceo)
        additions={'customer','quotation','quick_quotation','reply_to','document_category','financial_side','submission_token'}
        old_columns=[f.column for f in LeadComment._meta.concrete_fields if not f.primary_key and f.name not in additions]
        quote=connection.ops.quote_name
        columns=','.join(map(quote,old_columns))
        with connection.cursor() as cursor:
            cursor.execute(f'INSERT INTO crm_leadcomment ({columns}) SELECT {columns} FROM crm_leadcomment WHERE id=%s',[note.pk])
            new_id=cursor.lastrowid
        restored=LeadComment.objects.get(pk=new_id)
        self.assertEqual((restored.document_category,restored.financial_side),('other',''))
        from django.contrib.auth import get_user_model
        old_user=get_user_model().objects.create_user(username='rollback-old-preference')
        preference,_=UserDashboardPreference.objects.get_or_create(user=self.ceo)
        fields=[f for f in UserDashboardPreference._meta.concrete_fields if not f.primary_key and f.name!='workspace_state']
        columns=','.join(quote(f.column) for f in fields)
        values=[f.get_db_prep_save(old_user.pk if f.name=='user' else getattr(preference,f.attname),connection) for f in fields]
        with connection.cursor() as cursor:
            cursor.execute(f'INSERT INTO crm_userdashboardpreference ({columns}) VALUES ({",".join(["%s"]*len(fields))})',values)
        self.assertEqual(UserDashboardPreference.objects.get(user=old_user).workspace_state,{})

    def test_manager_department_customer_journey_cold_and_warm_budget(self):
        from crm.models import Department
        department,_=Department.objects.get_or_create(code='accounts',defaults={'name':'Accounts'})
        for user in (self.finance,self.pm):
            user.groups.add(Group.objects.get_or_create(name='Manager')[0])
            profile=user.employee_profile;profile.department_ref=department;profile.save(update_fields=['department_ref'])
            self.client.force_login(user);cache.clear();ContentType.objects.clear_cache()
            for temperature in ('cold','warm'):
                with CaptureQueriesContext(connection) as queries:
                    response=self.client.get(self.url('customer',self.customer.pk),{'filter':'journey'})
                self.assertEqual(response.status_code,200)
                self.assertLessEqual(len(queries),8,(user.pk,temperature,len(queries)))

    def test_release_hold_preserves_draft_and_blocks_new_collaboration_writes(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory,override_settings(BASE_DIR=Path(directory)):
            flag=Path(directory)/'.modernization-release-hold';flag.write_text('isolated rollout')
            self.client.force_login(self.ceo);before=LeadComment.objects.count();data=self.data()
            self.assertEqual(self.client.get(self.url()).status_code,200)
            self.assertEqual(self.client.post(self.url(),data).status_code,503)
            self.assertEqual(LeadComment.objects.count(),before)
            flag.unlink()
            self.assertEqual(self.client.post(self.url(),data).status_code,200)
            self.assertEqual(LeadComment.objects.count(),before+1)
