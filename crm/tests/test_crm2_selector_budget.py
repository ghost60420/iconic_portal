"""Request-local permission reuse must preserve scopes and native grants."""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from crm.models import Invoice
from crm.tests import test_crm2_navigation as navigation
from crm.views_invoice import prepare_invoice_list_request


class CRM2SelectorBudgetTests(TestCase):
    setUpTestData = classmethod(navigation.CRM2NavigationTests.setUpTestData.__func__)
    actor = navigation.CRM2NavigationTests.actor
    quick = navigation.CRM2NavigationTests.quick
    invoice_for = navigation.CRM2NavigationTests.invoice_for

    def test_warm_selector_six_queries_and_no_per_row_growth(self):
        sales = self.actor("Sales")
        invoice = self.invoice_for(sales)
        self.client.force_login(sales)
        url = reverse("invoice_list")
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(self.client.get(url).status_code, 200)
        Invoice.objects.bulk_create([Invoice(customer=self.customer, opportunity=invoice.opportunity, invoice_number=f"STEP2C-SCALE-{i}", currency="CAD", invoice_region="CA", total_amount=10) for i in range(75)])
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(small), 6, [q["sql"] for q in small])
        self.assertEqual(len(large), len(small))
        self.assertLessEqual(len(response.context["invoices"]), 50)

    def test_native_direct_and_group_permissions_match_default_backend(self):
        user = self.actor("Sales")
        permissions = list(Permission.objects.order_by("pk")[:2])
        user.user_permissions.add(permissions[0])
        group = Group.objects.create(name="Step2C synthetic direct/group grants")
        group.permissions.add(permissions[1])
        user.groups.add(group)
        expected = get_user_model().objects.get(pk=user.pk).get_all_permissions()
        fresh = get_user_model().objects.get(pk=user.pk)
        prepare_invoice_list_request(fresh)
        self.assertEqual(fresh.get_all_permissions(), expected)
        user.user_permissions.clear()
        group.permissions.clear()
        next_request = get_user_model().objects.get(pk=user.pk)
        prepare_invoice_list_request(next_request)
        self.assertNotIn(f"{permissions[0].content_type.app_label}.{permissions[0].codename}", next_request.get_all_permissions())

    @override_settings(AUTHENTICATION_BACKENDS=["django.contrib.auth.backends.ModelBackend", "django.contrib.auth.backends.RemoteUserBackend"])
    def test_alternative_backend_permissions_remain_untouched(self):
        user = self.actor("Sales")
        prepare_invoice_list_request(user)
        self.assertFalse(hasattr(user, "_perm_cache"))
