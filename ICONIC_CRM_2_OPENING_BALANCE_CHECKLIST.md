# Iconic CRM — final opening balance checklist

Accounting starts **January 1, 2027**. Supply verified closing balances as of **December 31, 2026**. Preparation, accountant verification and CEO approval do **not** activate accounts or post balances. Final activation requires a separate written CEO decision after reconciliation. No automatic January 1 activation is scheduled.

Use **Financial Center → Opening Balance Setup**. Choose country, native currency and balance kind. Select the existing account and related customer, supplier, invoice or bill where applicable. Enter a source reference and explanatory notes. Save incomplete information as **Missing**, a positive magnitude with an explicit debit/credit direction as **Amount provided**, or an explicitly entered `0` as **Confirmed zero**. Never substitute zero for an unknown balance.

## Canada

| Balance needed | Source / supporting evidence | Reconciliation needed |
|---|---|---|
| RBC CAD — GL1021 | December 31 statement; bank name and masked account identifier | Statement to bank ledger; outstanding deposits and payments listed separately |
| Scotiabank CAD — GL1022 | December 31 statement; masked identifier | Separate from RBC and all legacy accounts |
| Wise USD — proposed GL1023 | Wise closing statement and USD account confirmation | Native USD balance and evidenced conversion rates |
| PayPal CAD — proposed GL1040 | Currency-specific PayPal closing statement | Separate available, held and clearing amounts; do not also count settlement in RBC |
| PayPal USD — proposed GL1041 | Currency-specific PayPal closing statement | Separate USD balance; pending settlements and fees |
| Canada Cash CAD — proposed GL1010 | Signed December 31 cash count and custodian | Cash count against cashbook; exclude deposited/transferred cash |
| Customer receivables — GL1100 | One schedule per customer, original invoice, currency, due date and outstanding principal | Existing invoices, credits, deposits and verified payments; detailed total must match the proposed AR control |
| Supplier payables — GL2010 | Supplier statements and one schedule per bill, currency and due date | Existing bills, credits, advances and payments; detail must match proposed AP control |

## Bangladesh

| Balance needed | Source / supporting evidence | Reconciliation needed |
|---|---|---|
| Bangladesh Bank BDT — proposed GL1030 | Actual business bank name, masked identifier and closing statement | Confirm the legal owner and mapping; the placeholder does not identify a real bank |
| Factory Cash BDT — proposed GL1011 | Signed closing cash count and custodian | Exclude cash in transit and amounts already deposited |
| bKash BDT — proposed GL1031 | Confirm active business wallet, masked identifier and closing statement | Business transactions only; fees and settlements reconciled |
| Nagad BDT — proposed GL1032 | Confirm active business wallet, masked identifier and closing statement | Separate from bKash and factory cash |
| Remittance clearing BDT/CAD/USD — proposed GL1050/1051/1052 | Transfer-by-transfer provider statements | Funds in transit only; do not count again as received bank or cash balances |
| Local customer receivables — GL1100 | Customer/invoice/currency closing schedule | Reconcile existing customer records, deposits, credits and receipts to AR control |
| Supplier payables — GL2010 | Supplier/bill/currency closing schedule | Reconcile materials, wages subcontracted through suppliers, credits, advances and payments to AP control |

All proposed instruments remain **inactive**. Existing legacy bank records are preserved. Supply no passwords, access keys or full online banking credentials.

## Both legal entities — separate schedules by country and currency

- [ ] Outstanding employee salaries, wages and overtime: signed payroll register, employee reference, unpaid amount and period; GL2040. Do not duplicate supplier or cash expense entries.
- [ ] Customer deposits/credits: customer reference, original receipt, unearned amount and related invoice if any; GL2020. Deposits are liabilities until existing recognition rules apply.
- [ ] Supplier advances: supplier reference, payment evidence and unapplied balance; GL1150. Exclude amounts already allocated to bills.
- [ ] Owner loans: owner identity/reference, signed agreement, balance, interest terms and repayment schedule; proposed GL2050 subject to accountant confirmation.
- [ ] Owner investments: contribution records and ownership documentation; GL3010. Distinguish loans, equity and withdrawals.
- [ ] Inventory: dated stock count, quantities, approved valuation and ownership; GL1200. Exclude stock already expensed or held for others.
- [ ] Fixed assets: asset register, acquisition documents, location, cost, accumulated depreciation and remaining carrying value; existing equipment/machinery/vehicle accounts. Accountant confirms asset-versus-expense treatment and any missing depreciation mapping.
- [ ] Other assets/prepayments: itemized schedule and evidence, approved ledger account and debit/credit direction.
- [ ] Other liabilities: tax, accrued expenses, loans and other obligations with source documents, due dates and approved ledger accounts.
- [ ] Opening equity/retained earnings: accountant-approved closing trial balance and proposed offset. Do not enter an unexplained balancing plug.
- [ ] Existing historical balances: identify every invoice, payment, bill, legacy record or journal already included. Prepare a separately approved correction proposal for historical errors; do not rewrite them.
- [ ] AR/AP control schedules: one proposed GL control total per country/currency, reconciled to detailed customer/supplier balances. These comparison rows are not additional opening postings.
- [ ] Verified CAD-per-unit and BDT-per-unit closing rates, date and evidence wherever required. Native currencies must remain separate; rate to the same currency is 1.

## Canada → Bangladesh funding

For each Taptap Send, Wise, bank or other documented transfer provide the date, sending account, amount/currency, method, original reference, purpose, provider quote, actual rate, separate fee/currency, expected receipt, actual receipt/currency, receiving account and Pending/Received/Cancelled status. Attach evidence when available; draft receipts are optional. Confirm receipt only against actual evidence. Explain any difference. Cancellation does not reverse money already sent.

- [ ] Identify funds still in transit at closing and confirm which entity owns them.
- [ ] Accountant confirms intercompany advance/loan treatment for the separately registered Canadian and Bangladesh businesses, due-from/due-to accounts, exchange differences, fee allocation and consolidation eliminations if applicable.
- [ ] Reconcile both entities' schedules without treating funding as local sales, production costs or consolidated revenue.
- [ ] Review known historical funding classification issues separately; no historical journal correction is included in setup.

## Final review sequence

1. Finance/CEO saves drafts; amounts stay unknown until supplied. Correct a draft with an audit trail before review.
2. Attach a closing statement, signed cash count or balance schedule. Drafts can be saved without a receipt; verification requires appropriate source evidence, which need not be a receipt.
3. Review the proposed debit/credit, currency, country, source identity, existing GL activity and AR/AP reconciliation. Reconcile existing subledgers before determining any net opening entry.
4. A different authorized Finance/accountant user verifies the final closing evidence **on or after January 1, 2027**. CEO approval does not replace this step. Verified inputs become read only.
5. CEO approves preparation; approval of the CEO's own draft requires explicit self-confirmation. Reject and replace incorrect reviewed records; preserve the original audit trail.
6. Accountant signs off account identities, closing trial balance, reconciliation, rate evidence, period status and proposed accounting treatment.
7. CEO separately approves the exact activation plan in writing. Until then: no bank activation, opening posting, historical correction, international posting or intercompany activation.

No Excel import, estimated balances, automatic historical reclassification or database restoration is required.
