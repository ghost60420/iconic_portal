# Step 10C.2 — production reference requirements addendum

Recorded December 26, 2026 from the CEO's additional instruction. Requirements 12–16 are accepted into the Step 10C.2 scope. Status: implemented and verified locally; CEO visual acceptance and production deployment approval remain pending. This document does not authorize production deployment.

This is an addendum to the existing modernization project, not a new CRM module or document platform. An earlier Step 10C.2 specification containing items 1–11 was not present in the inspected workspace; those requirements are neither reconstructed nor replaced here.

Last verified live release: `4f9796cd65bf6da0f804ce3414adb45f841804f3`. Production remains unchanged. The later local implementation below extends only the approved reference workflow.

## 12. Production Reference Image Style

Replace the manual **Reference Image Style** input in the existing production workflow with a searchable dropdown that supports multiple selections.

Standard options, using these labels:

- Design Mockup
- Reference Pictures
- Tech Pack
- Approved Sample
- Fabric Reference
- Color Reference
- Measurement Chart
- Print Reference
- Embroidery Reference
- Accessories Reference
- Label and Packaging
- Previous Production
- Other / Custom

Reference Pictures and Tech Pack must remain permanently available standard options. Selecting one must not remove the other. Multiple selections must survive validation errors, draft/edit cycles and reopening the saved record. Support keyboard operation and clearly visible selected options.

## 13. Custom Production Instructions

Provide a separate text field labeled **Reference Notes and Instructions**, available regardless of the selected reference types. Employees can enter custom information without selecting Other / Custom or uploading an attachment.

Selecting **Other / Custom** reveals a field for the employee's own reference type. Keep this custom type distinct from the general notes. Preserve entered notes and historical manual instructions when selections change; do not silently discard text when a conditional control is hidden.

Before replacing the input, confirm its actual form/model binding. Existing manually entered values must remain visible and unchanged. Do not silently convert legacy text into a new category, erase it or overwrite it during an unrelated production edit.

## 14. Reference File Management

Authorized employees must be able to:

- Attach multiple reference pictures using the existing image/attachment infrastructure.
- Upload tech packs and PDF documents through the existing document attachment workflow.
- Preview images and download permitted documents.
- Select existing reference files from the relevant customer's document library.
- Identify each reference's category.
- Identify references approved by the customer, using an explicit verified approval record/status rather than inferring approval from a filename, upload or reference-type selection.
- Add instructions to individual references separately from overall production notes.

Reuse existing stored files and authorized source links when selecting customer documents; do not copy file content or require another upload. Repeated selections or repeated submissions must not create duplicate links/uploads. Deduplication must not reveal files belonging to unauthorized customers or orders.

Do not require an attachment for every selected reference type before saving. Reference Pictures and Tech Pack stay selectable even when their files will be supplied later. Removing a selected type or unlinking a reference must not silently delete the stored file or historical source relationship.

Retain existing file type, content, size and access validation. PDFs must use the document upload path; do not weaken image-only validation to accept PDFs as images. Preserve all current files, captions, source links and storage locations.

## 15. Production Page Layout

- Extend the reference section in the existing production page and existing form; do not create a parallel reference-management page.
- Use a compact, organized thumbnail list/grid with category, customer-approval status and short instructions where available.
- Use small image thumbnails instead of oversized image boxes. Clicking a thumbnail opens a larger authorized image preview with a clear close action.
- Represent PDF/tech-pack files with readable document controls, names and authorized download access.
- Keep the picker, general notes and per-file instructions visually distinct without duplicating information.
- Verify Iconic Luxury, Modern Corporate and Clean Professional on desktop, tablet and mobile. Maintain readable labels, keyboard focus, accessible controls and no document-level horizontal overflow.

## 16. Data Protection and Verification

Preserve existing reference images, attachments, manually entered instructions and historical production references. No automatic historical rewriting, reassignment, deletion or speculative categorization is authorized.

Preserve existing employee permissions. In particular, Tarango/restricted third-party users remain limited to their assigned production orders and already permitted actions. Enforce authorization on the server for file selection, upload, reference edits, image preview and every document download. Customer-library reuse must not expose customer, financial or unrelated-order information to restricted users.

Preserve production transitions, automatic timestamps, payment-independent Move to Production, financial calculations and accounting activation restrictions.

### Required acceptance coverage

| Area | Required verification |
|---|---|
| Standard options | All 13 labels present; Reference Pictures and Tech Pack permanently available. |
| Multi-select | Search, keyboard selection, multiple selections, deselection and persistence after save/reopen. |
| Notes | General notes work with any selection and without attachments; custom type is available for Other / Custom; no text loss on validation failure or selection changes. |
| Legacy references | Existing free text, captions, files and relationships remain unchanged after view and unrelated edit/save. |
| Attachments | Multiple supported images and valid tech-pack/PDF uploads; existing type/size/content limits; saving without attachments. |
| Reuse and duplicates | Authorized existing customer files can be linked without duplicate uploads; repeated selection/submission does not duplicate references. |
| Approval and instructions | Customer-approved state is explicitly supported; a type label alone does not approve a file; individual instructions persist separately from general notes. |
| Preview/download | Thumbnail enlargement, close/keyboard behavior, permitted PDF download and server-side denials for unauthorized direct URLs. |
| Roles | CEO, Sales, Finance, Production Manager and Restricted Third Party retain their existing permissions and assignment boundaries. |
| Presentation | Three themes; desktop/tablet/mobile; compact thumbnails; no clipping, page overflow, unexpected JavaScript errors or failed assets. |
| Performance | Production initial detail and Notes/History remain at most 8 queries; optional file/library requests are bounded and paginated; cold/warm and increasing-reference tests show no N+1 growth or duplicate browser requests. |
| Regression | Production stages/timestamps, existing attachments, customer documents and independent production release remain operational; accounting holds remain disabled. |

