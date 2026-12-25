"""Presentation regression: reuse real preparation services, never enable posting."""
from copy import deepcopy
from decimal import Decimal
from django.test import TestCase, override_settings
from django.urls import reverse
from crm.tests import test_step10a_opening_preparation as fixture
from crm.models import FinancialAdjustmentRequest, JournalEntry
from crm.services.financial_adjustments import save_opening_setup, opening_checklist, opening_full_reconciliation
from crm.views_financial_core import _opening_reconciliation_display


@override_settings(FINANCIAL_CORE_WRITES_ENABLED=True, FINANCIAL_CORE_REPORTING_ACTIVE=True,
    FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_BANK_OPENINGS_POSTING_ENABLED=False,
    FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False)
class OpeningSetupUITests(TestCase):
    setUpTestData = classmethod(fixture.OpeningPreparationTests.setUpTestData.__func__)
    setUp = fixture.OpeningPreparationTests.setUp
    user = fixture.OpeningPreparationTests.user
    values = fixture.OpeningPreparationTests.values
    complete = fixture.OpeningPreparationTests.complete
    document = fixture.OpeningPreparationTests.document
    banks = fixture.OpeningPreparationTests.banks

    def page(self, **params):
        self.client.force_login(self.ceo)
        response = self.client.get(reverse('finance_operations_center'), {'setup':'opening', **params})
        self.assertEqual(response.status_code, 200)
        return response

    def test_document_counts_do_not_multiply_amounts_or_progress(self):
        record = save_opening_setup(actor=self.ceo, data=self.complete())
        self.document(record)
        self.document(record)
        checklist = opening_checklist(self.ceo, self.banks())
        row = next(row for row in checklist['rows'] if row['key']=='BANK_RBC_BANK')
        self.assertEqual((row['records'], row['evidenced_records'], row['display_amount']), (1,1,Decimal('100')))
        self.assertEqual((checklist['prepared'], checklist['verified'], checklist['approved']), (0,0,0))
        self.assertEqual(JournalEntry.objects.count(), 0)

    def test_nine_sections_filter_fields_without_discarding_data(self):
        record = save_opening_setup(actor=self.ceo, data=self.values())
        response = self.page(draft=record.pk)
        self.assertEqual([step['number'] for step in response.context['opening_steps']], list(range(1,10)))
        fields = {f['field'].name:f for group in response.context['opening_field_sections'] for f in group['fields']}
        self.assertFalse(fields['bank_account']['hidden'])
        self.assertTrue(fields['customer']['hidden'])
        self.assertTrue(fields['supplier']['hidden'])
        self.assertTrue(fields['employee_reference']['hidden'])
        self.assertContains(response, 'Submit for Accountant Review')
        self.assertContains(response, 'Activation locked')
        self.assertNotContains(response, 'name="action" value="activate"')
        self.assertContains(response, 'Requires Attention')
        self.assertEqual(response.context['opening_pending'], response.context['preparation_checklist']['total'])

    def test_save_continue_preserves_single_draft_and_previous_edit(self):
        self.client.force_login(self.ceo)
        url = reverse('finance_operations_center')+'?setup=opening'
        data = self.values()
        response = self.client.post(url, {**data, 'action':'save', 'ui_navigation':'continue'})
        self.assertEqual(response.status_code,302)
        self.assertIn('step=2',response.url)
        record = FinancialAdjustmentRequest.objects.get(after_values__opening_setup=True)
        self.assertEqual(self.client.get(response.url).context['opening_active_step'],2)
        edited = self.client.post(url, {**data, 'action':'save', 'draft_id':record.pk, 'revision':1,
            'balance_status':'ZERO', 'native_amount':'0', 'balance_direction':'DEBIT', 'ui_navigation':'stay'})
        self.assertEqual(edited.status_code,302)
        self.assertIn('step=1',edited.url)
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),1)
        record.refresh_from_db()
        self.assertEqual(record.native_amount,0)
        self.assertContains(self.client.get(edited.url), 'Confirmed zero')
        stale = self.client.post(url, {**data, 'action':'save','draft_id':record.pk,'revision':1})
        self.assertEqual(stale.status_code,200)
        self.assertEqual(FinancialAdjustmentRequest.objects.count(),1)
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_country_scope_and_invalid_step_do_not_grant_access(self):
        bd = self.user('ui-bd-only','Finance',side='BD',ca=False,bd=True)
        self.client.force_login(bd)
        response = self.client.get(reverse('finance_operations_center'),{'setup':'opening','step':'1'})
        self.assertEqual(response.status_code,200)
        self.assertFalse(response.context['opening_steps'][0]['available'])
        self.assertEqual(response.context['opening_active_step'],2)
        self.assertTrue(all(row['side']=='BD' for row in response.context['preparation_checklist']['rows']))
        for step in ('bad','0','999','-1'):
            self.assertIn(self.page(step=step).context['opening_active_step'],range(1,10))

    def test_reconciliation_display_uses_existing_targets_without_mutation(self):
        save_opening_setup(actor=self.ceo, data=self.complete())
        context = opening_full_reconciliation(self.ceo)
        before = deepcopy(context)
        display = _opening_reconciliation_display(context)
        self.assertEqual(display['display_cards'][0]['assets'],Decimal('100'))
        self.assertIsNone(display['display_cards'][0]['liabilities'])
        self.assertIsNone(display['display_cards'][0]['equity'])
        self.assertEqual({key:display[key] for key in before},before)
        self.assertEqual(JournalEntry.objects.count(),0)
