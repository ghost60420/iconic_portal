"""Lead GET batching retains the legacy presentation and write boundaries."""
import json
from pathlib import Path
import base64
from datetime import timedelta
from decimal import Decimal
from time import perf_counter
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from aihub.models import AIAgent, AIConversation, AIMessage
from crm.models import (
    CRMAuditLog, Event, ExchangeRate, Invoice, JournalEntry, Lead, LeadActivity,
    LeadAIInsight, LeadComment, LeadContactPoint, LeadTask, Opportunity, OrderLifecycle,
    ProductReferenceImage, QuickCosting,
)
from crm.tests import test_step10c1_modernization as fixture


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
                   FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
                   FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False, FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False)
class CompactLeadDetailTests(TestCase):
    setUpTestData = classmethod(fixture.ModernizationTests.setUpTestData.__func__)

    def setUp(self):
        fixture.ModernizationTests.setUp(self)
        self.order.lead = self.lead
        self.order.opportunity = self.opportunity
        self.order.save(update_fields=['lead', 'opportunity'])
        self.url = reverse('lead_detail', args=[self.lead.pk])

    def populate(self):
        self.lead.budget = '125.00'
        self.lead.lead_status = 'Converted'
        self.lead.save(update_fields=['budget', 'lead_status'])
        ExchangeRate.objects.create(cad_to_bdt=Decimal('85.5'))
        LeadTask.objects.create(lead=self.lead, title='Existing task', due_date=timezone.localdate())
        LeadContactPoint.objects.create(lead=self.lead, contact_type='email', value='isolated@example.test', label='Existing contact')
        LeadActivity.objects.create(lead=self.lead, activity_type='call_made', note='Recorded call', user=self.sales)
        LeadComment.objects.create(lead=self.lead, content='Existing shared note', author_user=self.sales)
        LeadAIInsight.objects.create(lead=self.lead, summary_text='Existing read-only insight')
        Event.objects.create(lead=self.lead, title='Upcoming follow up', start_datetime=timezone.now() + timedelta(days=1))
        image_path = Path(self.media.name) / 'references/existing.png'
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j5V0AAAAASUVORK5CYII='))
        ProductReferenceImage.objects.create(lead=self.lead, image='references/existing.png', caption='Existing reference', slot=1, uploaded_by=self.sales)
        CRMAuditLog.objects.create(module='leads', record_id=str(self.lead.pk), action_type='updated', actor=self.sales, new_value='Existing audit')
        first = AIAgent.objects.create(name='Existing first agent', code='compact-first')
        second = AIAgent.objects.create(name='Existing second agent', code='compact-second')
        for agent, text in [(first, 'Old first history'), (second, 'Other agent history'), (first, 'Latest first history')]:
            conversation = AIConversation.objects.create(agent=agent, lead=self.lead, user=self.ceo)
            AIMessage.objects.create(conversation=conversation, sender='user', content=text)
        return first

    def test_get_matches_legacy_read_context_and_never_calls_external_ai(self):
        self.populate()
        self.client.force_login(self.ceo)
        with patch('crm.views.client') as external_ai:
            original = self.client.head(self.url)
            optimized = self.client.get(self.url)
            external_ai.chat.completions.create.assert_not_called()
        self.assertEqual(optimized.status_code, 200)
        self.assertTemplateUsed(optimized, 'crm/lead_detail.html')
        self.assertTemplateNotUsed(optimized, 'crm/lead_detail_safe.html')
        for key in ['opportunities', 'tasks', 'activities', 'upcoming_events', 'reference_images', 'agents', 'messages']:
            self.assertEqual([row.pk for row in optimized.context[key]], [row.pk for row in original.context[key]], key)
        for key in ['budget_cad', 'budget_bdt', 'cad_to_bdt', 'iconic_ai_brain',
                    'workflow_order_summary', 'workflow_nav_items', 'workflow_timeline_steps',
                    'can_archive_records', 'can_claim_lead', 'can_release_lead', 'can_edit_lead', 'lead_can_hard_delete']:
            self.assertEqual(optimized.context[key], original.context[key], key)
        self.assertEqual(len(optimized.context['comments']), len(original.context['comments']))
        self.assertIsNone(optimized.context['selected_agent'])
        self.assertEqual(optimized.context['messages'], [])
        self.assertEqual(list(optimized.context['lead'].contact_points.all().values_list('value', flat=True)), ['isolated@example.test'])

    def test_existing_lifecycle_invoice_and_production_navigation_match(self):
        quick = QuickCosting.objects.create(opportunity=self.opportunity, project_name='Existing approved costing',
            quantity=10, currency='CAD', selling_price_per_piece=10, status=QuickCosting.STATUS_INVOICED,
            quotation_number='COMPACT-QUOTE', quoted_at=timezone.now())
        invoice = Invoice.objects.create(opportunity=self.opportunity, order=self.order, customer=self.customer,
            quick_costing=quick, invoice_number='COMPACT-INVOICE', currency='CAD', subtotal=100, total_amount=100, paid_amount=0)
        OrderLifecycle.objects.create(lead=self.lead, opportunity=self.opportunity, customer=self.customer,
            invoice=invoice, production_order=self.order)
        self.client.force_login(self.ceo)
        original = self.client.head(self.url)
        optimized = self.client.get(self.url)
        self.assertTemplateUsed(optimized, 'crm/lead_detail.html')
        for key in ['workflow_order_summary', 'workflow_nav_items', 'workflow_timeline_steps']:
            self.assertEqual(optimized.context[key], original.context[key], key)
        self.assertContains(optimized, reverse('invoice_view', args=[invoice.pk]))
        self.assertContains(optimized, reverse('production_detail', args=[self.order.pk]))
        invoice.refresh_from_db()
        self.assertEqual(invoice.paid_amount, 0)
        self.assertEqual(JournalEntry.objects.count(), 0)

    def test_lead_get_preserves_business_records_and_exact_linked_delete_flags(self):
        self.populate()
        from crm.views import _lead_linked_record_labels
        expected = _lead_linked_record_labels(Lead.objects.get(pk=self.lead.pk))
        models = [Lead, Opportunity, LeadActivity, LeadTask, LeadComment, AIMessage, JournalEntry]
        before = {model: list(model.objects.order_by('pk').values()) for model in models}
        self.client.force_login(self.ceo)
        response = self.client.get(self.url)
        self.assertEqual(_lead_linked_record_labels(response.context['lead']), expected)
        self.assertEqual({model: list(model.objects.order_by('pk').values()) for model in models}, before)

    def test_sales_and_restricted_permissions_are_not_expanded(self):
        hidden = Lead.objects.create(account_brand='Other employee record', assigned_to=self.ceo)
        self.client.force_login(self.sales)
        self.assertEqual(self.client.get(reverse('lead_detail', args=[hidden.pk])).status_code, 404)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['can_edit_lead'])
        self.client.force_login(self.restricted)
        response = self.client.get(self.url)
        self.assertIn(response.status_code, (302, 403, 404))
        if response.status_code == 302:
            self.assertEqual(response.url, reverse('production_list'))

    def measure(self, user, label):
        self.client.force_login(user)
        cache.clear()
        ContentType.objects.clear_cache()
        counts = []
        for mode in ('cold', 'warm'):
            started = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url)
            elapsed = round((perf_counter() - started) * 1000, 2)
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, 'crm/lead_detail.html')
            self.assertTemplateNotUsed(response, 'crm/lead_detail_safe.html')
            self.assertLessEqual(len(queries), 8, (label, mode, [q['sql'][:180] for q in queries]))
            self.assertIn('initial_collaboration_context', response.context)
            counts.append(len(queries))
            print('COMPACT_LEAD_METRIC', json.dumps({'case': label, 'mode': mode, 'queries': len(queries), 'ms': elapsed}), flush=True)
        return counts

    def test_cold_warm_and_growth_budget_includes_initial_chatter(self):
        self.populate()
        baseline = {name: self.measure(user, name + '-small') for name, user in [('ceo', self.ceo), ('sales', self.sales)]}
        for index in range(40):
            actor = get_user_model()(username=f'lead-growth-{index}')
            if index % 2:
                get_user_model().objects.bulk_create([actor])
            else:
                actor.save()
            LeadComment.objects.create(lead=self.lead, content=f'Growth note {index}', author_user=actor)
            LeadActivity.objects.create(lead=self.lead, activity_type='call_made', note=f'Growth activity {index}', user=actor)
            LeadTask.objects.create(lead=self.lead, title=f'Growth task {index}')
            CRMAuditLog.objects.create(module='leads', record_id=str(self.lead.pk), action_type='updated', actor=actor, new_value=f'Growth audit {index}')
            Opportunity.objects.create(lead=self.lead, customer=self.customer, assigned_to=self.sales)
        for name, user in [('ceo', self.ceo), ('sales', self.sales)]:
            self.assertEqual(self.measure(user, name + '-growth'), baseline[name])
        response = self.client.get(self.url)
        self.assertEqual(len(response.context['comments']), 41)
        for name in ('opportunities', 'tasks', 'activities'):
            self.assertEqual(len(response.context[name]), 25)
            self.assertEqual(response.context['lead_history_pages'][name]['total'], 41)
        second = self.client.get(self.url, {'opportunities_page': '2', 'tasks_page': '2', 'activities_page': '2'})
        self.assertEqual(second.context['iconic_ai_brain'], response.context['iconic_ai_brain'])
        self.assertEqual(second.context['workflow_order_summary'], response.context['workflow_order_summary'])
        for name in ('opportunities', 'tasks', 'activities'):
            self.assertEqual(len(second.context[name]), 16)
            self.assertFalse({r.pk for r in response.context[name]} & {r.pk for r in second.context[name]})
            self.assertFalse(second.context['lead_history_pages'][name]['next_url'])
        self.assertEqual(self.client.get(self.url, {'tasks_page': 'invalid'}).status_code, 400)
        self.assertEqual(len(response.context['initial_collaboration_context']['notes']), 20)

    def test_empty_lead_budget(self):
        empty = Lead.objects.create(account_brand='Empty isolated lead', assigned_to=self.sales)
        self.url = reverse('lead_detail', args=[empty.pk])
        self.measure(self.ceo, 'empty-ceo')
        self.measure(self.sales, 'empty-sales')
