# Strategy Workbench

Open **Strategy Workbench** in the workspace sidebar, or `/strategy-tools`.
All six tools run locally on saved records. No scraper, external AI service or new dependency is required.
Add new observations through manual entry or CSV import in Data Collection / Competitor Benchmarking.

## Tools

- **Blind Spot Map:** compares positive topic mentions as a percentage of all analysed comments in each business group. A positioning signal needs 10 main and 10 competitor comments, 3 positive main mentions and a gap of 10 percentage points. Competitors are pooled; this is exploratory positioning evidence.
- **Mixed Opinions:** experimentally splits Malay–English comments into clauses and applies explicit aspect, sentiment and negation rules. It shows matched clauses and unknown results, and never rewrites stored whole-comment labels. Use the text box to try an example; it does not save the entered text as a new comment. No aspect-level accuracy claim is made.
- **Issue Radar:** compares complaint share in the latest 7 days with the preceding 21 days. It needs 10 recent / 20 baseline analysed comments, at least 3 recent negative mentions, a 10 percentage-point increase and twice the previous share. These are descriptive thresholds, not statistical significance tests. Alerts appear when this page is opened; there are no scheduled notifications.
- **Campaign Explorer:** manually record the campaign name, start and review/end date (1–90 days). The before period has the same duration immediately before the start. Shows comment sentiment, competitor context, eligible post counts and median likes plus shares. An ongoing or future period is marked partial. Comparisons are associations, not causal impact estimates.
- **Content DNA:** groups unique main-business posts by platform, format, topic, caption length and publication weekday. Uses median likes plus shares only when both metrics exist. Groups under five posts are marked small samples. Open the format label panel to manually classify or correct a post. Existing snapshot deduplication is reused.
- **Experiments:** enter a feedback theme, action, dates and maximum target complaint percentage. Saves baseline counts from an equal-length preceding period when created. Review results are calculated from later saved data through the selected as-of date (capped at today). A target assessment needs the period to end and at least ten analysed comments on both sides. Status can be updated manually; changing status does not change the measurement dates.

## Data and operation

The shared date window applies to Blind Spots, Mixed Opinions and Content DNA. Radar always uses its own 28-day history. Saved campaign/experiment studies use their own dates and the selected as-of date. Dated comments are needed for temporal analysis. Missing counts remain unavailable, rather than becoming zero.

New tables (`strategy_campaigns`, `strategy_experiments`, `strategy_post_formats`) are created automatically on first workbench access. They reference the account / source records with cascading deletion. Queries and mutations are scoped to the signed-in user; forms require a session CSRF token. Comments and post captions use the existing contact-detail masking before display.

Run verification with:

```powershell
.venv\Scripts\python.exe -m unittest discover -v
```

Tests use temporary databases and study fixtures, not demonstration records inserted into the user's workspace.

## Review and planning improvements

Open **Data Review** in the workspace navigation to inspect collection messages, possible duplicate text, missing dates and incomplete post metrics. Flags do not change data automatically. Excluding a record is reversible, retains the source record, and removes it from analytics and reports. Collection views and master-data exports retain original records.

The Sentiment review tab lets you correct the analytics label while retaining the original model prediction and a review history. Reset restores the original label. The reviewed-label CSV contains only explicitly approved, current, included reviews belonging to the signed-in account. Export does not retrain or activate a model. Spreadsheet formula prefixes are escaped in exported comment text.

Strategy pages show relevant coverage counts, missing dates, exclusions and a shortcut to the latest available analysed data. Coverage thresholds indicate sample availability, not statistical confidence.

Campaigns and experiments support editing, archiving, restoring and revision history. Concurrent edits are rejected until the page is refreshed. Experiment baseline counts, original dates and baseline theme remain preserved when review dates or actions change.

Findings in Strategy Lab, Blind Spots and Issue Radar can create or update a theme's Action Board entry with an editable action and saved evidence snapshot, or prefill an experiment. Snapshots preserve the evidence used for the decision separately from the current weekly results.

**Getting Started** provides a five-step route through data entry, quality review, sentiment, comparisons and actions. Its dashboard reminder can be dismissed and restored. Progress indicators reflect saved workspace activity.

Review, onboarding and history tables are created automatically during database initialization; study columns migrate on workbench access. Forms check account ownership and session CSRF tokens. Tests use temporary databases and do not change live source records.

## First-record transition verification

Saving a manual post or comment and importing CSV records use the existing local sentiment model. Post captions remain separate from customer-comment analytics. The Comments and Post captions tabs explain which content is missing when only the other type is available. Undated feedback remains in overall sentiment but is excluded from dated trends and strategy comparisons. Unavailable model files leave source text saved and pending; Analyse pending items can retry later.

Strategy tools explain their required inputs when no eligible records exist in the selected window. Small samples can be explored, but do not become qualifying blind-spot signals, radar alerts, week-on-week changes or assessed experiment outcomes without the existing coverage requirements.

`test_first_data_journey.py` exercises actual registration, manual first-post and first-comment saves, local analysis, template-based CSV import and deduplication, unavailable-model retry, undated feedback, competitor-only data, campaigns and experiment baseline creation using isolated storage. Browser verification also covers chart rendering, action-board status persistence, mixed opinions, report generation and phone layouts. The live workspace is not seeded by these tests.

## Edit and deletion consistency

Current dashboard, sentiment, strategy and report measurements are queried again from the saved source records. Text/type changes invalidate old model labels and deactivate human review approval in the source-edit transaction; automatic analysis then processes the new text. Changing the text back does not restore an old approval. Metadata-only edits retain current human review labels, including when CSV updates supply a different imported label. Converting a post into a comment clears post-only format labels and metadata.

Deleting a source record cascades its analysis, predictions, review decisions and record-specific format labels. Current charts, coverage, findings, campaign measurements, experiment observations, report previews/exports and the master CSV exclude it. Saved actions, experiment baselines and explicitly labelled evidence snapshots remain historical; they do not inflate live counts. Previously downloaded files remain exports of their original contents.

Authenticated dynamic responses use private/no-store caching. Workspace pages and report previews reload when restored from browser history so browser-back navigation does not retain obsolete measurements.

`test_data_mutation_consistency.py` verifies text, date, platform, engagement and record-type edits; metadata and text-changing CSV updates; deletion back to empty states; review approval invalidation; live campaign/experiment measurement updates; report links/exports; historical snapshot preservation; and current-response cache headers. All storage is isolated from the live workspace.

## New-user business setup

New accounts start with an empty workspace identity and no predefined competitor names. Before using workspace pages, the owner enters a main-business name at `/workspace-setup`; competitor names are optional and can be added later from Workspace Setup in the sidebar or Getting Started. Saving names does not collect or seed social records.

Main-business scoping in collection, sentiment, dashboard, strategy, reports and profile uses the signed-in account's configured business. Competitor choices come from that account's saved setup names and its own saved data. Legacy name aliases remain available to interpret older imported records; they do not populate new-account dropdowns.

After setup, users see an empty dashboard, add records manually or via CSV, check data quality and sentiment, then compare evidence and plan actions. A main-business rename is blocked once source records exist to avoid silently reclassifying historical data. Competitors with saved records remain available through data-backed filters.

Migration creates identity and competitor tables without social records. Existing accounts with data retain a main-business identity inferred from their records; empty accounts enter setup. `test_workspace_setup.py` covers fresh registration, absence of demo defaults, account isolation, custom business analytics/exports, setup validation, safe updates and selected-tool continuation.
