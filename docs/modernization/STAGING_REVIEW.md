# Step 10C.1 staging review and release controls

## Review environment

Production deployment is not authorized. Accounting activation is not part of this release.

The working preview is http://127.0.0.1:8174/__step10c1/preview on the development computer. It uses an isolated synthetic database, isolated media and loopback-only server. CEO, Sales, Finance, Production Manager and Restricted Third Party shortcuts create synthetic local sessions; none of these shortcuts is application code or included in this release. Outgoing email is held in memory, the queue broker is in memory, and no external AI key is configured.

Preview artifacts: `artifacts/crm2-step10c1-evidence-20261225` in the main workspace. Restart the local preview if needed with the existing Python environment:

```sh
/Users/hossain/iconic_portal/venv/bin/python /Users/hossain/iconic_portal/artifacts/crm2-step10c1-evidence-20261225/serve_staging.py
```

Do not expose this synthetic login server publicly. A remotely accessible staging host has not been provisioned. The nine full-page theme designs and additional screenshots are linked from the preview.

## Scope and reuse

| Area | Implementation |
|---|---|
| Themes | Luxury horizontal executive navigation and dark gold composition; Corporate navy sidebar and structured white cards; Professional white horizontal navigation, rounded cards and daily priorities. Existing theme preference and three workspace views remain authoritative. |
| Sales | Existing paginated lead results in list, cards and stage board. Country, employee, status, overdue and unread cues reuse records. Drag/drop and accessible stage selection open the existing edit/confirmation workflow; they do not write status automatically. |
| My Work | Existing tasks, completed work, assigned customers, follow-ups, calendar, notifications and KPI links on Daily Operations. No second task system. |
| Collaboration | Existing Chatter on lead, opportunity, customer, quotation/quick quotation and production. Notes, replies, pins, employee mentions, notification history and read controls reuse existing models and inbox. |
| Documents | Chatter, lead attachments, opportunity files/documents, production attachments, product references and linked invoice/financial-operation evidence are indexed without copying files. Finance evidence uses its existing guarded download endpoint. Legacy files without a reliable relationship are not guessed or reclassified. |
| Customer journey | Recorded customer events/notes, communications, lead and opportunity creation, quotations, production stages, invoices/payments and shipping events are scoped independently. Missing events and timestamps are not manufactured. |
| Management | Existing KPIs and financial service; bounded daily briefing; configurable proposed health weights. Unsupported health dimensions prevent an overall score. |
| Finance | On-demand country/currency analysis, trends, recorded customer contribution, transaction history, configurable review thresholds, daily checklist, 30/60/90-day scenarios and existing report library. No duplicate ledger or posting service. |
| Factory | Existing Bangladesh cost, payroll, supplier, funding and production reporting. The editable factory daily amount is a planning assumption; it is not a journal expense. Utilization remains unavailable without verified capacity/attendance. |

## Data and calculation boundaries

- Financial reporting uses existing native-currency posted journals and canonical funding exclusions. Canada funding is not Bangladesh sales or direct production cost. No accounting formula, invoice calculation, rate conversion or existing production transition changed.
- Forecast receipts are outstanding dated invoices multiplied by a configurable collection assumption. Obligations are approved unpaid supplier bills due within each horizon, including overdue amounts. Undated and country-unassigned items are explicitly excluded from timing/country scenarios.
- Planned closing cash = planning cash + expected receipts − supplier obligations − factory estimate − additional payroll. Cash and payroll assumptions must be supplied and the non-overlap review confirmed before a cash, runway or funding-gap result appears. Explicit zero remains zero; blank remains missing.
- Runway uses daily factory plus additional payroll burn. Break-even uses fixed cost / contribution margin. Neither is a guaranteed outcome or an accounting entry. No cross-currency total is produced.
- Customer contribution is recorded attributed revenue less attributed costs. It is not verified full customer profitability when attribution or overhead is incomplete. No overhead allocation is introduced.
- Overall business health is a proposal, not a published score. Weights and a proposed threshold are configurable; missing feedback/financial/operational inputs are not replaced by zero or silently removed from the denominator.
- Low-cash alerts are unevaluated without verified cash. Supplier windows and unusual-expense review thresholds are configurable. Alerts are record-derived, not automatically sent or duplicated into a new notification system.
- Existing report exports remain where already supported. This release does not claim every report has both PDF and spreadsheet export, nor label incomplete reports as final consolidated statements.

## Additive database changes

Migrations `0206_collaboration_and_workspace_preferences` and `0207_finance_document_country_scope` extend only existing tables:

