from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from crm.models import ExpenseCategory, FinancialAccount, CashBankAccount


class ChartOfAccountsError(ValueError):
    pass


@dataclass(frozen=True)
class AccountDefinition:
    code: str
    name: str
    account_type: str
    normal_balance: str
    system_key: str
    parent_key: str = ""
    subtype: str = ""
    control: bool = False
    manual: bool = True
    sensitive: bool = False


D = FinancialAccount.NORMAL_DEBIT
C = FinancialAccount.NORMAL_CREDIT
A = FinancialAccount.TYPE_ASSET
L = FinancialAccount.TYPE_LIABILITY
E = FinancialAccount.TYPE_EQUITY
R = FinancialAccount.TYPE_REVENUE
G = FinancialAccount.TYPE_COGS
O = FinancialAccount.TYPE_OPERATING_EXPENSE
OI = FinancialAccount.TYPE_OTHER_INCOME
OE = FinancialAccount.TYPE_OTHER_EXPENSE


ACCOUNT_DEFINITIONS = (
    AccountDefinition("1000", "Assets", A, D, "ASSETS", manual=False),
    AccountDefinition("1010", "Cash in Hand", A, D, "CASH_IN_HAND", "ASSETS", "CASH", control=True),
    AccountDefinition("1020", "Canadian Bank Accounts", A, D, "CANADIAN_BANK", "ASSETS", "BANK", control=True, sensitive=True),
    AccountDefinition("1030", "Bangladesh Bank Accounts", A, D, "BANGLADESH_BANK", "ASSETS", "BANK", control=True, sensitive=True),
    AccountDefinition("1040", "PayPal and Payment Accounts", A, D, "PAYMENT_ACCOUNTS", "ASSETS", "BANK", control=True, sensitive=True),
    AccountDefinition("1100", "Accounts Receivable", A, D, "ACCOUNTS_RECEIVABLE", "ASSETS", "RECEIVABLE", control=True, manual=False),
    AccountDefinition("1150", "Supplier Advances", A, D, "SUPPLIER_ADVANCES", "ASSETS", "SUPPLIER_CREDIT", control=True, manual=False),
    AccountDefinition("1200", "Inventory", A, D, "INVENTORY", "ASSETS", "INVENTORY", control=True),
    AccountDefinition("1300", "Prepaid Expenses", A, D, "PREPAID_EXPENSES", "ASSETS"),
    AccountDefinition("1350", "Foreign Exchange Clearing", A, D, "FX_CLEARING", "ASSETS", "CLEARING", control=True, manual=False),
    AccountDefinition("1400", "Equipment", A, D, "EQUIPMENT", "ASSETS", "FIXED_ASSET"),
    AccountDefinition("1410", "Machinery", A, D, "MACHINERY", "ASSETS", "FIXED_ASSET"),
    AccountDefinition("1420", "Vehicles", A, D, "VEHICLES", "ASSETS", "FIXED_ASSET"),
    AccountDefinition("1900", "Other Assets", A, D, "OTHER_ASSETS", "ASSETS"),
    AccountDefinition("2000", "Liabilities", L, C, "LIABILITIES", manual=False),
    AccountDefinition("2010", "Accounts Payable", L, C, "ACCOUNTS_PAYABLE", "LIABILITIES", "PAYABLE", control=True, manual=False),
    AccountDefinition("2020", "Customer Deposits", L, C, "CUSTOMER_DEPOSITS", "LIABILITIES", "CUSTOMER_CREDIT", control=True, manual=False),
    AccountDefinition("2030", "Taxes Payable", L, C, "TAXES_PAYABLE", "LIABILITIES", "TAX", control=True),
    AccountDefinition("2040", "Payroll Payable", L, C, "PAYROLL_PAYABLE", "LIABILITIES", "PAYROLL", control=True, sensitive=True),
    AccountDefinition("2050", "Loans Payable", L, C, "LOANS_PAYABLE", "LIABILITIES", "LOAN", control=True, sensitive=True),
    AccountDefinition("2060", "Accrued Expenses", L, C, "ACCRUED_EXPENSES", "LIABILITIES"),
    AccountDefinition("2900", "Other Liabilities", L, C, "OTHER_LIABILITIES", "LIABILITIES"),
    AccountDefinition("3000", "Equity", E, C, "EQUITY", manual=False, sensitive=True),
    AccountDefinition("3010", "Owner Investment", E, C, "OWNER_INVESTMENT", "EQUITY", sensitive=True),
    AccountDefinition("3020", "Owner Withdrawals", E, D, "OWNER_WITHDRAWALS", "EQUITY", sensitive=True),
    AccountDefinition("3030", "Retained Earnings", E, C, "RETAINED_EARNINGS", "EQUITY", manual=False, sensitive=True),
    AccountDefinition("3040", "Current Year Earnings", E, C, "CURRENT_YEAR_EARNINGS", "EQUITY", manual=False, sensitive=True),
    AccountDefinition("4000", "Revenue", R, C, "REVENUE", manual=False),
    AccountDefinition("4010", "Product Sales", R, C, "PRODUCT_SALES", "REVENUE", "OPERATING"),
    AccountDefinition("4020", "Sample Revenue", R, C, "SAMPLE_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4030", "Full Package Revenue", R, C, "FULL_PACKAGE_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4040", "FOB Revenue", R, C, "FOB_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4050", "Door to Door Revenue", R, C, "DOOR_TO_DOOR_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4060", "CMT or Sewing Revenue", R, C, "CMT_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4070", "Rework Revenue", R, C, "REWORK_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4080", "Shipping Revenue", R, C, "SHIPPING_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4090", "Other Revenue", R, C, "OTHER_REVENUE", "REVENUE", "OPERATING"),
    AccountDefinition("4900", "Other Income", OI, C, "OTHER_INCOME", subtype="NON_OPERATING"),
    AccountDefinition("4910", "Foreign Exchange Gain", OI, C, "FX_GAIN", subtype="FOREIGN_EXCHANGE"),
    AccountDefinition("5000", "Cost of Goods Sold", G, D, "COST_OF_GOODS_SOLD", manual=False),
    AccountDefinition("5010", "Fabric", G, D, "COGS_FABRIC", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5020", "Trims and Accessories", G, D, "COGS_TRIMS", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5030", "Cutting", G, D, "COGS_CUTTING", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5040", "Sewing", G, D, "COGS_SEWING", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5050", "Printing", G, D, "COGS_PRINTING", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5060", "Embroidery", G, D, "COGS_EMBROIDERY", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5070", "Washing", G, D, "COGS_WASHING", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5080", "Packing", G, D, "COGS_PACKING", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5090", "Production Labor", G, D, "COGS_PRODUCTION_LABOR", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5100", "Production Shipping", G, D, "COGS_PRODUCTION_SHIPPING", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5110", "Duty", G, D, "COGS_DUTY", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5120", "Factory Overhead Allocation", G, D, "COGS_FACTORY_OVERHEAD", "COST_OF_GOODS_SOLD"),
    AccountDefinition("5190", "Other Direct Cost", G, D, "COGS_OTHER_DIRECT", "COST_OF_GOODS_SOLD"),
    AccountDefinition("6000", "Operating Expenses", O, D, "OPERATING_EXPENSES", manual=False),
    AccountDefinition("6010", "Office Rent", O, D, "OFFICE_RENT", "OPERATING_EXPENSES"),
    AccountDefinition("6020", "Factory Rent", O, D, "FACTORY_RENT", "OPERATING_EXPENSES"),
    AccountDefinition("6030", "Canada Salaries", O, D, "CANADA_SALARIES", "OPERATING_EXPENSES", sensitive=True),
    AccountDefinition("6040", "Bangladesh Salaries", O, D, "BANGLADESH_SALARIES", "OPERATING_EXPENSES", sensitive=True),
    AccountDefinition("6050", "Bonuses", O, D, "BONUSES", "OPERATING_EXPENSES", sensitive=True),
    AccountDefinition("6060", "Overtime", O, D, "OVERTIME", "OPERATING_EXPENSES", sensitive=True),
    AccountDefinition("6070", "Payroll Taxes", O, D, "PAYROLL_TAXES", "OPERATING_EXPENSES", sensitive=True),
    AccountDefinition("6080", "Electricity", O, D, "ELECTRICITY", "OPERATING_EXPENSES"),
    AccountDefinition("6090", "Hydro", O, D, "HYDRO", "OPERATING_EXPENSES"),
    AccountDefinition("6100", "Water", O, D, "WATER", "OPERATING_EXPENSES"),
    AccountDefinition("6110", "Gas", O, D, "GAS", "OPERATING_EXPENSES"),
    AccountDefinition("6120", "Internet", O, D, "INTERNET", "OPERATING_EXPENSES"),
    AccountDefinition("6130", "Telephone", O, D, "TELEPHONE", "OPERATING_EXPENSES"),
    AccountDefinition("6140", "Software", O, D, "SOFTWARE", "OPERATING_EXPENSES"),
    AccountDefinition("6150", "Marketing", O, D, "MARKETING", "OPERATING_EXPENSES"),
    AccountDefinition("6160", "Travel", O, D, "TRAVEL", "OPERATING_EXPENSES"),
    AccountDefinition("6170", "Fuel", O, D, "FUEL", "OPERATING_EXPENSES"),
    AccountDefinition("6180", "Vehicle Expenses", O, D, "VEHICLE_EXPENSES", "OPERATING_EXPENSES"),
    AccountDefinition("6190", "Machine Maintenance", O, D, "MACHINE_MAINTENANCE", "OPERATING_EXPENSES"),
    AccountDefinition("6200", "Building Maintenance", O, D, "BUILDING_MAINTENANCE", "OPERATING_EXPENSES"),
    AccountDefinition("6210", "Repairs", O, D, "REPAIRS", "OPERATING_EXPENSES"),
    AccountDefinition("6220", "Cleaning", O, D, "CLEANING", "OPERATING_EXPENSES"),
    AccountDefinition("6230", "Security", O, D, "SECURITY", "OPERATING_EXPENSES"),
    AccountDefinition("6240", "Insurance", O, D, "INSURANCE", "OPERATING_EXPENSES"),
    AccountDefinition("6250", "Legal Fees", O, D, "LEGAL_FEES", "OPERATING_EXPENSES"),
    AccountDefinition("6260", "Accounting Fees", O, D, "ACCOUNTING_FEES", "OPERATING_EXPENSES"),
    AccountDefinition("6270", "Bank Fees", O, D, "BANK_FEES", "OPERATING_EXPENSES"),
    AccountDefinition("6280", "Office Supplies", O, D, "OFFICE_SUPPLIES", "OPERATING_EXPENSES"),
    AccountDefinition("6290", "Administrative Expenses", O, D, "ADMINISTRATIVE_EXPENSES", "OPERATING_EXPENSES"),
    AccountDefinition("6300", "Taxes", O, D, "TAX_EXPENSE", "OPERATING_EXPENSES"),
    AccountDefinition("6310", "Shipping and Duty Expense", O, D, "SHIPPING_DUTY_EXPENSE", "OPERATING_EXPENSES"),
    AccountDefinition("6320", "Professional Fees", O, D, "PROFESSIONAL_FEES", "OPERATING_EXPENSES"),
    AccountDefinition("6990", "Miscellaneous Expense", O, D, "MISCELLANEOUS_EXPENSE", "OPERATING_EXPENSES"),
    AccountDefinition("7000", "Interest Expense", OE, D, "INTEREST_EXPENSE", subtype="FINANCING"),
    AccountDefinition("7010", "Other Expense", OE, D, "OTHER_EXPENSE", subtype="NON_OPERATING"),
    AccountDefinition("7020", "Foreign Exchange Loss", OE, D, "FX_LOSS", subtype="FOREIGN_EXCHANGE"),
)


EXPENSE_CATEGORY_DEFINITIONS = (
    ("OFFICE_RENT", "Office rent", "", "OFFICE_RENT"),
    ("FACTORY_RENT", "Factory rent", "", "FACTORY_RENT"),
    ("SALARY_CA", "Salary", "Canada", "CANADA_SALARIES"),
    ("SALARY_BD", "Salary", "Bangladesh", "BANGLADESH_SALARIES"),
    ("WAGES", "Wages", "", "COGS_PRODUCTION_LABOR"),
    ("BONUS", "Bonus", "", "BONUSES"),
    ("OVERTIME", "Overtime", "", "OVERTIME"),
    ("ELECTRICITY", "Electricity", "", "ELECTRICITY"),
    ("HYDRO", "Hydro", "", "HYDRO"),
    ("WATER", "Water", "", "WATER"),
    ("GAS", "Gas", "", "GAS"),
    ("INTERNET", "Internet", "", "INTERNET"),
    ("PHONE", "Phone", "", "TELEPHONE"),
    ("SOFTWARE", "Software", "", "SOFTWARE"),
    ("CLEANING", "Cleaning", "", "CLEANING"),
    ("SECURITY", "Security", "", "SECURITY"),
    ("MAINTENANCE", "Maintenance", "", "BUILDING_MAINTENANCE"),
    ("REPAIRS", "Repairs", "", "REPAIRS"),
    ("MACHINE_SERVICE", "Machine service", "", "MACHINE_MAINTENANCE"),
    ("VEHICLE", "Vehicle expense", "", "VEHICLE_EXPENSES"),
    ("FUEL", "Fuel", "", "FUEL"),
    ("TRAVEL", "Travel", "", "TRAVEL"),
    ("MARKETING", "Marketing", "", "MARKETING"),
    ("PROFESSIONAL_FEES", "Professional fees", "", "PROFESSIONAL_FEES"),
    ("BANK_FEES", "Bank fees", "", "BANK_FEES"),
    ("INSURANCE", "Insurance", "", "INSURANCE"),
    ("OFFICE_SUPPLIES", "Office supplies", "", "OFFICE_SUPPLIES"),
    ("TAXES", "Taxes", "", "TAX_EXPENSE"),
    ("MISCELLANEOUS", "Miscellaneous", "", "MISCELLANEOUS_EXPENSE"),
)


def account_by_key(system_key: str) -> FinancialAccount:
    key = (system_key or "").upper().strip()
    if not key:
        raise ChartOfAccountsError("An account system key is required.")
    try:
        return FinancialAccount.objects.get(system_key=key, is_active=True)
    except FinancialAccount.DoesNotExist as exc:
        raise ChartOfAccountsError(f"Financial account '{key}' is not configured.") from exc


@transaction.atomic
def bootstrap_chart_of_accounts(*, actor, dry_run=False) -> dict:
    if not actor or not getattr(actor, "is_authenticated", False):
        raise ChartOfAccountsError("An authenticated actor is required.")

    created = 0
    updated = 0
    accounts = {row.system_key: row for row in FinancialAccount.objects.all() if row.system_key}
    for definition in ACCOUNT_DEFINITIONS:
        parent = accounts.get(definition.parent_key) if definition.parent_key else None
        defaults = {
            "code": definition.code,
            "name": definition.name,
            "account_type": definition.account_type,
            "normal_balance": definition.normal_balance,
            "parent": parent,
            "subtype": definition.subtype,
            "is_control_account": definition.control,
            "allow_manual_posting": definition.manual,
            "is_sensitive": definition.sensitive,
            "is_active": True,
            "modified_by": actor,
        }
        existing = accounts.get(definition.system_key)
        if existing:
            structural = ("code", "account_type", "normal_balance", "parent_id")
            proposed = {**defaults, "parent_id": parent.pk if parent else None}
            if existing.journal_lines.exists() and any(getattr(existing, field) != proposed[field] for field in structural):
                raise ChartOfAccountsError(
                    f"Account {definition.system_key} has ledger activity and its accounting structure cannot be changed."
                )
            changed = False
            for field, value in defaults.items():
                if getattr(existing, field) != value:
                    setattr(existing, field, value)
                    changed = True
            if changed:
                existing.save()
                updated += 1
            accounts[definition.system_key] = existing
            continue

        account = FinancialAccount(
            system_key=definition.system_key,
            created_by=actor,
            **defaults,
        )
        account.full_clean()
        account.save()
        accounts[definition.system_key] = account
        created += 1

    category_created = 0
    for code, name, subcategory, account_key in EXPENSE_CATEGORY_DEFINITIONS:
        category, was_created = ExpenseCategory.objects.get_or_create(
            code=code,
            defaults={
                "name": name,
                "subcategory": subcategory,
                "default_account": accounts[account_key],
                "is_production_cost": account_key.startswith("COGS_"),
                "is_active": True,
                "created_by": actor,
                "modified_by": actor,
            },
        )
        if not was_created:
            category.name = name
            category.subcategory = subcategory
            category.default_account = accounts[account_key]
            category.is_production_cost = account_key.startswith("COGS_")
            category.is_active = True
            category.modified_by = actor
            category.save()
        category_created += int(was_created)
        try:
            category.full_clean()
        except ValidationError as exc:
            raise ChartOfAccountsError(str(exc)) from exc

    result = {
        "accounts_created": created,
        "accounts_updated": updated,
        "categories_created": category_created,
        "account_total": len(ACCOUNT_DEFINITIONS),
        "category_total": len(EXPENSE_CATEGORY_DEFINITIONS),
    }
    if dry_run:
        transaction.set_rollback(True)
    return result


@transaction.atomic
def prepare_prospective_canadian_banks(*, actor, dry_run=True):
    """Add inactive configuration only; never rename, remap or seed balances."""
    from crm.models import CashBankAccount
    from crm.services.financial_permissions import has_final_finance_approval_authority
    from crm.services.financial_journal import _audit
    if not actor or not actor.is_active or not has_final_finance_approval_authority(actor):
        raise ChartOfAccountsError("Authorized Finance configuration actor required.")
    parent = FinancialAccount.objects.get(system_key="ASSETS", account_type="ASSET")
    created = 0
    for code, key, name in (("1021", "RBC_BANK", "RBC Royal Bank of Canada"),
                            ("1022", "SCOTIABANK_BANK", "Scotiabank")):
        account = FinancialAccount.objects.filter(system_key=key).first()
        if account:
            if (account.code, account.name, account.account_type, account.normal_balance,
                account.subtype, account.parent_id) != (code, name, "ASSET", "DEBIT", "BANK", parent.pk):
                raise ChartOfAccountsError(f"Existing {key} conflicts with the prospective proposal.")
            instrument = CashBankAccount.objects.filter(gl_account=account).first()
            if not instrument or (instrument.name, instrument.kind, instrument.side, instrument.currency) != (name, "BANK", "CA", "CAD"):
                raise ChartOfAccountsError(f"Existing {key} instrument needs manual review.")
            continue  # Never reset activation state or any existing data.
        if FinancialAccount.objects.filter(code=code).exists() or CashBankAccount.objects.filter(name__iexact=name).exists():
            raise ChartOfAccountsError(f"Code {code} or bank name already exists; stop for review.")
        account = FinancialAccount(code=code, system_key=key, name=name, account_type="ASSET",
            normal_balance="DEBIT", subtype="BANK", parent=parent, is_active=False,
            is_control_account=True, is_sensitive=True, created_by=actor, modified_by=actor,
            description="Prospective tracking from 2026-12-20. Opening balance unverified; no historical allocation.")
        account.full_clean(); account.save()
        instrument = CashBankAccount(name=name, kind="BANK", side="CA", currency="CAD",
            gl_account=account, institution_name=name, masked_reference="", is_active=False,
            created_by=actor, modified_by=actor, change_reason="CEO prospective bank tracking; activation pending verification.")
        instrument.full_clean(); instrument.save()
        for record in (account, instrument):
            _audit(record, "CREATED", actor, reason="Inactive prospective bank configuration; no opening balance.",
                   after={"code": code, "system_key": key, "is_active": False}, source_reference="CEO-STEP2C-20261220")
        created += 1
    if dry_run:
        transaction.set_rollback(True)
    return {"banks_created": created, "active_banks_created": 0, "opening_entries_created": 0}


@transaction.atomic
def prepare_intercompany_advance_accounts(*, actor, dry_run=True):
    """Prepare inactive due-from/due-to accounts; final accounting approval is separate."""
    from crm.services.financial_permissions import has_final_finance_approval_authority
    from crm.services.financial_journal import _audit
    if not actor or not actor.is_active or not has_final_finance_approval_authority(actor):
        raise ChartOfAccountsError("Authorized Finance configuration actor required.")
    created = 0
    for code, key, name, kind, balance, parent_key in (
        ("1160", "DUE_FROM_BANGLADESH", "Advance due from Bangladesh entity", "ASSET", "DEBIT", "ASSETS"),
        ("2070", "DUE_TO_CANADA", "Advance due to Canadian entity", "LIABILITY", "CREDIT", "LIABILITIES"),
    ):
        parent = FinancialAccount.objects.get(system_key=parent_key, account_type=kind)
        existing = FinancialAccount.objects.filter(system_key=key).first()
        if existing:
            if (existing.code, existing.account_type, existing.normal_balance, existing.parent_id) != (code, kind, balance, parent.pk):
                raise ChartOfAccountsError(f"Existing {key} conflicts with the proposal.")
            continue
        if FinancialAccount.objects.filter(code=code).exists():
            raise ChartOfAccountsError(f"Code {code} is already occupied; do not replace it.")
        account = FinancialAccount(code=code, system_key=key, name=name, account_type=kind,
            normal_balance=balance, parent=parent, subtype="INTERCOMPANY", is_active=False,
            is_control_account=True, allow_manual_posting=False, created_by=actor, modified_by=actor,
            description="Prospective intercompany advances only; final accounting confirmation pending.")
        account.full_clean(); account.save()
        _audit(account, "CREATED", actor, reason=account.description,
               after={"code":code, "system_key":key, "is_active":False}, source_reference="CEO-STEP2C-20261220")
        created += 1
    if dry_run:
        transaction.set_rollback(True)
    return {"accounts_created":created, "active_accounts_created":0, "opening_entries_created":0}


# Separate instruments / native currencies. These are inactive configuration only.
STEP9_INSTRUMENTS = (
    ('1021', 'RBC_BANK', 'RBC Royal Bank of Canada', 'BANK', 'CA', 'CAD'),
    ('1022', 'SCOTIABANK_BANK', 'Scotiabank', 'BANK', 'CA', 'CAD'),
    ('1023', 'WISE_USD', 'Wise', 'BANK', 'CA', 'USD'),
    ('1010', 'CASH_IN_HAND', 'Canada Cash', 'CASH', 'CA', 'CAD'),
    ('1040', 'PAYMENT_ACCOUNTS', 'PayPal Clearing', 'PAYPAL', 'CA', 'CAD'),
    ('1041', 'PAYPAL_USD', 'PayPal Clearing', 'PAYPAL', 'CA', 'USD'),
    ('1030', 'BANGLADESH_BANK', 'Bangladesh Bank — name to confirm', 'BANK', 'BD', 'BDT'),
    ('1011', 'FACTORY_CASH', 'Factory Cash', 'CASH', 'BD', 'BDT'),
    ('1031', 'BKASH_BDT', 'bKash', 'MOBILE', 'BD', 'BDT'),
    ('1032', 'NAGAD_BDT', 'Nagad', 'MOBILE', 'BD', 'BDT'),
    ('1050', 'REMITTANCE_BDT', 'Remittance Clearing', 'OTHER', 'BD', 'BDT'),
    ('1051', 'REMITTANCE_CAD', 'Remittance Clearing', 'OTHER', 'BD', 'CAD'),
    ('1052', 'REMITTANCE_USD', 'Remittance Clearing', 'OTHER', 'BD', 'USD'),
)
STEP9_INSTRUMENT_KEYS = tuple(row[1] for row in STEP9_INSTRUMENTS)
STEP9_CATEGORY_ADDITIONS = (
    ('SHIPPING', 'Shipping', 'SHIPPING_DUTY_EXPENSE', False),
    ('FABRIC', 'Raw materials — fabric', 'COGS_FABRIC', True),
    ('TRIMS', 'Accessories and trims', 'COGS_TRIMS', True),
    ('PRODUCTION_OTHER', 'Other production costs', 'COGS_OTHER_DIRECT', True),
    ('SAMPLE_DEVELOPMENT', 'Sample development', 'COGS_OTHER_DIRECT', True),
    ('OUTSOURCING', 'Outsourcing', 'COGS_OTHER_DIRECT', True),
    ('PRINTING', 'Printing', 'COGS_PRINTING', True),
    ('EMBROIDERY', 'Embroidery', 'COGS_EMBROIDERY', True),
    ('PACKAGING', 'Packaging', 'COGS_PACKING', True),
    ('FOOD_ALLOWANCES', 'Food and allowances', 'MISCELLANEOUS_EXPENSE', False),
)


@transaction.atomic
def prepare_step9_financial_setup(*, actor, dry_run=True):
    """Add only absent approved setup. Never reactivate/remap an existing record."""
    from crm.services.financial_permissions import has_final_finance_approval_authority
    from crm.services.financial_journal import _audit
    if not actor or not actor.is_active or not has_final_finance_approval_authority(actor):
        raise ChartOfAccountsError('Existing CEO setup authority required.')
    prepare_prospective_canadian_banks(actor=actor, dry_run=False)
    accounts = {r.system_key:r for r in FinancialAccount.objects.select_for_update().all()}
    parent = accounts['ASSETS']
    added_accounts = added_instruments = added_categories = 0
    for code,key,name,kind,side,currency in STEP9_INSTRUMENTS:
        account = accounts.get(key)
        if account:
            if (account.code, account.account_type, account.normal_balance) != (code, 'ASSET', 'DEBIT'):
                raise ChartOfAccountsError(f'{key} mapping differs from the approved existing asset structure; review required.')
        else:
            if FinancialAccount.objects.filter(code=code).exists():
                raise ChartOfAccountsError(f'Account number {code} is already used; no overwrite is permitted.')
            account = FinancialAccount.objects.create(code=code, system_key=key, name=f'{name} ({side} {currency})',
                account_type='ASSET', normal_balance='DEBIT', subtype='CASH' if kind == 'CASH' else 'BANK',
                parent=parent, is_control_account=True, is_sensitive=True, is_active=False,
                allow_manual_posting=False, created_by=actor, modified_by=actor,
                description='January 1, 2027 setup. Opening balance and activation unverified; no historical reallocation.')
            accounts[key] = account; added_accounts += 1
            _audit(account, 'CREATED', actor, reason=account.description, after={'is_active':False}, source_reference='CEO-STEP9-SETUP')
        instrument = CashBankAccount.objects.filter(gl_account=account).first()
        if instrument:
            if (instrument.kind, instrument.side, instrument.currency) != (kind, side, currency):
                raise ChartOfAccountsError(f'{key} already has a different instrument. Do not create a duplicate.')
            continue
        if CashBankAccount.objects.filter(name__iexact=name, side=side, currency=currency).exists():
            raise ChartOfAccountsError(f'{name} already exists under another mapping; confirm it first.')
        if account.journal_lines.exists():
            raise ChartOfAccountsError(f'{key} has existing ledger history without a verified instrument; manual reconciliation required.')
        instrument = CashBankAccount.objects.create(name=name, kind=kind, side=side, currency=currency,
            gl_account=account, institution_name='', masked_reference='', is_active=False,
            created_by=actor, modified_by=actor, change_reason='Prepared only; verify actual institution, statement, opening and mapping before separate activation.')
        _audit(instrument, 'CREATED', actor, reason=instrument.change_reason,
            after={'key':key, 'currency':currency, 'is_active':False}, source_reference='CEO-STEP9-SETUP')
        added_instruments += 1
    for code,name,key,direct in STEP9_CATEGORY_ADDITIONS:
        account = accounts[key]
        existing = ExpenseCategory.objects.filter(Q(code=code) | Q(name__iexact=name)).first()
        if existing:
            if existing.default_account_id != account.pk or existing.is_production_cost != direct:
                raise ChartOfAccountsError(f'Category {name} has a different existing mapping; review required.')
            continue
        category = ExpenseCategory.objects.create(code=code, name=name, default_account=account,
            is_production_cost=direct, created_by=actor, modified_by=actor)
        _audit(category, 'CREATED', actor, reason='Approved Step 9 category using existing ledger account.',
            after={'account':key, 'direct_production':direct}, source_reference='CEO-STEP9-SETUP')
        added_categories += 1
    if dry_run: transaction.set_rollback(True)
    return {'ledger_accounts_added':added_accounts, 'inactive_instruments_added':added_instruments,
            'categories_added':added_categories, 'existing_records_remapped':0,
            'accounts_activated':0, 'opening_journals':0, 'start_date':'2027-01-01'}


@transaction.atomic
def prepare_2027_readiness(*, actor, dry_run=True):
    """Idempotent preparation in existing models; no balances, activation or posting."""
    from calendar import monthrange, month_name
    from datetime import date
    from uuid import uuid5, NAMESPACE_URL
    from crm.models import FinancialPeriod, FinancialAdjustmentRequest
    from crm.services.financial_adjustments import opening_checklist, save_opening_setup
    from crm.services.financial_journal import _audit
    from crm.services.financial_permissions import accessible_financial_sides, has_final_finance_approval_authority
    if not actor or not actor.is_active or not has_final_finance_approval_authority(actor) or set(accessible_financial_sides(actor)) != {'CA', 'BD'}:
        raise ChartOfAccountsError('Existing CEO authority for both countries is required.')
    result = prepare_step9_financial_setup(actor=actor, dry_run=False)
    # Lock the established chart to serialize this rare setup operation. Never reopen periods.
    list(FinancialAccount.objects.select_for_update().values_list('pk', flat=True))
    periods = list(FinancialPeriod.objects.select_for_update().filter(
        start_date__lte=date(2027,12,31), end_date__gte=date(2027,1,1)))
    added_periods = 0
    for side, country in (('CA', 'Canada'), ('BD', 'Bangladesh')):
        for month in range(1,13):
            start, end = date(2027,month,1), date(2027,month,monthrange(2027,month)[1])
            overlapping = [p for p in periods if p.side in ('',side) and p.start_date <= end and p.end_date >= start]
            if overlapping:
                if len(overlapping) != 1 or (overlapping[0].start_date, overlapping[0].end_date, overlapping[0].side) != (start,end,side):
                    raise ChartOfAccountsError(f'{country} {month_name[month]} 2027 overlaps existing periods; no period was changed.')
                continue
            period = FinancialPeriod(name=f'{month_name[month]} 2027 — {country}', start_date=start, end_date=end,
                side=side, state=FinancialPeriod.STATE_OPEN, created_by=actor, modified_by=actor)
            period.full_clean(); period.save(); added_periods += 1
            _audit(period, 'CREATED', actor, reason='Approved 2027 calendar preparation; restricted accounting remains disabled.',
                source_reference='CEO-2027-READINESS', after={'start_date':str(start),'end_date':str(end),'side':side})
    banks = list(CashBankAccount.objects.select_related('gl_account'))
    checklist = opening_checklist(actor, banks)
    added_drafts = 0
    for row in checklist['rows']:
        if row['records'] or row['not_applicable']:
            continue
        token = uuid5(NAMESPACE_URL, f'iconic:opening-readiness:2027:{row["side"]}:{row["key"]}')
        # A rejected or subsequently edited preparation must not be silently recreated.
        if FinancialAdjustmentRequest.objects.filter(request_id='OPEN9-'+token.hex).exists():
            continue
        save_opening_setup(actor=actor, data=dict(balance_kind=row['kind'], side=row['side'], currency=row['currency'],
            closing_date='2026-12-31', balance_status='MISSING', draft_token=str(token), bank_account=row['bank_id'] or '',
            notes=f'2027 readiness: {row["title"]}. Amount and source evidence not provided. Complete this draft from verified closing records; reconcile existing transactions first.'))
        added_drafts += 1
    result.update(periods_added=added_periods, missing_amount_drafts_added=added_drafts,
                  historical_values_changed=0, journals_created=0, activation='DISABLED')
    if dry_run:
        transaction.set_rollback(True)
    return result
