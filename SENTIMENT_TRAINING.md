# SocialBench AI sentiment training

The checked-in active model is a local scikit-learn TF-IDF and Logistic Regression pipeline. The project also has legacy experiment artifacts and several labeled CSVs, but their label provenance is not recorded well enough to treat them as verified human annotations. The current Master CSV has no comment rows, and there is not enough verified Kelantan Malay or Rojak data to report dialect accuracy.

## Prepare reviewed examples

Copy `sentiment_training_template.csv` to a new file and add real comments that a person has labeled. Keep the original comment exactly as collected. Use only these labels:

- `positive`: clearly favorable experience or opinion
- `negative`: clearly unfavorable experience or opinion
- `neutral`: factual or mixed wording without a clear overall polarity, following one consistent labeling rule

Fill `language_or_dialect` with a consistent value such as `Kelantan Malay`, `Standard Malay`, `Malaysian English`, `Rojak`, or `Other`. Put where the comment came from in `source`. Do not paste model-generated labels into the training file. A sentiment label must be reviewed by a person before training.

The loader also accepts an existing `sentiment` column. Rows explicitly marked synthetic/generated in `source` or `source_type`, known synthetic examples, and rows without an approved `review_status` are excluded. Duplicate comments with conflicting labels stop training. Exact and highly similar comments are grouped before the held-out split so their variants cannot land in both train and test partitions.

## Compare models

After filling and reviewing the CSV, run from the project directory:

```powershell
.\.venv\Scripts\python.exe train_sentiment_cafe.py .\sentiment_training_reviewed.csv --confirm-human-reviewed
```

The command compares the current word TF-IDF/Logistic Regression baseline with a word-and-character TF-IDF Logistic Regression model, Multinomial Naive Bayes, and Linear SVM. It reports accuracy, macro precision/recall/F1, per-class results, a confusion matrix, and dialect-specific held-out results for any supplied dialect labels. It will stop if it cannot make a duplicate-safe holdout containing all three labels. A small dataset is only a preliminary comparison; collect substantially more varied examples for a useful estimate.

The command writes `sentiment_models.joblib` and `sentiment_model_metrics.json`. It does not change the legacy model file or activate a new model. Only after reviewing the grouped holdout results, an eligible model can be activated with `--activate current_baseline`, `--activate logistic_regression`, `--activate naive_bayes`, or `--activate linear_svc`. Keep a copy of the reviewed CSV and the resulting report with the FYP records.

XLM-RoBERTa was not added: this environment has no transformer runtime configured, and the project currently lacks a verified local-language training set to fine-tune or fairly evaluate it. The new preprocessing preserves emojis, punctuation, and negation, reduces exaggerated repeated letters conservatively, and adds companion tokens for the specific high-confidence variants `sedak` and `tok` in common negative phrases. It does not translate or alter the stored comments.
