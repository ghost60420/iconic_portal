from decimal import Decimal

from django import forms
from django.db.models import Q

from crm.models import (
    BankReconciliation,
    BankStatementLine,
    CashBankAccount,
    Customer,
    ExpenseCategory,
    ExpenseRecord,
    FinancialAccount,
    FinancialAdjustmentRequest,
    FinancialDocument,
    FinancialBudget,
    HistoricalExchangeRate,
    Invoice,
    JournalEntry,
    PayrollBatch,
    PayrollLine,
    ProductionCostRecord,
    RecurringExpenseTemplate,
    Supplier,
    SupplierBill,
)
from crm.services.financial_permissions import accessible_financial_sides


class CoreModelForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        sides = accessible_financial_sides(self.user) if self.user else set()
        if sides and "side" in self.fields:
            self.fields["side"].choices = [
                choice for choice in self.fields["side"].choices if not choice[0] or choice[0] in sides
            ]
        for name in ("payment_account", "account"):
            if sides and name in self.fields and hasattr(self.fields[name], "queryset"):
                self.fields[name].queryset = self.fields[name].queryset.filter(side__in=sides)
        for name in ("supplier", "vendor"):
            if sides and name in self.fields and hasattr(self.fields[name], "queryset"):
                self.fields[name].queryset = self.fields[name].queryset.filter(side__in=sides)
        if sides and "supplier_bill" in self.fields:
            self.fields["supplier_bill"].queryset = self.fields["supplier_bill"].queryset.filter(side__in=sides)
        if sides and "expense" in self.fields:
            self.fields["expense"].queryset = self.fields["expense"].queryset.filter(side__in=sides)
        if sides and "production_order" in self.fields:
            side_query = Q(pk__in=[])
            if "BD" in sides:
                side_query |= Q(factory_location__iexact="bd")
            if "CA" in sides:
                side_query |= ~Q(factory_location__iexact="bd")
            self.fields["production_order"].queryset = self.fields["production_order"].queryset.filter(side_query)
        for field in self.fields.values():
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")
            if isinstance(field.widget, forms.DateInput):
                field.widget.input_type = "date"


class SupplierForm(CoreModelForm):
    class Meta:
        model = Supplier
        fields = ("code", "name", "side", "default_currency", "contact_name", "email", "phone", "tax_identifier")


class SupplierBillForm(CoreModelForm):
    supporting_document = forms.FileField(required=False)

    class Meta:
        model = SupplierBill
        fields = (
            "supplier", "bill_number", "bill_date", "due_date", "currency", "amount_before_tax", "tax_amount",
            "total_amount", "rate_to_cad", "rate_to_bdt", "expense_account", "production_order", "department", "side",
            "description", "change_reason",
        )
        widgets = {"bill_date": forms.DateInput(), "due_date": forms.DateInput(), "description": forms.Textarea(attrs={"rows": 2})}

    def clean(self):
        cleaned = super().clean()
        before_tax = cleaned.get("amount_before_tax") or Decimal("0")
        tax = cleaned.get("tax_amount") or Decimal("0")
        total = cleaned.get("total_amount") or Decimal("0")
        if total != before_tax + tax:
            self.add_error("total_amount", "Total must equal amount before tax plus tax.")
        return cleaned


class ExpenseRecordForm(CoreModelForm):
    supporting_document = forms.FileField(required=False)

    class Meta:
        model = ExpenseRecord
        fields = (
            "expense_number", "expense_date", "vendor", "vendor_name", "category", "department", "side", "currency",
            "amount_before_tax", "tax_amount", "total_amount", "rate_to_cad", "rate_to_bdt", "payment_method",
            "payment_account", "payment_status", "due_date", "description", "business_purpose", "production_order",
            "change_reason",
        )
        widgets = {
            "expense_date": forms.DateInput(), "due_date": forms.DateInput(), "description": forms.Textarea(attrs={"rows": 2}),
            "business_purpose": forms.Textarea(attrs={"rows": 2}),
        }

    def clean(self):
        cleaned = super().clean()
        before_tax = cleaned.get("amount_before_tax") or Decimal("0")
        tax = cleaned.get("tax_amount") or Decimal("0")
        if cleaned.get("total_amount") != before_tax + tax:
            self.add_error("total_amount", "Total must equal amount before tax plus tax.")
        return cleaned