- LeadComment: nullable customer, quotation, quick_quotation and reply_to relationships; document_category; nullable unique submission_token; financial_side.
- UserDashboardPreference: workspace_state JSON for personal checklist selections.

The three new non-null fields also have database-level defaults (`other`, empty country, and empty preference object), allowing the previous release to insert notes and user preferences after a code rollback. This compatibility correction was made during the approved deployment preflight; it changes no visual design or accounting behavior.

No financial schema or historical data migration. Existing records are not rewritten into a new communication system. Defaults leave old notes unclassified rather than inventing financial country mappings. Daily selection summaries retain 90 days; existing SystemActivityLog keeps the activity history.

The migrations were applied and reversed only on disposable staging recovery copies. All 207 original tables' original columns/rows compared unchanged, foreign keys remained valid and SQLite integrity was OK. Reversing these migrations after users create new metadata would lose that metadata; production rollback must therefore normally retain the additive columns.

## Permissions and safety

All fragments recheck existing server permissions and record assignments. Financial notes and replies retain country/confidentiality scope. Notification reads recheck current record access after reassignment. Internal attachment downloads require authentication and permitted source records. Existing role grants are not edited. Restricted third-party users keep their original assigned-production workflow; they do not receive the new cross-module panels.

The synthetic Production Manager inherited existing Finance/Accounts grants from the prior training fixture. Those grants were preserved; isolated unit archetypes also verify a production-only role. A role label alone is not treated as an authorization decision.

No email sync, outbox, auto reply, WhatsApp, marketing, deployment script, systemd, nginx or dependency file is changed. No external service or background process is added. Production stays independent of payment.

## Bounded loading

Initial pages do not load the new detailed panels. The shared loader coalesces simultaneous GETs, reuses loaded panels, shows loading/failure states and invalidates related cached fragments after a successful write. Notes/library/journey use pages of 20; transactions use pages of 30; briefings and recent work are bounded. Financial aggregation uses grouped SQL. Tests cover many distinct actors, missing profiles and invoice record growth.

## Visual acceptance checklist

1. Open the preview and compare all nine required screenshots at 1440 × 1000 and 100% zoom.
2. Open each theme in the working CEO, Daily Operations and Classic views.
3. Review expanded analysis, collaboration, customer library/journey, My Work and factory/forecast examples.
4. Review desktop, tablet and mobile. Confirm menus, table scroll containers and permitted actions remain usable.
5. Review unavailable/incomplete financial states and planning assumptions.
6. CEO records explicit visual acceptance. Technical test success is not a substitute for this decision.

## Recovery and eventual deployment

Verified production baseline: `b32f649c74b00ec70c512524ca8df7eb831831b7` at `/home/ec2-user/iconic_portal`, branch `codex/final-crm-integration`, service `gunicorn.service`. These are observations, not permission to deploy.

Fresh server-local preparation checkpoint: `/home/ec2-user/iconic_portal/backups/crm2-step10c1-preparation-20261226T003647Z`. It contains a current compressed SQLite recovery image and exact code archive; verified immutable media and unchanged server configuration are referenced from the prior retained checkpoint. Recovery was byte-identical in memory; no production database was exported, replaced or restored. All 16 posted/reversed journals balanced. Existing backups were retained and approximately 39.78 GiB remained free.

After visual acceptance and separate exact-commit production approval, reconfirm host/branch/version, show the reviewed commands, create a new current recovery checkpoint, rerun release checks against a secure server-local current snapshot, review the two additive migrations and deploy only the approved release. No current business data may be replaced by fixtures. Restart only the confirmed application service if deployment requires it.

If a mandatory live check fails, revert application code and static assets to the recorded baseline, retain additive database columns, and preserve all new business transactions. Do not restore the live database or reverse migrations that would discard new metadata without separate explicit approval.

## Deployment preflight refinements

Customer Journey reuses the existing request-local permission loader to join employee profile and department data; production-snapshot Finance/Manager cold requests fell from 9 to 7 queries without permission changes. Two legacy light-theme surfaces were corrected for populated-history and empty-costing contrast.

During live acceptance, a temporary `.modernization-release-hold` file blocks writes only to the new collaboration endpoint. Existing workflows keep operating. The deployment removes the hold only after every live gate passes. This prevents new confidential/customer-linked threads from being created during the automatic rollback window. After normal use begins, a later rollback must first check for new collaboration metadata and retain its security guards; blindly restoring an old model that cannot understand confidential threads is not safe. No financial activation is performed.
