"""Real-profile invoice budget regression: position remains a fresh permission input."""
from decimal import Decimal
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from crm.models import Customer, EmployeeProfile, Invoice, Position
from crm.tests import test_quotation_invoice_form as fixture


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True)
class InvoiceProfileBudgetTests(TestCase):
    setUpTestData = classmethod(fixture.QuotationInvoiceFormTests.setUpTestData.__func__)
    actor = fixture.QuotationInvoiceFormTests.actor
    quick = fixture.QuotationInvoiceFormTests.quick

    def setUp(self):
        self.user = self.actor('Finance', 'BD')
        self.user.groups.add(Group.objects.get_or_create(name='Sales')[0])
        self.position = Position.objects.get_or_create(code='accounts_manager', defaults={'name': 'Accounts Manager'})[0]
        EmployeeProfile.objects.update_or_create(user=self.user, defaults={'position_ref': self.position})
        source = self.quick(self.user, 'BD')
        self.invoice = Invoice.objects.create(
            quick_costing=source, opportunity=source.opportunity, customer=self.customer,
            invoice_number='STEP3A-OWN', currency='BDT', invoice_region='BD', invoice_market='bangladesh',
            subtotal=Decimal('100.00'), total_amount=Decimal('100.00'), paid_amount=Decimal('25.00'),
        )
        other_customer = Customer.objects.create(account_brand='STEP3A PRIVATE CANADIAN BUYER')
        self.foreign = Invoice.objects.create(customer=other_customer, invoice_number='STEP3A-PRIVATE',
            currency='CAD', invoice_region='CA', total_amount=Decimal('777.00'))
        self.client.force_login(self.user)

    def check_route(self, name, args=(), params=None, budget=8):
        cache.clear(); ContentType.objects.clear_cache()
        responses = []
        for temperature in ('cold', 'warm'):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse(name, args=args), params or {})
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(queries), budget, (name, temperature, len(queries)))
            self.assertFalse(any('FROM "crm_position"' in q['sql'] for q in queries))
            responses.append(response)
        return responses

    def test_invoice_detail_and_search_cold_warm_values_and_scope(self):
        for response in self.check_route('invoice_view', (self.invoice.pk,)):
            invoice = response.context['invoice']
            self.assertEqual((invoice.total_amount, invoice.paid_amount, invoice.balance),
                             (Decimal('100'), Decimal('25'), Decimal('75')))
            self.assertEqual(invoice.currency, 'BDT')
            self.assertTrue(response.context['can_archive_invoice'])
        for response in self.check_route('invoice_list', params={'q': 'STEP3A', 'side': 'BD'}, budget=6):
            self.assertEqual([row.pk for row in response.context['invoices']], [self.invoice.pk])
            self.assertNotContains(response, self.foreign.invoice_number)
            self.assertTrue(response.context['can_archive_invoices'])
        self.assertEqual(self.client.get(reverse('invoice_view', args=[self.foreign.pk])).status_code, 404)

    def test_position_permission_change_is_seen_on_the_next_request(self):
        self.assertTrue(self.client.get(reverse('invoice_list')).context['can_archive_invoices'])
        staff = Position.objects.get_or_create(code='staff', defaults={'name': 'Staff'})[0]
        EmployeeProfile.objects.filter(user=self.user).update(position_ref=staff)
        for response in self.check_route('invoice_list', params={'q': 'STEP3A', 'side': 'BD'}, budget=6):
            self.assertFalse(response.context['can_archive_invoices'])
            self.assertEqual([row.pk for row in response.context['invoices']], [self.invoice.pk])
        for response in self.check_route('invoice_view', (self.invoice.pk,)):
            self.assertFalse(response.context['can_archive_invoice'])

    def test_missing_position_and_legacy_position_remain_supported(self):
        EmployeeProfile.objects.filter(user=self.user).update(position_ref=None, position='accounts_manager')
        self.assertTrue(self.client.get(reverse('invoice_list')).context['can_archive_invoices'])
        EmployeeProfile.objects.filter(user=self.user).update(position='')
        self.assertFalse(self.client.get(reverse('invoice_list')).context['can_archive_invoices'])
        for response in self.check_route('invoice_list', params={'q': 'NO MATCH'}, budget=6):
            self.assertEqual(list(response.context['invoices']), [])