class ExpenseCategoryForm(CoreModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ("code", "name", "subcategory", "default_account", "is_production_cost", "is_active")


class RecurringExpenseTemplateForm(CoreModelForm):
    class Meta:
        model = RecurringExpenseTemplate
        fields = (
            "name", "frequency", "start_date", "end_date", "expected_amount", "currency", "vendor", "vendor_name",
            "category", "department", "side", "reminder_days_before", "due_day", "description", "is_active",
        )
        widgets = {"start_date": forms.DateInput(), "end_date": forms.DateInput(), "description": forms.Textarea(attrs={"rows": 2})}


class HistoricalExchangeRateForm(CoreModelForm):
    class Meta:
        model = HistoricalExchangeRate
        fields = ("rate_date", "source_currency", "target_currency", "rate", "source_name", "evidence_reference")
        widgets = {"rate_date": forms.DateInput()}


class CashBankAccountForm(CoreModelForm):
    def clean(self):
        c = super().clean()
        from crm.services.chart_of_accounts import STEP9_INSTRUMENT_KEYS
        account = c.get('gl_account')
        if account and account.system_key in STEP9_INSTRUMENT_KEYS and c.get('is_active'):
            self.add_error('is_active', 'Unverified account activation is disabled. Complete reconciliation and obtain separate written CEO activation approval.')
        if self.instance.pk and self.instance.gl_account_id and account and self.instance.gl_account_id != account.pk:
            self.add_error('gl_account', 'Existing bank mappings must not be changed through setup. Submit a separately approved mapping review.')
        return c

    class Meta:
        model = CashBankAccount
        fields = ("name", "kind", "side", "currency", "gl_account", "institution_name", "masked_reference", "is_active")


class FinancialBudgetForm(CoreModelForm):
    class Meta:
        model = FinancialBudget
        fields = ("year", "month", "side", "department", "account", "currency", "amount", "change_reason")


class BankReconciliationForm(CoreModelForm):
    class Meta:
        model = BankReconciliation
        fields = (
            "account", "statement_start_date", "statement_end_date", "statement_opening_balance", "statement_closing_balance",
            "change_reason",
        )
        widgets = {"statement_start_date": forms.DateInput(), "statement_end_date": forms.DateInput()}


class BankStatementLineForm(CoreModelForm):
    class Meta:
        model = BankStatementLine
        fields = ("transaction_date", "reference", "description", "amount", "is_imported")
        widgets = {"transaction_date": forms.DateInput()}


class ProductionCostRecordForm(CoreModelForm):
    class Meta:
        model = ProductionCostRecord
        fields = (
            "production_order", "customer", "opportunity", "category", "estimated_amount", "actual_amount", "currency",
            "supplier", "supplier_bill", "expense", "payment_status", "cost_date", "description", "change_reason",
        )
        widgets = {"cost_date": forms.DateInput(), "description": forms.Textarea(attrs={"rows": 2})}


class PayrollBatchForm(CoreModelForm):
    class Meta:
        model = PayrollBatch
        fields = ("reference", "period_start", "period_end", "side", "currency", "department", "change_reason")
        widgets = {"period_start": forms.DateInput(), "period_end": forms.DateInput()}


class PayrollLineForm(CoreModelForm):
    class Meta:
        model = PayrollLine
        fields = (
            "employee", "employee_reference", "base_salary", "overtime", "bonus", "commission", "deductions",
            "employer_cost", "net_pay", "department", "change_reason",
        )


class PayrollPaymentForm(forms.Form):
    payment_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    payment_account = forms.ModelChoiceField(queryset=CashBankAccount.objects.none())
    rate_to_cad = forms.DecimalField(max_digits=20, decimal_places=10, required=False)
    rate_to_bdt = forms.DecimalField(max_digits=20, decimal_places=10, required=False)

    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        self.fields["payment_account"].queryset = CashBankAccount.objects.filter(
            is_active=True, side__in=accessible_financial_sides(user)
        ).order_by("side", "name")
        for field in self.fields.values():
            field.widget.attrs.setdefault(
                "class", "form-select" if isinstance(field.widget, forms.Select) else "form-control"
            )


class CustomerReceiptForm(forms.Form):
    customer = forms.ModelChoiceField(queryset=Customer.objects.none())
    invoices = forms.ModelMultipleChoiceField(queryset=Invoice.objects.none(), required=False)
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    currency = forms.ChoiceField(choices=(("CAD", "CAD"), ("USD", "USD"), ("BDT", "BDT")))
    receipt_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    payment_account = forms.ModelChoiceField(queryset=CashBankAccount.objects.none())
    payment_method = forms.ChoiceField(choices=(("bank", "Bank"), ("cash", "Cash"), ("card", "Card"), ("mobile", "Mobile"), ("other", "Other")))
    reference = forms.CharField(max_length=100)
    rate_to_cad = forms.DecimalField(max_digits=20, decimal_places=10, required=False)
    rate_to_bdt = forms.DecimalField(max_digits=20, decimal_places=10, required=False)
    evidence_reference = forms.CharField(max_length=255)
    supporting_document = forms.FileField(required=False)

    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        from crm.services.financial_permissions import scope_invoices_for_user

        invoices = scope_invoices_for_user(
            Invoice.objects.filter(financial_state__document_status="ISSUED"), user
        ).order_by("due_date", "id")
        self.fields["invoices"].queryset = invoices
        self.fields["customer"].queryset = Customer.objects.filter(invoice__in=invoices).distinct().order_by(
            "account_brand", "contact_name"
        )
        self.fields["payment_account"].queryset = CashBankAccount.objects.filter(
            is_active=True, side__in=accessible_financial_sides(user)
        ).order_by("side", "name")
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-select" if isinstance(field.widget, (forms.Select, forms.SelectMultiple)) else "form-control")


class SupplierPaymentForm(forms.Form):
    supplier = forms.ModelChoiceField(queryset=Supplier.objects.none())
    bills = forms.ModelMultipleChoiceField(queryset=SupplierBill.objects.none(), required=False)
    amount = forms.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0.01"))
    currency = forms.ChoiceField(choices=(("CAD", "CAD"), ("USD", "USD"), ("BDT", "BDT")))
    payment_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    payment_account = forms.ModelChoiceField(queryset=CashBankAccount.objects.none())
    payment_method = forms.CharField(max_length=30, initial="bank")
    reference = forms.CharField(max_length=100)
    rate_to_cad = forms.DecimalField(max_digits=20, decimal_places=10, required=False)
    rate_to_bdt = forms.DecimalField(max_digits=20, decimal_places=10, required=False)
    evidence_reference = forms.CharField(max_length=255)
    supporting_document = forms.FileField(required=False)

    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        sides = accessible_financial_sides(user)
        self.fields["supplier"].queryset = Supplier.objects.filter(is_active=True, side__in=sides).order_by("name")
        self.fields["bills"].queryset = SupplierBill.objects.filter(
            approval_status=SupplierBill.APPROVAL_APPROVED, side__in=sides
        ).exclude(payment_status=SupplierBill.PAYMENT_PAID).order_by("due_date", "id")
        self.fields["payment_account"].queryset = CashBankAccount.objects.filter(
            is_active=True, side__in=sides
        ).order_by("side", "name")
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-select" if isinstance(field.widget, (forms.Select, forms.SelectMultiple)) else "form-control")


class FactoryTimelineEstimateForm(forms.Form):
    estimated_days = forms.IntegerField(min_value=1, label="Estimated Production Days")
    daily_factory_cost = forms.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=Decimal("0.01"),
        label="Daily Factory Operating Cost",
    )
    daily_cost_currency = forms.CharField(label="Daily Cost Currency", disabled=True)

    def __init__(self, *args, **kwargs):
        can_override_rate = kwargs.pop("can_override_rate", False)
        super().__init__(*args, **kwargs)
        self.fields["daily_factory_cost"].disabled = not can_override_rate
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-select" if isinstance(field.widget, forms.Select) else "form-control")


