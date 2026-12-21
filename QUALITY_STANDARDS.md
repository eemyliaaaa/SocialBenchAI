# Product quality standards

These are implementation and review criteria, not a certification or a guarantee of model accuracy.

| Pillar | Standard | Verification |
| --- | --- | --- |
| Accuracy | Keep full precision for thresholds and experiment targets; round only displayed percentages. Keep unavailable metrics distinct from recorded zero. Show denominators, date windows, sample requirements and deduplicate post snapshots. | Regression tests for borderline thresholds, missing metrics, time windows, dataset ownership, deduplication and existing analytics/report flows. |
| Clarity | State whether a result comes from a model, phrase rules or descriptive thresholds. Whole-comment topic matches must not be described as verified aspect-level opinion. Explain what each comparison measures and when evidence is insufficient. | UI wording review, labelled method descriptions, visible sample counts and explicit empty states. |
| Readability | Reuse the shared typography scale: workspace titles 24–28px, section headings 17px, primary copy 14px, compact controls 13px, metadata 12px and KPI values 24–30px. Keep tables horizontally scrollable. Use stacked comparisons on narrow phones. | Desktop / phone visual checks and browser overflow checks. These sizes are design minimums, not a WCAG conformance claim. |
| Consistency | Reuse shared colour, sentiment, typography and focus tokens. Format strategy dates using the same user preference formatter as other workspace pages. Keep action labels, unavailable states and navigation behaviour consistent. | Shared stylesheet and date macro, preference-aware date hooks, existing route and form tests. |

## Additional usability criteria

- Keyboard focus must be visible. Controls must have labels, and status feedback must be announced where appropriate.
- Strategy controls use at least 44px heights at narrow widths; text inputs use 16px there.
- Page search must include Strategy Lab and Workbench sections without independently hiding both a parent and its child.
- Forms validate on the server, preserve study drafts on validation errors, require CSRF tokens and scope reads / writes to the signed-in user.
- Empty samples must never imply that a business has no problems. Describe the available sample and invite users to adjust dates or add data.

## Audit evidence

The nine workspace views (dashboard, collection, benchmarking, sentiment, reports, settings, profile, Strategy Lab and Workbench) were checked at a 390px viewport. Each had one visible main heading and no page-level horizontal overflow. Strategy search was checked against the Service quality topic, and preference-formatted strategy dates were verified in the browser. Collection/benchmark record metadata and the sentiment date hint were raised from 10px to the shared 12px caption size after inspection.

## Known analytical limits

Mixed-opinion detection remains experimental and rule based. Whole-comment sentiment models can misread sarcasm, dialect and mixed intent. Historical metrics are recorded snapshots, not measurements of causal impact. Competitor samples may differ in platform mix and coverage. More representative reviewed data and human evaluation are required before claiming improved model accuracy.

Run the regression suite with `.venv\Scripts\python.exe -m unittest discover -v`. Browser checks complement these tests; they do not prove that every possible interaction or assistive technology is covered.
