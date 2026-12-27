"""Legacy owner display keeps canonical identity rules within cold/warm limits."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import EmployeeProfile, Lead, Opportunity, OrderLifecycle
from crm.services.employee_identity import get_employee_identity_index, resolve_lead_owner
from crm.tests import test_step10c1_modernization as fixture


@override_settings(OPENAI_API_KEY='', FINANCIAL_BANK_TRACKING_ENABLED=False,
    FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False, FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False,
    FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class OpportunityLegacyOwnerPerformanceTests(TestCase):
    setUpTestData = classmethod(fixture.ModernizationTests.setUpTestData.__func__)

    def setUp(self):
        fixture.ModernizationTests.setUp(self)
        OrderLifecycle.objects.create(customer=self.customer, lead=self.lead,
            opportunity=self.opportunity, production_order=self.order)
        self.client.force_login(self.ceo)
        self.url = reverse('opportunity_detail', args=[self.opportunity.pk])

    def owner(self, text, assigned=None):
        Lead.objects.filter(pk=self.lead.pk).update(owner=text, assigned_to=assigned)
        self.lead.refresh_from_db()

    def measure(self, expected, *, hydrated=True):
        cache.clear(); ContentType.objects.clear_cache()
        counts = []
        # The GET must use its own hydrated rows, not the shared identity cache.
        with patch('crm.services.employee_identity.get_employee_identity_index',
                   side_effect=AssertionError('Unexpected standalone identity lookup')):
            for temperature in ('cold', 'warm'):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200)
                self.assertLessEqual(len(queries), 8, (temperature, [q['sql'] for q in queries]))
                self.assertEqual(response.context['lead_owner_display'], expected)
                self.assertContains(response, expected)
                self.assertEqual(response.context['opportunity']._display_owner_profiles is not None, hydrated)
                counts.append(len(queries))
        return counts

    def expected(self):
        return resolve_lead_owner(self.lead, index=get_employee_identity_index(force_refresh=True))['canonical_name']

    def test_legacy_aliases_and_identity_priority_match_existing_resolver(self):
        low = get_user_model().objects.create_user('owner-low', first_name='Legacy', last_name='Person')
        high = get_user_model().objects.create_user('owner-high')
        p = low.employee_profile; p.display_name='Canonical Owner'; p.aliases=[' Old   Owner ', 'Shared alias']; p.save()
        p = high.employee_profile; p.display_name='Shared alias'; p.aliases=['Old Owner']; p.save()
        high.is_active=False; high.save(update_fields=['is_active'])
        for name in (' old owner ', 'Shared alias', 'Legacy Person', 'owner-low', low.employee_profile.employee_id):
            with self.subTest(owner=name):
                self.owner(name)
                self.measure(self.expected())
        # The same legacy display is available to an already authorized Sales user.
        self.client.force_login(self.sales)
        self.owner('Old Owner')
        self.measure(self.expected())

    def test_assigned_profile_retains_fast_path_and_canonical_display(self):
        p=self.sales.employee_profile; p.display_name='Assigned Canonical'; p.save()
        self.owner('Unrelated legacy owner', assigned=self.sales)
        self.measure('Assigned Canonical', hydrated=False)

    def test_missing_assigned_profile_preserves_user_fallback(self):
        user=get_user_model()(username='missing-owner',first_name='Missing',last_name='Profile')
        get_user_model().objects.bulk_create([user])
        self.owner(self.sales.employee_profile.display_name, assigned=user)
        self.measure(self.expected())

    def test_unknown_empty_and_absent_lead_keep_existing_labels(self):
        for text in ('  Historical   Owner  ', ''):
            self.owner(text); self.measure(self.expected())
        Opportunity.objects.filter(pk=self.opportunity.pk).update(lead=None)
        self.measure('Unassigned', hydrated=False)

    def test_employee_and_alias_growth_has_no_query_growth_or_business_writes(self):
        self.owner('Growth alias')
        profile=self.sales.employee_profile; profile.display_name='Growth Owner'; profile.aliases=['Growth alias']; profile.save()
        before=self.measure(self.expected())
        for index in range(100):
            user=get_user_model().objects.create_user(f'owner-growth-{index}')
            profile=user.employee_profile; profile.aliases=['Growth alias', f'Historical alias {index}']; profile.save()
        protected=(list(Lead.objects.values()),list(Opportunity.objects.values()))
        self.assertEqual(self.measure(self.expected()), before)
        self.assertEqual(protected,(list(Lead.objects.values()),list(Opportunity.objects.values())))
