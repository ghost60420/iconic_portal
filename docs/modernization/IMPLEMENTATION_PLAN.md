# Step 10C.1 — protected staging implementation

Baseline: b32f649c74b00ec70c512524ca8df7eb831831b7. Production verified active with clean tracked files. Production deployment is NOT approved. Accounting remains disabled.

Business problem: daily work is scattered across existing screens, themes share too much composition, and related notes/documents are hard to follow. All departments benefit from reusable navigation, permission-scoped summaries and record-linked collaboration. Extend current widgets/templates/services before new pages; no parallel ledger, chatter store, notification store or task system.

## Ordered internal phases
1. Audit/recovery: reuse exact-baseline Step 10C tests, before screenshots and verified server-local backup. Copy synthetic training fixtures into a distinct loopback staging database. No production database export.
2. Shared visual foundation: horizontal executive Luxury, structured Corporate sidebar, spacious Professional daily presentation; same authorized navigation and preference storage. Nine real full-page screenshot deliverables.
3. Sales/My Work: presentations of the existing paginated lead result; existing transitions and tasks; personal scoped panels on Daily Operations.
4. Collaboration: extend existing LeadComment with nullable reply/customer/quotation references and document category; existing mentions/notifications; fix production assignment scoping; bounded on-demand panel and protected download. Existing files stay in place. No historical migration.
5. Analysis/planning: on-demand sections on existing dashboard/Financial Center; native currencies, existing reports, explicit incomplete data; planning settings in CRMSetting, no journals. Daily checklist uses existing UserDashboardPreference and SystemActivityLog infrastructure.
6. Focused regression, five-role denials, bounded query tests, cold/warm measurements, all existing route inventory classification, financial holds and isolated journal tests.
7. Working local staging preview and nine screenshot visual acceptance gate. Never claim visual approval on behalf of the CEO.

## New endpoint justification
Embedded collaboration/analysis fragment handlers are justified by bounded loading and centralized server-side access checks. They are not duplicate business pages. Existing main dashboard, Financial Center, lead and customer pages remain the entry locations. Existing protected media/notification/review routes remain authoritative.

## Risks / controls
- Collaboration permissions: production chatter previously returned unrestricted orders; reuse scope_production_orders, deny restricted-user global/customer/finance context; verify every file and parent reply.
- Additive migrations: nullable references preserve old notes and attachments. Only apply to isolated staging; document reverse migration constraints before production approval.
- Financial completeness: no score, cash runway or profit claim without required data. Canada funding excluded by existing reporting service; planning BDT 10,000/day is explicitly an estimate, never an expense.
- Query growth: no detail/chart/document eager loading on initial requests. Paginate and cap all fragments; coalesce browser requests.
- Dirty main workspace: isolated codex/crm2-step10c1-modernization worktree; unrelated changes excluded.

## Recovery / rollback plan
A fresh preparation checkpoint was verified at /home/ec2-user/iconic_portal/backups/crm2-step10c1-preparation-20261226T003647Z, with byte-identical database recovery, 1102 code files and 676 reused media files verified. The baseline Step 10C checkpoint is server-local at /home/ec2-user/iconic_portal/backups/crm2-step10c-20261225T214501Z; recovery was byte-identical across 207 business tables with 676 media files verified. Preserve it and existing backups. Staging has its own pre-change database copy and source checkpoint. Before any future approved production deployment, create a fresh checkpoint, verify migration compatibility and rehearse code/static rollback. Never overwrite live business records or restore production database without separate authorization. No production restart or AWS resource modification is needed for this project.

## Subsequent Step 10C.2 requirements

The plan above records the original Step 10C.1 staging scope. The CEO's December 26, 2026 additions for Step 10C.2, sections 12–16, are recorded in [Production reference requirements](STEP_10C2_REQUIREMENTS.md). They cover the searchable multi-select reference types, independent notes/custom types, reuse of authorized customer files, customer-approved references, per-file instructions, compact thumbnails and preservation/security tests. Include them in Step 10C.2 visual review and deployment approval; recording these requirements does not implement or deploy them.
