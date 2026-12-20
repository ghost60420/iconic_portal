"""Prospective configuration and transfer receipt tracking; synthetic data only."""
from datetime import date
from decimal import Decimal
import json
import time
from unittest.mock import patch
from django import forms
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from crm.models import CashBankAccount, FinancialAccount, FinanceOperation, JournalEntry, JournalLine
from crm.forms import InvoicePaymentForm
from crm.forms_finance_operations import CustomerPaymentOperationForm, ExpenseOperationForm, MoneyTransferOperationForm
from crm.services.chart_of_accounts import prepare_prospective_canadian_banks, prepare_intercompany_advance_accounts, ChartOfAccountsError
from crm.services.finance_operations import save_draft_operation, submit_operation, review_operation, post_operation, FinanceOperationError, workflow_definition
from crm.services.financial_permissions import prepare_bank_field
from crm.tests import test_finance_operations as existing


@override_settings(FINANCIAL_BANK_TRACKING_ENABLED=True, FINANCIAL_CORE_WRITES_ENABLED=True,
                   FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=True)
class ProspectiveBankTests(TestCase):
    setUpTestData = classmethod(existing.FinanceOperationsTests.setUpTestData.__func__)
    invoice = existing.FinanceOperationsTests.invoice
    evidence = existing.FinanceOperationsTests.evidence
    transfer_form = existing.FinanceOperationsTests.transfer_form

    def banks(self, active=True):
        prepare_prospective_canadian_banks(actor=self.approver, dry_run=False)
        banks = list(CashBankAccount.objects.filter(gl_account__system_key__in=('RBC_BANK', 'SCOTIABANK_BANK')).select_related('gl_account').order_by('gl_account__code'))
        prepare_intercompany_advance_accounts(actor=self.approver, dry_run=False)
        if active:
            FinancialAccount.objects.filter(system_key__in=('DUE_FROM_BANGLADESH','DUE_TO_CANADA')).update(is_active=True)
            for bank in banks:
                bank.is_active = bank.gl_account.is_active = True
                bank.save(); bank.gl_account.save()
        return banks

    def test_preparation_inactive_idempotent_and_history_unchanged(self):
        old_banks = list(CashBankAccount.objects.values())
        old_gl = list(FinancialAccount.objects.values())
        journal_count = JournalEntry.objects.count()
        result = prepare_prospective_canadian_banks(actor=self.approver)
        self.assertEqual(result['banks_created'], 2)
        self.assertEqual(list(CashBankAccount.objects.values()), old_banks)
        banks = self.banks(active=False)
        self.assertTrue(all(not b.is_active and not b.gl_account.is_active and not b.masked_reference for b in banks))
        self.assertEqual(prepare_prospective_canadian_banks(actor=self.approver, dry_run=False)['banks_created'], 0)
        self.assertEqual(list(CashBankAccount.objects.filter(pk__in=[b['id'] for b in old_banks]).values()), old_banks)
        self.assertEqual(list(FinancialAccount.objects.filter(pk__in=[g['id'] for g in old_gl]).values()), old_gl)
        self.assertEqual(JournalEntry.objects.count(), journal_count)

    def test_configuration_collision_and_unauthorized_actor_fail_closed(self):
        user = get_user_model().objects.create_user(username='no-finance')
        with self.assertRaises(ChartOfAccountsError):
            prepare_prospective_canadian_banks(actor=user, dry_run=False)
        FinancialAccount.objects.create(code='1022', name='Existing unrelated asset', account_type='ASSET', normal_balance='DEBIT', system_key='COLLISION')
        with self.assertRaises(ChartOfAccountsError):
            prepare_prospective_canadian_banks(actor=self.approver, dry_run=False)
        self.assertFalse(FinancialAccount.objects.filter(system_key='RBC_BANK').exists())

    def test_default_selection_preserves_explicit_choices_and_currency_scope(self):
        rbc, scotia = self.banks()
        invoice = self.invoice('BANK-DEFAULT')
        initial = {'transaction_date': date(2026,12,20)}
        for cls, slug in ((CustomerPaymentOperationForm,'customer-payment'), (ExpenseOperationForm,'expense')):
            form = cls(user=self.submitter, workflow=workflow_definition(slug), locked_side='CA', initial=dict(initial))
            self.assertEqual(form.initial['payment_account'], rbc.pk)
            self.assertEqual(set(form.fields['payment_account'].queryset.filter(kind='BANK').values_list('pk',flat=True)), {rbc.pk, scotia.pk})
            explicit = cls(user=self.submitter, workflow=workflow_definition(slug), locked_side='CA', initial={**initial,'payment_account':scotia.pk})
            self.assertEqual(explicit.initial['payment_account'],scotia.pk)
        form = InvoicePaymentForm(invoice=invoice,user=self.submitter,initial={'payment_date':date(2026,12,20)})
        self.assertEqual(form.initial['payment_account'],rbc.pk)
        for extras in ({'payment_date':date(2026,12,19)}, {'payment_date':date(2026,12,20),'payment_method':'cash'}):
            form = InvoicePaymentForm(invoice=invoice,user=self.submitter,initial=extras)
            self.assertNotIn('payment_account',form.initial)
        form = ExpenseOperationForm(user=self.submitter,workflow=workflow_definition('expense'),locked_side='BD',initial=dict(initial))
        self.assertNotIn('payment_account',form.initial)
        form = ExpenseOperationForm(data={'payment_account':str(scotia.pk),'transaction_date':'2026-12-20'},user=self.submitter,workflow=workflow_definition('expense'),locked_side='CA')
        self.assertNotIn('payment_account',form.initial)
        self.assertEqual(form['payment_account'].value(),str(scotia.pk))
        rbc.is_active=False;rbc.save()
        form = ExpenseOperationForm(user=self.submitter,workflow=workflow_definition('expense'),locked_side='CA',initial=dict(initial))
        self.assertNotIn('payment_account',form.initial)

    def test_default_helper_one_query_no_n_plus_one(self):
        self.banks()
        def render():
            form = forms.Form()
            form.fields['payment_account'] = forms.ModelChoiceField(queryset=CashBankAccount.objects.filter(is_active=True).select_related('gl_account'))
            with self.assertNumQueries(1):
                prepare_bank_field(form,'payment_account',transaction_date=date(2026,12,20),side='CA',currency='CAD')
                str(form['payment_account'])
        render()
        for number in range(30):
            gl=FinancialAccount.objects.create(code=f'TEST{number}',system_key=f'TEST{number}',name='Synthetic extra asset',account_type='ASSET',normal_balance='DEBIT')
            CashBankAccount.objects.create(name=f'Synthetic extra bank {number}',kind='BANK',side='BD',currency='BDT',gl_account=gl)
        render()

    def transfer(self, *, status='RECEIVED', service='BANK_WIRE', source=None):
        if source is None: source=self.banks()[0]
        form = self.transfer_form(direction='CA_TO_BD',source=source,destination=self.bd_bank,amount_sent='100',amount_received='8800',fee='5')
        form.data.update(transaction_date='2026-12-20',transfer_status=status,transfer_service=service,
                         expected_receiving_amount='8900',receiving_confirmed='on' if status=='RECEIVED' else '',rate_to_bdt='88')
        if status!='RECEIVED': form.data['destination_amount']=''
        form = MoneyTransferOperationForm(data=form.data, user=self.submitter, workflow=workflow_definition('money-transfer'), locked_side=source.side)
        self.assertTrue(form.is_valid(),form.errors.as_json())
        return form.build_operation()

    def test_pending_received_and_duplicate_posting_balance_and_fee(self):
        pending = save_draft_operation(self.transfer(status='PENDING'),actor=self.submitter)
        self.assertIsNone(pending.details['destination_amount'])
        self.assertEqual(JournalEntry.objects.count(),0)
        with self.assertRaisesRegex(FinanceOperationError,'Pending or cancelled'):
            submit_operation(pending,actor=self.submitter)
        received = save_draft_operation(self.transfer(),actor=self.submitter,existing=pending)
        self.assertEqual(received.details['receiving_confirmed_by'],self.submitter.pk)
        received = submit_operation(received,actor=self.submitter)
        with self.assertRaisesRegex(FinanceOperationError,'Attach the receipt'):
            review_operation(received,actor=self.approver,action='APPROVE',notes='Verified bank receipt')
        self.evidence(received)
        approved=review_operation(received,actor=self.approver,action='APPROVE',notes='Verified bank receipt')
        posted=post_operation(approved,actor=self.approver)
        self.assertEqual(posted.transfer_receipt_status,'RECEIVED')
        self.assertEqual(JournalEntry.objects.count(),3)
        for journal in JournalEntry.objects.all():
            for native in ('native','cad','bdt'):
                lines=list(journal.lines.all())
                self.assertEqual(sum(getattr(l,native+'_debit') for l in lines),sum(getattr(l,native+'_credit') for l in lines))
        expense_lines=list(JournalLine.objects.filter(account__account_type='OPERATING_EXPENSE').select_related('account'))
        self.assertEqual([(l.account.system_key,l.native_debit) for l in expense_lines],[('BANK_FEES',Decimal('5'))])
        self.assertFalse(JournalLine.objects.filter(account__account_type='REVENUE').exists())
        due_from=JournalLine.objects.get(account__system_key='DUE_FROM_BANGLADESH')
        due_to=JournalLine.objects.get(account__system_key='DUE_TO_CANADA')
        self.assertEqual((due_from.journal.side,due_from.native_debit),('CA',Decimal('100')))
        self.assertEqual((due_to.journal.side,due_to.native_credit),('BD',Decimal('8800')))
        self.assertEqual(due_from.cad_debit,due_to.cad_credit)
        self.assertFalse(JournalLine.objects.filter(account__system_key='FX_CLEARING').exists())
        with self.assertRaises(FinanceOperationError):post_operation(approved,actor=self.approver)
        with self.assertRaisesRegex(FinanceOperationError,'reference is already'):
            submit_operation(self.transfer(),actor=self.submitter)
        self.assertEqual(JournalEntry.objects.count(),3)
        from crm.services.financial_reporting import profit_and_loss, cash_and_bank_balances
        args=dict(start_date=date(2026,12,20),end_date=date(2026,12,20))
        ca=profit_and_loss(**args,side='CA');bd=profit_and_loss(**args,side='BD');combined=profit_and_loss(**args)
        self.assertEqual((ca['revenue'],bd['revenue'],combined['revenue']),(0,0,0))
        self.assertEqual((ca['net_profit'],bd['net_profit'],combined['net_profit']),(-5,0,-5))
        ca_banks=cash_and_bank_balances(as_of_date=date(2026,12,20),side='CA')
        bd_banks=cash_and_bank_balances(as_of_date=date(2026,12,20),side='BD')
        self.assertTrue(all(row['instrument'].currency=='CAD' for row in ca_banks['rows']))
        self.assertTrue(all(row['instrument'].currency=='BDT' for row in bd_banks['rows']))
        self.client.force_login(self.approver)
        response=self.client.get(reverse('financial_core_profit_loss'),{'start':'2026-12-20','end':'2026-12-20'})
        self.assertContains(response,'Combined management overview')
        self.assertContains(response,'not a consolidated financial statement')

    def test_cancelled_cannot_post_or_reopen_and_legal_entity_blocks(self):
        cancelled=save_draft_operation(self.transfer(status='CANCELLED'),actor=self.submitter)
        with self.assertRaises(FinanceOperationError):submit_operation(cancelled,actor=self.submitter)
        with self.assertRaisesRegex(FinanceOperationError,'cannot be reopened'):
            save_draft_operation(self.transfer(),actor=self.submitter,existing=cancelled)
        with override_settings(FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False):
            with self.assertRaisesRegex(FinanceOperationError,'awaiting final confirmation'):
                submit_operation(self.transfer(),actor=self.submitter)
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_taptap_cash_methods_and_unconfirmed_receipt(self):
        self.assertEqual(self.transfer(service='TAPTAP_SEND').details['transfer_service'],'TAPTAP_SEND')
        self.assertEqual(self.transfer(service='CASH_TRANSFER',source=self.cash).details['transfer_service'],'CASH_TRANSFER')
        candidate=self.transfer();candidate.details['receiving_confirmed']=False
        with self.assertRaisesRegex(FinanceOperationError,'actual receiving amount'):
            submit_operation(candidate,actor=self.submitter)
        candidate=self.transfer();candidate.from_account=self.bank
        with self.assertRaisesRegex(FinanceOperationError,'prospective bank'):
            submit_operation(candidate,actor=self.submitter)

    def test_form_query_timing_comparison(self):
        self.banks()
        results={}
        for enabled in (False,True):
            runs=[]
            for index in range(4):
                with override_settings(FINANCIAL_BANK_TRACKING_ENABLED=enabled):
                    with CaptureQueriesContext(connection) as q:
                        start=time.perf_counter()
                        form=ExpenseOperationForm(user=self.submitter,workflow=workflow_definition('expense'),locked_side='CA',initial={'transaction_date':date(2026,12,20)})
                        str(form.as_p())
                        elapsed=(time.perf_counter()-start)*1000
                    runs.append({'queries':len(q),'ms':round(elapsed,2)})
            results['after' if enabled else 'before']=runs
        self.assertLessEqual(results['after'][-1]['queries'],results['before'][-1]['queries'])
        print('STEP2C_FORM_METRICS',json.dumps(results))

    def test_transfer_ui_draft_and_confirmation_reuses_existing_routes(self):
        self.banks()
        self.client.force_login(self.submitter)
        url=reverse('finance_operation_create',kwargs={'workflow_slug':'money-transfer'})+'?side=CA'
        response=self.client.get(url)
        self.assertContains(response,'expected_receiving_amount')
        self.assertContains(response,'receiving_confirmed')
        candidate=self.transfer(status='PENDING')
        draft=save_draft_operation(candidate,actor=self.submitter)
        response=self.client.get(reverse('finance_operation_detail',args=[draft.pk]))
        self.assertContains(response,'PENDING')
        self.assertContains(response,'Not received')
        self.assertNotContains(response,'<strong>BDT 100.00</strong>')

    def test_intercompany_preparation_and_unverified_mappings(self):
        result=prepare_intercompany_advance_accounts(actor=self.approver,dry_run=False)
        self.assertEqual(result['accounts_created'],2)
        self.assertFalse(FinancialAccount.objects.filter(subtype='INTERCOMPANY',is_active=True).exists())
        self.assertEqual(prepare_intercompany_advance_accounts(actor=self.approver,dry_run=False)['accounts_created'],0)
        candidate=self.transfer()
        FinancialAccount.objects.filter(system_key='DUE_TO_CANADA').update(is_active=False)
        with self.assertRaisesRegex(FinanceOperationError,'active intercompany'):
            submit_operation(candidate,actor=self.submitter)
        self.assertEqual(JournalEntry.objects.count(),0)

    def test_transfer_service_rechecks_both_country_permissions(self):
        candidate=self.transfer()
        with patch('crm.services.financial_permissions.accessible_financial_sides',return_value={'CA'}):
            with self.assertRaisesRegex(FinanceOperationError,'both sending and receiving'):
                save_draft_operation(candidate,actor=self.submitter)
        self.assertEqual(FinanceOperation.objects.count(),0)

    def test_bank_deactivation_after_approval_prevents_posting(self):
        received=submit_operation(self.transfer(),actor=self.submitter)
        self.evidence(received)
        approved=review_operation(received,actor=self.approver,action='APPROVE',notes='Verified receipt before deactivation')
        CashBankAccount.objects.filter(pk=approved.to_account_id).update(is_active=False)
        with self.assertRaisesRegex(FinanceOperationError,'verified active asset'):
            post_operation(approved,actor=self.approver)
        self.assertEqual(JournalEntry.objects.count(),0)

    @override_settings(FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=True,
                       FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False)
    def test_receipt_drafts_are_independent_of_bank_and_intercompany_activation(self):
        pending=save_draft_operation(self.transfer(status='PENDING'),actor=self.submitter)
        self.assertEqual(pending.details['transfer_status'],'PENDING')
        received=save_draft_operation(self.transfer(),actor=self.submitter,existing=pending)
        self.assertTrue(received.details['receiving_confirmed'])
        with self.assertRaisesRegex(FinanceOperationError,'awaiting final confirmation'):
            submit_operation(received,actor=self.submitter)
        self.assertEqual(JournalEntry.objects.count(),0)

    @override_settings(FINANCIAL_BANK_TRACKING_ENABLED=False, FINANCIAL_TRANSFER_RECEIPT_TRACKING_ENABLED=False,
                       FINANCIAL_INTERCOMPANY_ADVANCES_ENABLED=False)
    def test_optional_ui_flags_cannot_bypass_intercompany_posting_hold(self):
        candidate=self.transfer()
        self.assertNotIn('tracking_version',candidate.details)
        draft=save_draft_operation(candidate,actor=self.submitter)
        with self.assertRaisesRegex(FinanceOperationError,'awaiting final confirmation'):
            submit_operation(draft,actor=self.submitter)
        self.assertEqual(JournalEntry.objects.count(),0)
