"""Initial shared history stays in the parent request and retains current scope."""
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import Lead, LeadComment, Opportunity, QuickCosting, OrderLifecycle, JournalEntry
from crm.services.collaboration import initial_chatter_annotations, attach_initial_chatter
from crm.tests import test_step10c1_modernization as fixture


@override_settings(OPENAI_API_KEY='', FINANCIAL_BANK_TRACKING_ENABLED=False,
    FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False, FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False,
    FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class InitialChatterPerformanceTests(TestCase):
    setUpTestData = classmethod(fixture.ModernizationTests.setUpTestData.__func__)

    def setUp(self):
        fixture.ModernizationTests.setUp(self)
        self.order.lead = self.lead
        self.order.opportunity = self.opportunity
        self.order.save(update_fields=['lead', 'opportunity'])
        self.quick = QuickCosting.objects.create(opportunity=self.opportunity, project_name='Inline fixture', created_by=self.ceo)
        OrderLifecycle.objects.create(customer=self.customer, lead=self.lead, opportunity=self.opportunity, production_order=self.order)
        self.routes = [('lead', self.lead, 'lead_detail'), ('opportunity', self.opportunity, 'opportunity_detail'),
                       ('production', self.order, 'production_detail'), ('customer', self.customer, 'customer_detail'),
                       ('quick_quotation', self.quick, 'quick_costing_detail')]
        self.client.force_login(self.ceo)

    def test_initial_markup_contains_one_ready_feed_and_same_authorized_rows_as_fragment(self):
        for kind, record, route in self.routes:
            LeadComment.objects.create(content='Inline ' + kind, author_user=self.ceo, **{kind: record})
        for kind, record, route in self.routes:
            with self.subTest(kind=kind):
                response = self.client.get(reverse(route, args=[record.pk]))
                self.assertEqual(response.status_code, 200)
                inline = response.context['initial_collaboration_context']
                fragment = self.client.get(reverse('collaboration_panel', args=[kind, record.pk]))
                self.assertEqual([x.pk for x in inline['notes']], [x.pk for x in fragment.context['notes']])
                self.assertContains(response, 'data-m10-inline="true"', count=1)
                self.assertContains(response, 'data-loaded="true"')
                self.assertContains(response, 'data-m10-note ', count=1)
                self.assertContains(response, 'Inline ' + kind)
                self.assertNotContains(response, 'Loading permitted notes and files')

    def test_author_and_parent_growth_keeps_all_initial_detail_requests_at_eight(self):
        counts = {}
        for size in (1, 61):
            for index in range(1 if size == 1 else 60):
                actor = get_user_model()(username=f'inline-author-{size}-{index}', first_name=f'Actor {index}')
                # Half deliberately have no EmployeeProfile row.
                if index % 2:
                    get_user_model().objects.bulk_create([actor])
                else:
                    actor.save()
                for kind, record, _ in self.routes:
                    parent = LeadComment.objects.filter(**{kind: record}).first()
                    LeadComment.objects.create(content=f'Inline growth {size} {index}', author_user=actor,
                                               reply_to=parent, **{kind: record})
            for kind, record, route in self.routes:
                cache.clear(); ContentType.objects.clear_cache()
                for temperature in ('cold', 'warm'):
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get(reverse(route, args=[record.pk]))
                    self.assertEqual(response.status_code, 200)
                    self.assertLessEqual(len(queries), 8, (kind, size, temperature, len(queries), [q['sql'][:500] for q in queries]))
                    notes = response.context['initial_collaboration_context']['notes']
                    self.assertLessEqual(len(notes), 20)
                    if size == 1: counts[kind, temperature] = len(queries)
                    else: self.assertEqual(len(queries), counts[kind, temperature], (kind, temperature))

    def test_inline_finance_and_assignment_checks_are_current_not_cached(self):
        public = LeadComment.objects.create(lead=self.lead, content='Public authorized', author_user=self.ceo)
        confidential = LeadComment.objects.create(lead=self.lead, content='CA confidential', document_category='finance', financial_side='CA', author_user=self.ceo)
        # Parent reply text cannot reveal an older confidential thread.
        LeadComment.objects.create(lead=self.lead, content='Ordinary reply', reply_to=confidential, author_user=self.ceo)
        self.client.force_login(self.sales)
        url = reverse('lead_detail', args=[self.lead.pk])
        response = self.client.get(url)
        self.assertContains(response, public.content)
        self.assertNotContains(response, confidential.content)
        self.lead.assigned_to = self.ceo
        self.lead.owner = ''
        self.lead.save(update_fields=['assigned_to', 'owner'])
        response = self.client.get(url)
        self.assertIn(response.status_code, (403, 404))
        self.assertNotIn(public.content.encode(), response.content)

    def test_restricted_role_never_gets_hydrated_chatter_or_unassigned_sources(self):
        LeadComment.objects.create(production=self.order, content='Restricted private note', author_user=self.ceo)
        self.order.assigned_production_manager = self.restricted
        self.order.save(update_fields=['assigned_production_manager'])
        self.client.force_login(self.restricted)
        response = self.client.get(reverse('production_detail', args=[self.order.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'data-m10-inline')
        self.assertNotContains(response, 'Restricted private note')
        for kind, record, route in self.routes:
            if kind == 'production': continue
            response = self.client.get(reverse(route, args=[record.pk]))
            self.assertIn(response.status_code, (302, 403, 404))

    def test_pagination_and_counts_stay_scoped_without_any_write_on_get(self):
        for index in range(26):
            LeadComment.objects.create(lead=self.lead, author_user=self.ceo, content=f'Inline paged {index}')
        before = (list(Lead.objects.values()), list(LeadComment.objects.values()), list(JournalEntry.objects.values()))
        response = self.client.get(reverse('lead_detail', args=[self.lead.pk]))
        first = response.context['initial_collaboration_context']
        self.assertEqual(len(first['notes']), 20)
        self.assertEqual(first['next_page'], 2)
        second = self.client.get(reverse('collaboration_panel', args=['lead', self.lead.pk]), {'page': 2})
        first_ids = {n.pk for n in first['notes']}; second_ids = {n.pk for n in second.context['notes']}
        self.assertEqual(len(second_ids), 6); self.assertFalse(first_ids & second_ids)
        self.assertEqual(before, (list(Lead.objects.values()), list(LeadComment.objects.values()), list(JournalEntry.objects.values())))