Use isolated test records/files for transaction testing. Live verification must not create artificial production or financial transactions.

## Existing functionality to reuse

The inspected release already contains:

- `crm/templates/crm/production_add.html` and `crm/templates/crm/production_detail.html`: existing production form/detail surfaces to extend.
- `crm/services/product_reference_images.py` and `ProductReferenceImage`: validated images, captions and source relationships. The current image service has six slots and an 8 MiB per-image limit; this addendum does not implicitly authorize raising limits or dropping existing validation.
- `crm/services/collaboration.py::customer_documents`: existing permission-scoped customer document library.
- `crm/views_production_files.py`: existing protected file/download and restricted-production assignment controls.

Business value: fewer manual labels and repeat uploads, clearer production instructions and faster retrieval of approved references for production and customer-facing teams. Reuse shared controls, storage and permission services; avoid a new document store, duplicate business logic or unnecessary initial-page queries.

Category, custom-type, customer-approval and per-reference instruction persistence must be checked against the existing models during implementation. Any necessary database change must be justified, documented and reviewed under the Step 10C.2 change process before application; do not silently add fields, repurpose unrelated fields or rewrite historical values.

## Visual review and deployment gate

Include these requirements in the Step 10C.2 implementation plan, acceptance matrix, screenshots and final release report. Show the multi-select, Other / Custom, notes, existing-file selection, compact thumbnails, PDF controls and authorized/denied access in the protected preview.

Resolve applicable validation, permission, data-preservation and performance failures before requesting release approval. Obtain CEO visual review and explicit production deployment approval for the reviewed release. Preserve a verified backup and code/static rollback plan before deployment. No accounting activation is included.

## Original requirements-only checkpoint (35e9144)

Only Markdown documentation changed. No application routes, requests, database queries, schema, files stored for customers, permissions or live services changed. Runtime before/after query counts and cold/warm timings are not applicable to this documentation update; the implementation acceptance matrix above requires measured results before release.

## Approved implementation design — December 26, 2026

The CEO confirmed Files & Photos as the location; preserve Style image and Internal style name. The existing production-detail fragment and attachment POST endpoint are reused; no new page or URL is added. A focused reference helper keeps file validation, metadata and duplicate protection out of the large production handler.

Schema review: migration 0208 adds `ProductionOrder.reference_setup` and `ProductionOrderAttachment.reference_metadata` (empty JSON defaults) plus an optional unique `reference_key` for new duplicate protection. Existing records receive no inferred categories, approvals or balances. Existing columns and storage paths are untouched. The nullable key does not impose uniqueness on historical files. This reuses the existing attachment table and storage instead of adding another document model. JSON values are validated by dedicated forms; existing activity logging retains changes.

The migration is applied only to the copied synthetic database after an isolated checkpoint. Its SQL, schema drift and old-column preservation are verified before release. A live migration requires the later Step 10C.2 deployment approval; leaving additive fields in place during a code rollback is safer than dropping saved reference information.


## Local acceptance results

Implemented all approved items 12–16 in Files & Photos. The two existing style fields remain intact as the CEO confirmed. The searchable checklist dropdown keeps all 13 standard choices; general notes and custom types persist without attachments. Existing uploads, original-source links, protected downloads and activity logging are reused. There is no new CRM page or URL.

Verification covers 103 distinct automated tests (the 100-test focused regression run plus three additional reference cases), with unchanged passing tests reused. The final 17 reference tests pass. Forty-five role/theme/viewport browser cases pass, plus real synthetic browser saves, validation, multiple upload, preview, file reuse and individual instructions. Themes are evaluated after their existing transition finishes, not during intermediate colors.

Initial production detail is unchanged at no more than eight queries. Files & Photos is five queries without source links and six with source access verification; the customer picker is five cold/warm queries for authorized management. Notes & History remains at most eight. Paging 100 attachments shows no query growth; only twenty are displayed at a time. The picker reuses the existing fragment recent-record suppression to avoid redundant visit lookups.

The isolated migration retained every pre-existing column across 207 tables. Thirty-four financial tables, seven permission tables and all prior customer, sales, production and reference values match the original isolated fixture. All seven posted/reversed fixture journals balance. No live records, services, financial activations or AWS resources changed.

Review evidence and screenshots are in the Step 10C.2 report in the main workspace and `artifacts/crm2-step10c2-references-20261226`. The local preview uses synthetic records only. Before any later approved production rollout, verify a fresh server-side checkpoint, review migration 0208 against the current production schema, deploy only the approved commit, and repeat applicable live checks. A code/static rollback must retain the additive fields and all saved reference data; do not restore or overwrite the live database.
