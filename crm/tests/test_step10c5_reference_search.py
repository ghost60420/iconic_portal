"""Isolated legacy-reference UI gates; no financial records are changed by GETs."""
from datetime import date
from decimal import Decimal
import json
import time

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import AccountingEntry, AccountingAttachment, FinancialDisplayReference, FinancialReferenceSequence


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=False, FINANCIAL_CORE_REPORTING_ACTIVE=False,
    FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class LegacyReferenceSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ceo = get_user_model().objects.create_superuser('legacy-search-ceo', password='isolated-test')
        cls.users = {'ceo': cls.ceo}
        for role, group, ca, bd in [('finance', 'Finance', True, True), ('sales', 'Sales', False, False),
                ('production', 'Production Manager', False, False),
                ('restricted', 'Assigned Production Only', False, False),
                ('bd_finance', 'Finance', False, True), ('ca_finance', 'Finance', True, False)]:
            user = get_user_model().objects.create_user('legacy-search-' + role, password='isolated-test')
            user.groups.add(Group.objects.get_or_create(name=group)[0])
            access = user.access
            access.role = 'BD' if role == 'bd_finance' else 'CA'
            access.can_accounting_ca, access.can_accounting_bd = ca, bd
            access.save()
            cls.users[role] = user
        cls.ca = cls.entry('CA', 'Original outbound description')
        cls.bd = cls.entry('BD', 'Original incoming description')
        cls.other = cls.entry('CA', 'Unrelated legacy expense', original='UNRELATED-OLD-REF')
        cls.reference = 'TRF-2026-00040'
        root = FinancialDisplayReference.objects.create(source_model='crm.accountingentry', source_object_id=cls.ca.pk,
            reference=cls.reference, reference_date=cls.ca.date, date_basis='isolated_fixture')
        FinancialDisplayReference.objects.create(source_model='crm.accountingentry', source_object_id=cls.bd.pk,
            canonical_reference=root, reference_date=cls.bd.date, date_basis='explicit_source_alias')

    @staticmethod
    def entry(side, description, original='ISOLATED-OLD-TRANSFER'):
        return AccountingEntry.objects.create(date=date(2026, 1, 3), side=side,
            direction='OUT' if side == 'CA' else 'IN', main_type='TRANSFER',
            currency='CAD' if side == 'CA' else 'BDT', amount_original=Decimal('10') if side == 'CA' else Decimal('1000'),
            rate_to_cad=Decimal('1') if side == 'CA' else Decimal('100'),
            rate_to_bdt=Decimal('100') if side == 'CA' else Decimal('1'),
            transfer_ref=original, description=description)

    def snapshot(self):
        return {model._meta.label: list(model.objects.order_by('pk').values()) for model in (
            AccountingEntry, FinancialDisplayReference, FinancialReferenceSequence,
            get_user_model(), get_user_model().groups.through, get_user_model().user_permissions.through)}

    def test_old_and_new_search_resolve_both_legs_without_changing_sources(self):
        self.client.force_login(self.ceo)
        before = self.snapshot()
        for query in ('ISOLATED-OLD-TRANSFER', self.reference, self.reference.lower()):
            response = self.client.get(reverse('accounting_entry_list'), {'q': query})
            self.assertEqual(response.status_code, 200)
            self.assertEqual({e.pk for e in response.context['entries']}, {self.ca.pk, self.bd.pk})
            self.assertContains(response, self.reference)
            self.assertContains(response, 'Original reference: ISOLATED-OLD-TRANSFER', count=2)
        self.assertEqual(self.snapshot(), before)

    def test_existing_filters_and_export_scope_preserve_original_values(self):
        self.client.force_login(self.ceo)
        response = self.client.get(reverse('accounting_entry_list'), {'q': self.reference, 'side': 'BD', 'year': 2026, 'month': 1, 'main_type': 'TRANSFER'})
        self.assertEqual([e.pk for e in response.context['entries']], [self.bd.pk])
        self.assertEqual(response.context['total_bd_net_bdt'], Decimal('1000'))
        self.assertEqual(response.context['total_ca_net_cad'], Decimal('0'))
        for term in ('ISOLATED-OLD-TRANSFER', self.reference):
            response = self.client.get(reverse('accounting_list_export_csv'), {'q': term, 'side': 'BD', 'year': 2026, 'month': 1, 'main_type': 'TRANSFER'})
            self.assertEqual(response.status_code, 200)
            text = response.content.decode()
            self.assertIn('Original incoming description', text)
            self.assertNotIn('Original outbound description', text)
            self.assertNotIn('Unrelated legacy expense', text)
        response = self.client.get(reverse('accounting_entry_list'), {'q': self.reference, 'year': 2025})
        self.assertEqual(response.context['entries'], [])

    def test_five_roles_and_country_permissions_are_enforced_on_search(self):
        for role, user in self.users.items():
            self.client.force_login(user)
            before = self.snapshot()
            for term in (self.reference, 'ISOLATED-OLD-TRANSFER'):
                response = self.client.get(reverse('accounting_entry_list'), {'q': term})
                if role in ('sales', 'production', 'restricted'):
                    self.assertEqual(response.status_code, 403, role)
                    self.assertNotContains(response, 'Original outbound description', status_code=403)
                else:
                    self.assertEqual(response.status_code, 200, role)
                    expected = {self.bd.pk} if role == 'bd_finance' else {self.ca.pk} if role == 'ca_finance' else {self.ca.pk, self.bd.pk}
                    self.assertEqual({e.pk for e in response.context['entries']}, expected)
            self.assertEqual(self.snapshot(), before)

    def test_cold_warm_query_budget_and_growth(self):
        self.client.force_login(self.ceo)
        results = []
        for size in (2, 42):
            if size > 2:
                for i in range(40):
                    self.entry('CA', 'Bounded legacy record ' + str(i))
            cache.clear()
            ContentType.objects.clear_cache()
            counts = []
            for mode in ('cold', 'warm'):
                with CaptureQueriesContext(connection) as captured:
                    started = time.perf_counter()
                    response = self.client.get(reverse('accounting_entry_list'), {'q': 'ISOLATED-OLD-TRANSFER'})
                    ms = round((time.perf_counter() - started) * 1000, 2)
                self.assertEqual(response.status_code, 200)
                counts.append(len(captured))
                results.append({'size': size, 'mode': mode, 'queries': len(captured), 'ms': ms})
                if len(captured) > 6:
                    print('LEGACY_REFERENCE_SQL', json.dumps([q['sql'] for q in captured]))
                self.assertLessEqual(len(captured), 6)
            if size == 2:
                baseline = counts
            else:
                self.assertEqual(counts, baseline)
        print('LEGACY_REFERENCE_SEARCH_PERFORMANCE', json.dumps(results))

    def test_country_group_controls_keep_existing_semantics_without_repeated_reads(self):
        user = self.users['bd_finance']
        self.client.force_login(user)
        for group_name, permitted in ((None, False), ('  Canada  ', True)):
            if group_name:
                user.groups.add(Group.objects.get_or_create(name=group_name)[0])
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse('accounting_entry_list'), {'q': self.reference})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['legacy_canada_group'], permitted)
            self.assertLessEqual(len(queries), 6)
            self.assertEqual({e.pk for e in response.context['entries']}, {self.bd.pk})

    def test_totals_cover_rows_beyond_visible_limit_and_attachments_remain_available(self):
        self.client.force_login(self.ceo)
        for i in range(500):
            self.entry('CA', 'Additional historical row ' + str(i))
        newest = AccountingEntry.objects.order_by('-pk').first()
        document = AccountingAttachment.objects.create(entry=newest, file='isolated/reference.pdf',
                                                        original_name='Preserved reference.pdf')
        cache.clear()
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse('accounting_entry_list'), {'q': 'ISOLATED-OLD-TRANSFER'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['entries']), 500)
        self.assertEqual(response.context['total_ca_net_cad'], Decimal('-5010'))
        self.assertEqual(response.context['total_bd_net_bdt'], Decimal('1000'))
        self.assertContains(response, 'Preserved reference.pdf')
        self.assertContains(response, reverse('accounting_attachment_download', args=[document.pk]))
        self.assertLessEqual(len(captured), 6)
        response = self.client.get(reverse('accounting_entry_list'), {'q': 'DOES-NOT-EXIST'})
        self.assertEqual(response.context['entries'], [])
        self.assertEqual(response.context['total_ca_net_cad'], 0)
        self.assertEqual(response.context['total_bd_net_bdt'], 0)
