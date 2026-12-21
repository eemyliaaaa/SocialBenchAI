# System audit

Reviewed empty and populated workspace navigation, local links, fragment targets, assets, form destinations and study/report links. Browser checks used an isolated database with 80 initial records across Facebook, Instagram and TikTok.

Verified dashboard filtering and chart expansion; sign-in return destinations and password visibility; BenchBot local responses; CSV invalid-row blocking, preview approval and import; reversible quality exclusions; sentiment correction and restoration; campaign revisions, archive and restore; report generation and PDF download; mobile navigation and profile dialog layout.

Desktop checks covered 16 populated views. Phone checks covered 23 workspace views including all workbench tools and settings sections. Each had one main heading and no page-level horizontal overflow. No browser script errors were reported during those checks.

Polished required CSV source_type guidance, singular/plural count wording, and study-specific edit/archive/restore messages. Added automated navigation coverage for empty and populated accounts, public pages, study management and generated reports.

Browser access became unavailable before the final public phone-page and sign-out visual pass. Password recovery delivery and optional external AI-provider availability depend on configured services; automated tests cover their application flows but do not verify live provider delivery.

Live workspace records were not cleared or seeded by this audit. Existing downloaded reports remain historical exports.

Final verification: all 115 automated tests passed. Python compilation and whitespace checks passed for the audited changes.

## Import and sentiment review flow

CSV uploads now retain an account-owned receipt and affected-record links. The receipt distinguishes new records, existing matches and failed rows, then reports current label provenance and pending text. Deleting a record removes its receipt link while preserving historical upload counters. Main-business and competitor receipts enforce their original dataset scope.

Data Review includes overlapping sentiment categories for pending, uncertain, mixed, language-sensitive and imported/saved labels. Included comments with current human reviews leave the queue. Save & next preserves the upload, category and search context; approval for export remains explicit. Category hints prioritise human review and do not validate multilingual accuracy. Dashboard and sentiment-result links open the full workspace; review links open the affected upload.

Regression checks use temporary databases and CSV files; live workspace data is not modified. No new browser visual verification is claimed for this change.

Verification for this flow: the full automated suite passed all 135 tests. Additional focused checks passed all five import/review tests, including category overlap, ownership, upload scope, deletion history and explicit export approval. Python compilation and whitespace checks passed.