class FactoryTimelineActualForm(forms.Form):
    actual_days = forms.IntegerField(min_value=1, label="Actual Production Days")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")


class FinancialExceptionDecisionForm(forms.Form):
    ACTION_CHOICES = (
        ("EVIDENCE_REQUIRED", "Mark evidence required"),
        ("REJECTED", "Reject proposed correction"),
        ("INCOMPLETE", "Mark historical data incomplete"),
        ("DEFERRED", "Defer for later review"),
    )

    action = forms.ChoiceField(choices=ACTION_CHOICES)
    notes = forms.CharField(widget=forms.Textarea(attrs={"rows": 4}), min_length=5)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["action"].widget.attrs["class"] = "form-select"
        self.fields["notes"].widget.attrs["class"] = "form-control"


class FinancialEvidenceUploadForm(forms.Form):
    evidence = forms.FileField()
    description = forms.CharField(max_length=255)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"


class FinancialAdjustmentProposalForm(CoreModelForm):
    evidence_documents = forms.ModelMultipleChoiceField(
        queryset=FinancialDocument.objects.none(),
        required=True,
        help_text="Select at least one reviewed evidence document.",
    )

    class Meta:
        model = FinancialAdjustmentRequest
        fields = (
            "adjustment_type", "journal_date", "side", "currency", "native_amount", "rate_to_cad",
            "rate_to_bdt", "debit_account", "credit_account", "source_journal", "reason", "before_values",
            "after_values", "evidence_documents",
        )
        widgets = {
            "journal_date": forms.DateInput(),
            "reason": forms.Textarea(attrs={"rows": 3}),
            "before_values": forms.Textarea(attrs={"rows": 3}),
            "after_values": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, exception=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.exception = exception
        for name in ("native_amount", "rate_to_cad", "rate_to_bdt", "debit_account", "credit_account"):
            self.fields[name].required = True
        self.fields["debit_account"].queryset = FinancialAccount.objects.filter(
            is_active=True, system_key__isnull=False
        ).order_by("code")
        self.fields["credit_account"].queryset = FinancialAccount.objects.filter(
            is_active=True, system_key__isnull=False
        ).order_by("code")
        sides = accessible_financial_sides(user) if user else set()
        self.fields["source_journal"].queryset = JournalEntry.objects.filter(
            state=JournalEntry.STATE_POSTED, side__in=sides
        ).order_by("-journal_date", "-id")
        self.fields["evidence_documents"].queryset = (
            FinancialDocument.objects.filter(content_type__app_label="crm", content_type__model="financialexceptionreview", object_id=exception.pk).order_by("created_at") if exception else FinancialDocument.objects.none()
        )
        if not self.is_bound and exception is not None and "documents" in getattr(exception, "_prefetched_objects_cache", {}):
            accounts = list(self.fields["debit_account"].queryset)
            for name in ("debit_account", "credit_account"):
                field = self.fields[name]
                field.choices = [("", field.empty_label)] + [(account.pk, field.label_from_instance(account)) for account in accounts]
            field = self.fields["evidence_documents"]
            documents = sorted(exception._prefetched_objects_cache["documents"], key=lambda row: row.created_at)
            field.choices = [(document.pk, field.label_from_instance(document)) for document in documents]


    def clean(self):
        cleaned = super().clean()
        adjustment_type = cleaned.get("adjustment_type")
        source_journal = cleaned.get("source_journal")
        if adjustment_type == FinancialAdjustmentRequest.TYPE_REVERSAL and not source_journal:
            self.add_error("source_journal", "Select the posted journal to reverse.")
        if adjustment_type != FinancialAdjustmentRequest.TYPE_REVERSAL and source_journal:
            self.add_error("source_journal", "An original journal is only valid for a reversal.")
        for field_name in ("rate_to_cad", "rate_to_bdt"):
            if (cleaned.get(field_name) or Decimal("0")) <= 0:
                self.add_error(field_name, "An evidenced positive exchange-rate snapshot is required.")
        if cleaned.get("debit_account") == cleaned.get("credit_account"):
            self.add_error("credit_account", "Debit and credit accounts must be different.")
        return cleaned


class HistoricalBalanceProposalForm(forms.Form):
    """Manual evidence collection using the existing adjustment request record."""
    balance_kind = forms.ChoiceField(choices=(('BANK_CASH', 'Bank or cash opening'),
        ('RECEIVABLE', 'Outstanding customer balance'), ('PAYABLE', 'Outstanding supplier balance'),
        ('LIABILITY', 'Existing liability'), ('OWNER', 'Owner balance')))
    journal_date = forms.DateField(label='Effective date', widget=forms.DateInput(attrs={'type': 'date'}))
    side = forms.ChoiceField(label='Country', choices=(('CA', 'Canada'), ('BD', 'Bangladesh')))
    currency = forms.ChoiceField(choices=(('CAD', 'CAD'), ('BDT', 'BDT'), ('USD', 'USD')))
    native_amount = forms.DecimalField(label='Verified amount', max_digits=18, decimal_places=2,
        min_value=Decimal('0.01'), help_text='Unknown is not zero. Record a verified zero in evidence; it needs no journal.')
    balance_account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), label='Balance account')
    balance_direction = forms.ChoiceField(choices=(('', 'Select confirmed direction'), ('DEBIT', 'Debit balance'), ('CREDIT', 'Credit balance')),
        help_text='Use the direction confirmed by the accountant; no treatment is assumed.')
    offset_account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), label='Accountant-approved offset')
    source_reference = forms.CharField(max_length=200,
        help_text='Unique customer/supplier/account identifier plus original statement or balance reference. Reuse it when reviewing this same balance.')
    rate_to_cad = forms.DecimalField(label='Verified CAD per currency unit', max_digits=20, decimal_places=10, min_value=Decimal('0.0000000001'))
    rate_to_bdt = forms.DecimalField(label='Verified BDT per currency unit', max_digits=20, decimal_places=10, min_value=Decimal('0.0000000001'))
    reason = forms.CharField(label='Supporting reference and notes', widget=forms.Textarea(attrs={'rows': 3}))
    evidence_documents = forms.ModelMultipleChoiceField(queryset=FinancialDocument.objects.none(),
        help_text='Attach the statement or detailed balance schedule in Supporting Evidence first.')

    def __init__(self, *args, exception=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        sides = accessible_financial_sides(user) if user else set()
        if exception and exception.side:
            sides &= {exception.side}
        self.fields['side'].choices = [item for item in self.fields['side'].choices if item[0] in sides]
        accounts = FinancialAccount.objects.filter(is_active=True).exclude(system_key__isnull=True).exclude(system_key='').order_by('code')
        self.fields['balance_account'].queryset = accounts.filter(account_type__in=('ASSET', 'LIABILITY', 'EQUITY'))
        self.fields['offset_account'].queryset = accounts
        self.fields['evidence_documents'].queryset = FinancialDocument.objects.filter(
            content_type__app_label='crm', content_type__model='financialexceptionreview', object_id=exception.pk
        ) if exception else FinancialDocument.objects.none()
        self.fields['evidence_documents'].label_from_instance = lambda document: document.description or document.file.name
        if not self.is_bound:
            # Reuse one lookup for both controls and the existing prefetched evidence.
            rows = list(accounts)
            for name in ('balance_account', 'offset_account'):
                field = self.fields[name]
                field.choices = [('', field.empty_label)] + [(r.pk, field.label_from_instance(r)) for r in rows
                    if name == 'offset_account' or r.account_type in ('ASSET', 'LIABILITY', 'EQUITY')]
            if exception and 'documents' in getattr(exception, '_prefetched_objects_cache', {}):
                field = self.fields['evidence_documents']
                field.choices = [(r.pk, field.label_from_instance(r)) for r in exception._prefetched_objects_cache['documents']]
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')

    def clean(self):
        cleaned = super().clean()
        account, offset = cleaned.get('balance_account'), cleaned.get('offset_account')
        kind = cleaned.get('balance_kind')
        valid = {'BANK_CASH': lambda a: a.account_type == 'ASSET' and a.subtype in ('BANK', 'CASH'),
                 'RECEIVABLE': lambda a: a.system_key == 'ACCOUNTS_RECEIVABLE',
                 'PAYABLE': lambda a: a.system_key == 'ACCOUNTS_PAYABLE',
                 'LIABILITY': lambda a: a.account_type == 'LIABILITY',
                 'OWNER': lambda a: a.account_type in ('EQUITY', 'LIABILITY')}
        if account and kind and not valid[kind](account):
            self.add_error('balance_account', 'Select the existing control account appropriate to this balance type.')
        if account and account == offset:
            self.add_error('offset_account', 'The balance account and offset must be different.')
        currency = cleaned.get('currency')
        for code, field in (('CAD', 'rate_to_cad'), ('BDT', 'rate_to_bdt')):
            if currency == code and cleaned.get(field) != Decimal('1'):
                self.add_error(field, 'The rate to the same currency must equal 1.')
        if account and offset and kind:
            debit = cleaned.get('balance_direction') == 'DEBIT'
            cleaned.update(adjustment_type={'RECEIVABLE': 'RECEIVABLE', 'PAYABLE': 'PAYABLE'}.get(kind, 'OPENING'),
                debit_account=account if debit else offset, credit_account=offset if debit else account,
                source_journal=None, before_values={'historical_balance': 'unverified'},
                after_values={'manual_balance_proposal': True, 'balance_kind': kind, 'balance_account_id': account.pk,
                    'source_reference': cleaned.get('source_reference', '').strip().casefold(),
                    'balance_direction': cleaned.get('balance_direction'), 'activation': 'pending_separate_approval'})
        return cleaned


class BankOpeningBalanceProposalForm(forms.Form):
    """Small entry form feeding the existing evidenced adjustment workflow."""
    bank_account = forms.ModelChoiceField(queryset=CashBankAccount.objects.none(), label="Bank",
        help_text="If no bank appears, Finance must first prepare the inactive RBC/Scotiabank configuration.")
    journal_date = forms.DateField(label="Opening date", widget=forms.DateInput(attrs={"type": "date"}))
    statement_balance = forms.DecimalField(max_digits=18, decimal_places=2, label="Statement balance (CAD)",
        help_text="Enter the evidenced balance, including a minus sign for an overdraft. Leave unknown amounts unentered.")
    offset_account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(),
        help_text="Choose the accountant-approved offset. No offset or opening balance is assumed.")
    rate_to_bdt = forms.DecimalField(max_digits=20, decimal_places=10, min_value=Decimal("0.0000000001"),
        label="Evidenced BDT per CAD rate")
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}), label="Statement reference and explanation")
    evidence_documents = forms.ModelMultipleChoiceField(queryset=FinancialDocument.objects.none(),
        help_text="Attach the statement through the existing evidence section, then select it here.")

    def __init__(self, *args, exception=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        from crm.services.financial_permissions import BANK_TRACKING_START, PROSPECTIVE_BANK_KEYS
        sides = accessible_financial_sides(user) if user else set()
        # Inactive prospective mappings can be proposed; this never activates them.
        self.fields["bank_account"].queryset = CashBankAccount.objects.filter(
            side__in=sides, side="CA", currency="CAD", kind="BANK",
            gl_account__system_key__in=PROSPECTIVE_BANK_KEYS,
            gl_account__account_type="ASSET",
        ).select_related("gl_account").order_by("gl_account__code")
        if exception and exception.side not in ("", "CA"):
            self.fields["bank_account"].queryset = CashBankAccount.objects.none()
        self.fields["offset_account"].queryset = FinancialAccount.objects.filter(
            is_active=True, account_type__in=("EQUITY", "LIABILITY"), system_key__isnull=False,
        ).exclude(system_key="").order_by("code")
        self.fields["evidence_documents"].queryset = FinancialDocument.objects.filter(
            content_type__app_label="crm", content_type__model="financialexceptionreview", object_id=exception.pk,
        ) if exception else FinancialDocument.objects.none()
        if not self.is_bound and exception is not None and "documents" in getattr(exception, "_prefetched_objects_cache", {}):
            field = self.fields["evidence_documents"]
            field.choices = [(document.pk, field.label_from_instance(document)) for document in exception._prefetched_objects_cache["documents"]]
        self.initial.setdefault("journal_date", BANK_TRACKING_START)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-select" if isinstance(field.widget, forms.Select) else "form-control")

    def clean(self):
        cleaned = super().clean()
        from crm.services.financial_permissions import BANK_TRACKING_START
        bank = cleaned.get("bank_account")
        amount = cleaned.get("statement_balance")
        offset = cleaned.get("offset_account")
        opening_date = cleaned.get("journal_date")
        if opening_date and opening_date < BANK_TRACKING_START:
            self.add_error("journal_date", "Prospective bank openings start on or after December 20, 2026.")
        if amount == 0:
            self.add_error("statement_balance", "A verified zero balance needs no journal. Record the statement in the existing evidence/reconciliation review.")
        if bank and amount and offset:
            cleaned.update(
                adjustment_type=FinancialAdjustmentRequest.TYPE_OPENING, side=bank.side, currency=bank.currency,
                native_amount=abs(amount), rate_to_cad=Decimal("1"), source_journal=None,
                debit_account=bank.gl_account if amount > 0 else offset,
                credit_account=offset if amount > 0 else bank.gl_account,
                before_values={"opening_balance": "unverified", "bank_account_id": bank.pk},
                after_values={"bank_opening_proposal": True, "bank_account_id": bank.pk,
                              "statement_balance": str(amount), "currency": bank.currency},
            )
        return cleaned


# One setup mode in the existing Financial Center; no separate accounting ledger.
OPENING_BALANCE_KINDS = (
    ('BANK_CASH', 'Bank, cash, mobile or clearing account'),
    ('RECEIVABLE', 'Outstanding customer invoice / balance'),
    ('PAYABLE', 'Outstanding supplier bill / balance'),
    ('SALARY', 'Outstanding employee salary / wages / overtime'),
    ('CUSTOMER_DEPOSIT', 'Customer deposit (not earned revenue)'),
    ('SUPPLIER_ADVANCE', 'Supplier advance'),
    ('OWNER_LOAN', 'Owner loan / shareholder advance'),
    ('OWNER_INVESTMENT', 'Owner investment'),
    ('INVENTORY', 'Inventory'), ('FIXED_ASSET', 'Fixed asset'),
    ('OTHER_ASSET', 'Other asset'), ('LIABILITY', 'Other liability'),
    ('EQUITY', 'Opening equity'),
    ('AR_CONTROL', 'Receivables control total — reconciliation only'),
    ('AP_CONTROL', 'Payables control total — reconciliation only'),
)


class OpeningBalanceSetupForm(forms.Form):
    balance_kind = forms.ChoiceField(choices=OPENING_BALANCE_KINDS)
    side = forms.ChoiceField(label='Country / entity', choices=(('CA', 'Canada'), ('BD', 'Bangladesh')))
    currency = forms.ChoiceField(choices=(('CAD', 'CAD'), ('USD', 'USD'), ('BDT', 'BDT')))
    closing_date = forms.DateField(label='Closing balance date', initial='2026-12-31', widget=forms.DateInput(attrs={'type': 'date'}))
    balance_status = forms.ChoiceField(label='Amount status', choices=(('MISSING', 'Missing — not yet provided'), ('AMOUNT', 'Amount provided'), ('ZERO', 'Confirmed zero — enter 0 explicitly')))
    native_amount = forms.DecimalField(label='Closing amount', max_digits=18, decimal_places=2, min_value=0, required=False)
    bank_account = forms.ModelChoiceField(queryset=CashBankAccount.objects.none(), required=False, label='Bank / cash instrument')
    balance_account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), required=False, label='Balance ledger account')
    balance_direction = forms.ChoiceField(required=False, choices=(('', 'Accountant must confirm'), ('DEBIT', 'Debit balance'), ('CREDIT', 'Credit balance')))
    offset_account = forms.ModelChoiceField(queryset=FinancialAccount.objects.none(), required=False, label='Accountant-confirmed offset (if a journal is required)')
    customer = forms.ModelChoiceField(queryset=Customer.objects.none(), required=False)
    invoice = forms.ModelChoiceField(queryset=Invoice.objects.none(), required=False, label='Existing customer invoice (if already recorded)')
    supplier = forms.ModelChoiceField(queryset=Supplier.objects.none(), required=False)
    supplier_bill = forms.ModelChoiceField(queryset=SupplierBill.objects.none(), required=False, label='Existing supplier bill (if already recorded)')
    employee_reference = forms.CharField(required=False, max_length=120, label='Employee / owner / asset reference')
    source_reference = forms.CharField(required=False, max_length=120, label='Original statement, invoice or bill reference')
    rate_to_cad = forms.DecimalField(label='Verified CAD per currency unit', required=False, max_digits=20, decimal_places=10, min_value=Decimal('0.0000000001'))
    rate_to_bdt = forms.DecimalField(label='Verified BDT per currency unit', required=False, max_digits=20, decimal_places=10, min_value=Decimal('0.0000000001'))
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 3}))
    reconciliation_notes = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 3}), help_text='Explain which existing invoices, bills, payments and journal balances are already included. Do not enter them twice.')
    supporting_document = forms.FileField(required=False, help_text='Optional for a draft. A closing statement, signed cash count or balance schedule is required for accountant verification; this need not be a receipt.')
    revision = forms.IntegerField(required=False, widget=forms.HiddenInput)
    draft_token = forms.UUIDField(widget=forms.HiddenInput)

    def __init__(self, *args, user=None, **kwargs):
        from crm.forms_finance_operations import _customers_for_sides
        from crm.services.financial_permissions import scope_invoices_for_user
        import uuid
        super().__init__(*args, **kwargs)
        sides = accessible_financial_sides(user)
        self.fields['side'].choices = [p for p in self.fields['side'].choices if p[0] in sides]
        accounts = FinancialAccount.objects.exclude(system_key__isnull=True).exclude(system_key='').order_by('code')
        self.fields['balance_account'].queryset = accounts.filter(account_type__in=('ASSET', 'LIABILITY', 'EQUITY'))
        self.fields['offset_account'].queryset = accounts.filter(is_active=True)
        self.fields['bank_account'].queryset = CashBankAccount.objects.filter(side__in=sides, gl_account__account_type='ASSET').select_related('gl_account').order_by('side', 'currency', 'name')
        self.fields['customer'].queryset = _customers_for_sides(sides).order_by('pk')
        self.fields['supplier'].queryset = Supplier.objects.filter(side__in=sides, is_active=True).order_by('name')
        self.fields['invoice'].queryset = scope_invoices_for_user(Invoice.objects.filter(is_archived=False).exclude(status='cancelled'), user).select_related('customer').order_by('invoice_number')
        self.fields['supplier_bill'].queryset = SupplierBill.objects.filter(side__in=sides).select_related('supplier').order_by('bill_number')
        self.fields['bank_account'].label_from_instance = lambda row: f'{row.name} / {row.side} / {row.currency} — {"active configuration" if row.is_active else "inactive; verification pending"}'
        self.fields['invoice'].label_from_instance = lambda row: f'{row.invoice_number} / {row.currency}'
        self.fields['supplier_bill'].label_from_instance = lambda row: f'{row.bill_number} / {row.currency}'
        for name in ('bank_account', 'balance_account', 'offset_account', 'customer', 'supplier', 'invoice', 'supplier_bill'):
            self.fields[name].widget.attrs.update({'class': 'form-select crm-searchable-select', 'data-search-placeholder': 'Search existing records'})
        if not self.is_bound:
            self.initial.setdefault('draft_token', uuid.uuid4())
            self.initial.setdefault('balance_status', 'MISSING')
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select' if isinstance(field.widget, forms.Select) else 'form-control')

    def clean(self):
        from datetime import date
        c = super().clean()
        if c.get('closing_date') != date(2026, 12, 31):
            self.add_error('closing_date', 'Use the verified closing balance as of December 31, 2026. Accounting starts January 1, 2027.')
        amount, status = c.get('native_amount'), c.get('balance_status')
        if status == 'MISSING' and amount is not None:
            self.add_error('native_amount', 'Select Amount provided or Confirmed zero; missing balances must stay blank.')
        if status == 'ZERO' and amount != Decimal('0'):
            self.add_error('native_amount', 'Enter 0 explicitly only when the source confirms a zero balance.')
        if status == 'AMOUNT' and (amount is None or amount <= 0):
            self.add_error('native_amount', 'Enter the positive source amount, or choose Confirmed zero.')
        bank, account = c.get('bank_account'), c.get('balance_account')
        if bank:
            if c.get('balance_kind') != 'BANK_CASH' or bank.side != c.get('side') or bank.currency != c.get('currency'):
                self.add_error('bank_account', 'The instrument must match this bank/cash balance, country and currency.')
            if account and account.pk != bank.gl_account_id:
                self.add_error('balance_account', 'Use the selected instrument’s existing ledger mapping.')
            c['balance_account'] = account = bank.gl_account
        kind = c.get('balance_kind')
        keys = {'RECEIVABLE': 'ACCOUNTS_RECEIVABLE', 'AR_CONTROL': 'ACCOUNTS_RECEIVABLE', 'PAYABLE': 'ACCOUNTS_PAYABLE', 'AP_CONTROL': 'ACCOUNTS_PAYABLE', 'CUSTOMER_DEPOSIT': 'CUSTOMER_DEPOSITS', 'SUPPLIER_ADVANCE': 'SUPPLIER_ADVANCES', 'SALARY': 'PAYROLL_PAYABLE', 'OWNER_LOAN': 'LOANS_PAYABLE', 'OWNER_INVESTMENT': 'OWNER_INVESTMENT', 'INVENTORY': 'INVENTORY'}
        if account and kind in keys and account.system_key != keys[kind]:
            self.add_error('balance_account', 'Select the existing corresponding control account.')
        types = {'BANK_CASH': ('ASSET',), 'SALARY': ('LIABILITY',), 'OWNER_LOAN': ('LIABILITY',), 'OWNER_INVESTMENT': ('EQUITY',), 'INVENTORY': ('ASSET',), 'FIXED_ASSET': ('ASSET',), 'OTHER_ASSET': ('ASSET',), 'LIABILITY': ('LIABILITY',), 'EQUITY': ('EQUITY',)}
        if account and kind in types and account.account_type not in types[kind]:
            self.add_error('balance_account', 'This account type does not match the balance kind.')
        if account and kind == 'FIXED_ASSET' and account.subtype != 'FIXED_ASSET':
            self.add_error('balance_account', 'Use an existing fixed-asset account for equipment, machinery or vehicles.')
        if account and c.get('offset_account') == account:
            self.add_error('offset_account', 'Balance and offset accounts must differ.')
        customer, supplier = c.get('customer'), c.get('supplier')
        if customer:
            from crm.forms_finance_operations import _customer_side
            if _customer_side(customer) and _customer_side(customer) != c.get('side'):
                self.add_error('customer', 'This customer belongs to the other country.')
        if customer and kind not in ('RECEIVABLE', 'CUSTOMER_DEPOSIT'):
            self.add_error('customer', 'Customer selection belongs to a customer balance or deposit.')
        if supplier and (supplier.side != c.get('side') or kind not in ('PAYABLE', 'SUPPLIER_ADVANCE')):
            self.add_error('supplier', 'Select a supplier from this country for a payable or supplier advance.')
        for name, party, party_field in (('invoice', customer, 'customer_id'), ('supplier_bill', supplier, 'supplier_id')):
            row = c.get(name)
            if row and (not party or getattr(row, party_field) != party.pk or row.currency != c.get('currency')):
                self.add_error(name, 'The existing document must match the selected party and currency.')
        if c.get('invoice'):
            from crm.services.payment_reconciliation import invoice_payment_side
            if invoice_payment_side(c['invoice']) != c.get('side'):
                self.add_error('invoice', 'The invoice must belong to this business country.')
        for code, field in (('CAD', 'rate_to_cad'), ('BDT', 'rate_to_bdt')):
            if c.get('currency') == code and c.get(field) is not None and c[field] != 1:
                self.add_error(field, 'The rate to the same currency must equal 1.')
        return c
