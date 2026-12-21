# Sentiment language assistance

The existing local classifier is supplemented with targeted negation and dialect checks. This release does not train a new multilingual neural model and does not establish an accuracy percentage. Synthetic regression examples verify intended code behaviour; they are not evidence of real-world accuracy and are not added to training data.

| Input | Current handling |
| --- | --- |
| Malay / English / mixed text | Existing classifier, common abbreviations, explicit nearby negation checks, and review reasons for mixed or ambiguous wording. |
| Kelantan / regional cues | Contextual `dok` / `tok` negation, `sedak`, `molek` and selected cues. These cues do not identify a dialect conclusively. |
| Thai script | Limited experimental phrase rules for food, service, cleanliness, waiting and value feedback. Rules have no model probability. Unrecognised wording, questions, ambiguous negation and mixed Thai opinions stay pending for human review. |
| Other scripts | Pending manual review rather than an unsupported confident classification. |
| Emoji-only input | Limited experimental polarity cues, always marked for review. |

Original comments and captions remain unchanged. Processing is local; text is not sent to a translation or AI provider by these language checks. The existing three aggregate labels are retained. Mixed opinion is a review flag, never automatically equated with neutral. Model scores are not calibrated accuracy estimates. The 0.60 score cutoff is a review heuristic.

## Using the system

New unlabelled manual records and CSV rows go through the updated pipeline. Leave the CSV `sentiment` value blank when you want automatic classification. Supplied CSV labels remain supplied labels and are shown as such.

On Sentiment Analysis, **Refresh automatic labels** recalculates automatic results in the selected scope. It preserves current human reviews, excluded records and CSV-supplied labels. An analysis failure restores the previous labels; unsupported wording can intentionally become pending. Current charts, strategy measurements and reports use the resulting saved labels. Historical experiment baselines remain snapshots.

Each feedback row identifies its method and language hints. Expand **Review recommended** to see reasons and open Data Review. Human reviewers can select a language or dialect, correct the overall label, and explicitly approve it for export. Approved exports include `language_or_dialect`, which comes from the reviewer rather than automatic language inference. Editing source text invalidates approval and old language notes; deletion cascades the notes.

The Mixed-Opinion Detector shares the cue handling and limited Thai topic equivalents. It is still an experimental aspect phrase tool, not an independently validated multilingual model.

## Building reliable language coverage

Collect real comments manually or import them with permission. Have speakers of each language/dialect review varied positive, negative and neutral examples, including code-switching, negation, spelling variants, questions, sarcasm and mixed intent. Keep ambiguous examples labelled for review rather than silently treating them as neutral. Do not train on unreviewed model predictions as if they were ground truth.

After exporting approved labels, inspect annotated coverage:

```powershell
.venv\Scripts\python.exe check_language_coverage.py reviewed_sentiment.csv
```

The existing explicit model-comparison workflow accepts language annotations, excludes synthetic/unapproved rows, and uses a near-duplicate-group holdout:

```powershell
.venv\Scripts\python.exe sentiment_models.py reviewed_sentiment.csv --confirm-human-reviewed
```

This evaluates the underlying candidate classifiers; it does not certify the language-assistance rules or automatically activate a new model. Validate the complete pipeline separately on unseen native-reviewed data. No model is retrained or activated by opening a page, reviewing a label, exporting a CSV or running the coverage command.

## Linguistic reference points and limits

- [DBP Kelantan glossary](https://prpm.dbp.gov.my/Cari1?d=107200&keyword=sedak+keleh) provides examples of dialect expressions involving `sedak` and `molek`. Context affects their meaning.
- [Thai basic vocabulary from SLRI](https://www.slri.or.th/th/user/first-time.html?id=2833&view=article) includes `อร่อย` and `ไม่อร่อย`.
- [Thai dictionary usage](https://manao-thai.com/en/words/ucHRkYsHckKW) distinguishes a taste statement from a question such as `อร่อยไหม`.

These references support limited lexical choices, not system accuracy. Native-language evaluation is still required before claiming broad Thai or dialect understanding.
