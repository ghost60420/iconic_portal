"""Compact shared Chatter: legacy side effects, scoped reads and bounded pages."""
import json
from time import perf_counter

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import Lead, LeadActivity, LeadComment, Opportunity, ProductionOrder
from crm.tests import test_step10c1_modernization as fixture


@override_settings(
    FINANCIAL_CORE_WRITES_ENABLED=True,
    FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False,
    FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False,
)
class CompactChatterTests(TestCase):
    # Reuse only fixture helpers, without rerunning every modernization test.
    setUpTestData = classmethod(fixture.ModernizationTests.setUpTestData.__func__)
    data = fixture.ModernizationTests.data
    url = fixture.ModernizationTests.url

    def setUp(self):
        fixture.ModernizationTests.setUp(self)
        self.order.lead = self.lead
        self.order.opportunity = self.opportunity
        self.order.save(update_fields=['lead', 'opportunity'])
        self.client.force_login(self.ceo)

    def note(self, text, **links):
        return LeadComment.objects.create(content=text, author_user=self.ceo, **links)

    def test_shared_get_preserves_linked_legacy_history_and_source_targets(self):
        lead = self.note('Lead history', lead=self.lead)
        opportunity = self.note('Opportunity history', lead=self.lead, opportunity=self.opportunity)
        production = self.note('Production history', lead=self.lead, opportunity=self.opportunity, production=self.order)
        other_lead = Lead.objects.create(account_brand='Unrelated lead', assigned_to=self.ceo)
        self.note('Unrelated secret history', lead=other_lead)
        self.note('Unlinked general history')
        expected = {lead.pk, opportunity.pk, production.pk}
        for kind, record in [('lead', self.lead), ('opportunity', self.opportunity), ('production', self.order)]:
            with self.subTest(kind=kind):
                response = self.client.get(self.url(kind, record.pk))
                self.assertEqual(response.status_code, 200)
                self.assertEqual({n.pk for n in response.context['notes']}, expected)
                self.assertNotContains(response, 'Unrelated secret history')
                self.assertNotContains(response, 'Unlinked general history')
                for note, source, route, pk in [
                    (lead, 'lead', 'lead_detail', self.lead.pk),
                    (opportunity, 'opportunity', 'opportunity_detail', self.opportunity.pk),
                    (production, 'production', 'production_detail', self.order.pk),
                ]:
                    shown = next(n for n in response.context['notes'] if n.pk == note.pk)
                    self.assertEqual(shown.source_url, reverse(route, args=[pk]))
                    self.assertEqual(shown.reply_url, self.url(source, pk))

    def test_sibling_history_does_not_leak_into_opportunity_or_production(self):
        sibling = Opportunity.objects.create(lead=self.lead, customer=self.customer, assigned_to=self.sales)
        sibling_order = ProductionOrder.objects.create(lead=self.lead, opportunity=sibling, customer=self.customer)
        self.note('Sibling opportunity history', lead=self.lead, opportunity=sibling)
        self.note('Sibling production history', lead=self.lead, opportunity=sibling, production=sibling_order)
        for kind, record in [('opportunity', self.opportunity), ('production', self.order)]:
            response = self.client.get(self.url(kind, record.pk))
            self.assertNotContains(response, 'Sibling opportunity history')
            self.assertNotContains(response, 'Sibling production history')
        # The lead remains the intentionally shared parent of both journeys.
        self.assertContains(self.client.get(self.url()), 'Sibling opportunity history')

    def test_shared_get_does_not_broaden_existing_post_reply_or_pin_scope(self):
        ancestor = self.note('Shared ancestor', lead=self.lead)
        url = self.url('opportunity', self.opportunity.pk)
        self.assertContains(self.client.get(url), 'Shared ancestor')
        before = LeadComment.objects.count()
        self.assertEqual(self.client.post(url, self.data(reply_to=ancestor.pk)).status_code, 404)
        self.assertEqual(self.client.post(url, {'action': 'pin', 'note_id': ancestor.pk}).status_code, 404)
        ancestor.refresh_from_db()
        self.assertFalse(ancestor.pinned)
        self.assertEqual(LeadComment.objects.count(), before)
        # The existing source endpoint is the authorized reply destination.
        response = self.client.post(self.url(), self.data(reply_to=ancestor.pk, content='Permitted ancestor reply'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(LeadComment.objects.get(content='Permitted ancestor reply').reply_to_id, ancestor.pk)

    def test_leadless_opportunity_uses_working_existing_collaboration_form(self):
        leadless = Opportunity.objects.create(customer=self.customer, assigned_to=self.sales)
        note = self.note('Leadless history', opportunity=leadless)
        self.note('Unlinked must remain private')
        url = self.url('opportunity', leadless.pk)
        response = self.client.get(url)
        self.assertEqual({n.pk for n in response.context['notes']}, {note.pk})
        self.assertNotContains(response, 'Unlinked must remain private')
        self.assertEqual(response.context['legacy_note_url'], '')
        self.assertContains(response, f'action="{url}"')
        self.assertContains(response, 'name="content"')
        self.assertNotContains(response, 'data-m10-legacy-note')
        self.assertNotContains(response, 'data-m10-legacy-form')
        self.assertEqual(self.client.post(url, self.data(content='Leadless saved')).status_code, 200)
        self.assertEqual(LeadComment.objects.get(content='Leadless saved').opportunity_id, leadless.pk)
        self.assertEqual(self.client.post(url, {'action': 'pin', 'note_id': note.pk}).status_code, 200)
        note.refresh_from_db()
        self.assertTrue(note.pinned)

    def test_legacy_form_targets_preserve_original_activity_side_effects(self):
        for kind, record, route in [
            ('lead', self.lead, 'lead_detail'),
            ('opportunity', self.opportunity, 'opportunity_detail'),
            ('production', self.order, 'production_detail'),
        ]:
            with self.subTest(kind=kind):
                target = reverse(route, args=[record.pk])
                response = self.client.get(self.url(kind, record.pk))
                self.assertEqual(response.context['legacy_note_url'], target)
                self.assertContains(response, f'action="{target}"')
                self.assertContains(response, 'data-m10-legacy-note')
                self.assertContains(response, 'name="comment_text"')
                self.assertContains(response, 'name="action" value="add_comment"')
                count = LeadActivity.objects.filter(lead=self.lead, activity_type='note_added').count()
                content = f'Isolated legacy {kind} activity'
                posted = self.client.post(target, {'action': 'add_comment', 'comment_text': content})
                self.assertIn(posted.status_code, (200, 302))
                self.assertEqual(LeadComment.objects.filter(content=content).count(), 1)
                expected = count + (kind in ('lead', 'opportunity'))
                self.assertEqual(LeadActivity.objects.filter(lead=self.lead, activity_type='note_added').count(), expected)

    def test_one_composer_precedes_history_and_preserves_options(self):
        self.note('Existing history below composer', lead=self.lead)
        response = self.client.get(self.url())
        html = response.content.decode()
        self.assertEqual(html.count('data-m10-note '), 1)
        self.assertLess(html.index('Add internal note'), html.index('Conversation history'))
        self.assertLess(html.index('Conversation history'), html.index('Existing history below composer'))
        for control in ['name="attachment"', 'name="category"', 'name="financial_side"',
                        'name="submission_token"', 'data-mention-input', 'Unread mentions',
                        'data-m10-cancel-reply', 'data-m10-legacy-form']:
            self.assertIn(control, html)
        self.assertContains(response, 'name="action" value="toggle_pin_comment"')

    def test_pagination_keeps_filter_and_category_without_duplicate_rows(self):
        notes = [self.note(f'Paged note {index}', lead=self.lead, pinned=True, document_category='design') for index in range(25)]
        first = self.client.get(self.url(), {'filter': 'pinned', 'category': 'design'})
        second = self.client.get(self.url(), {'filter': 'pinned', 'category': 'design', 'page': 2})
        first_ids = {n.pk for n in first.context['notes']}
        second_ids = {n.pk for n in second.context['notes']}
        self.assertEqual((len(first_ids), len(second_ids)), (20, 5))
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(first_ids | second_ids, {n.pk for n in notes})
        self.assertIsNone(first.context['previous_page'])
        self.assertEqual(first.context['next_page'], 2)
        self.assertEqual(second.context['previous_page'], 1)
        self.assertIsNone(second.context['next_page'])
        self.assertContains(first, '?filter=pinned&amp;category=design&amp;page=2')
        self.assertContains(second, '?filter=pinned&amp;category=design&amp;page=1')

    def test_shared_source_visibility_and_finance_country_remain_restricted(self):
        allowed = self.note('Authorized lead note', lead=self.lead)
        self.note('Confidential CA evidence', lead=self.lead, document_category='finance', financial_side='CA')
        hidden_lead = Lead.objects.create(account_brand='Hidden lead', assigned_to=self.ceo)
        hidden = Opportunity.objects.create(lead=hidden_lead, customer=self.customer, assigned_to=self.ceo)
        self.note('Unauthorized linked opportunity', lead=self.lead, opportunity=hidden)
        self.client.force_login(self.sales)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual({n.pk for n in response.context['notes']}, {allowed.pk})
        self.assertNotContains(response, 'Confidential CA evidence')
        self.assertNotContains(response, 'Unauthorized linked opportunity')
        self.assertNotContains(response, self.url('opportunity', hidden.pk))

    def test_restricted_role_cannot_read_or_write_shared_panels(self):
        self.note('Restricted cannot read', production=self.order)
        before = LeadComment.objects.count()
        self.client.force_login(self.restricted)
        for kind, record in [('lead', self.lead), ('opportunity', self.opportunity), ('production', self.order), ('customer', self.customer)]:
            with self.subTest(kind=kind):
                url = self.url(kind, record.pk)
                self.assertIn(self.client.get(url).status_code, (403, 404))
                self.assertIn(self.client.post(url, self.data()).status_code, (403, 404))
        self.assertEqual(LeadComment.objects.count(), before)

    def test_shared_feed_queries_stay_bounded_with_distinct_actors_and_missing_profiles(self):
        baseline = {}
        for size in (1, 61):
            for index in range(1 if size == 1 else 60):
                actor = get_user_model()(username=f'compact-actor-{size}-{index}')
                if index % 2:
                    get_user_model().objects.bulk_create([actor])
                else:
                    actor.save()
                    actor.employee_profile.display_name = f'Compact actor {size} {index}'
                    actor.employee_profile.save(update_fields=['display_name'])
                # Every source remains in all three related GET scopes.
                links = [{'lead': self.lead}, {'opportunity': self.opportunity}, {'production': self.order}][index % 3]
                parent = LeadComment.objects.order_by('pk').first()
                LeadComment.objects.create(content=f'Growth note {size} {index}', author_user=actor, reply_to=parent, **links)
            for kind, record in [('lead', self.lead), ('opportunity', self.opportunity), ('production', self.order)]:
                cache.clear()
                ContentType.objects.clear_cache()
                for mode in ('cold', 'warm'):
                    started = perf_counter()
                    with CaptureQueriesContext(connection) as queries:
                        response = self.client.get(self.url(kind, record.pk))
                    elapsed_ms = round((perf_counter() - started) * 1000, 2)
                    self.assertEqual(response.status_code, 200)
                    self.assertLessEqual(len(queries), 8, (size, kind, mode, len(queries)))
                    if size == 1:
                        baseline[kind, mode] = len(queries)
                    else:
                        self.assertEqual(len(queries), baseline[kind, mode], (kind, mode))
                        self.assertEqual(len(response.context['notes']), 20)
                    print('COMPACT_CHATTER_METRIC', json.dumps({'records': size, 'kind': kind, 'mode': mode, 'queries': len(queries), 'ms': elapsed_ms}), flush=True)
