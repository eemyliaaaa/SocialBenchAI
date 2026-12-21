"""Train, compare, and optionally activate SocialBench sentiment models.

Training is an explicit command-line action. The Flask app only loads a model
artifact and never fits a model during a request or dashboard render.
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import re
import tempfile
from pathlib import Path

import joblib
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import GroupShuffleSplit
from sklearn.naive_bayes import MultinomialNB
from sklearn.pipeline import FeatureUnion, Pipeline
from sklearn.preprocessing import FunctionTransformer
from sklearn.svm import LinearSVC


BASE_DIR = Path(__file__).resolve().parent
LABELS = ("positive", "negative", "neutral")
MODEL_NAMES = (
    "current_baseline",
    "logistic_regression",
    "naive_bayes",
    "linear_svc",
)
MODEL_LABELS = {
    "current_baseline": "Current word TF-IDF + Logistic Regression",
    "logistic_regression": "Word + character TF-IDF + Logistic Regression",
    "naive_bayes": "Multinomial Naive Bayes",
    "linear_svc": "Linear SVM",
}
RANDOM_STATE = 42
TEST_SIZE = 0.25
NEAR_DUPLICATE_THRESHOLD = 0.90
SYNTHETIC_SOURCE_NAMES = {
    "synthetic",
    "generated",
    "ai_generated",
    "machine_generated",
    "machine-generated",
}
REVIEWED_STATUSES = {
    "approved",
    "reviewed",
    "human reviewed",
    "human-reviewed",
    "human_reviewed",
}
URL_PATTERN = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
REPEATED_LETTER_PATTERN = re.compile(r"([^\W\d_])\1{2,}", re.IGNORECASE)
SEDAK_VARIANT_PATTERN = re.compile(r"\bsedak\b(?!\s+sedap\b)", re.IGNORECASE)
SHORT_NEGATION_PATTERN = re.compile(
    r"\b(?:tok|dok|tk|x)\b(?=\s+(?:(?:berapo|berapa|sangat|begitu)\s+)?(?:puas(?:\s+hati)?|sedap|sedak|best|boleh|suka|bagus|molek)\b)",
    re.IGNORECASE,
)


def normalize_sentiment_text(value) -> str:
    """Normalize prediction text without discarding local sentiment cues.

    Keep original wording, emojis, punctuation, and negation. Common Malay
    variants and unambiguous short negators get a standard Malay companion
    token so older models can use either form in their vocabulary. The stored
    comment remains unchanged.
    """

    if value is None or pd.isna(value):
        return ""

    def replace_url(match):
        value = match.group(0)
        punctuation = ""
        while value and value[-1] in ".,!?;:…)]}\"'”":
            punctuation = value[-1] + punctuation
            value = value[:-1]
        return f" URL{punctuation} "

    text = URL_PATTERN.sub(replace_url, str(value))
    text = REPEATED_LETTER_PATTERN.sub(
        lambda match: match.group(1) * (2 if match.group(1).lower() in "aeiou" else 1),
        text,
    )
    from sentiment_languages import space_short_negation
    text = space_short_negation(text)
    text = SEDAK_VARIANT_PATTERN.sub(lambda match: f"{match.group(0)} sedap", text)
    text = SHORT_NEGATION_PATTERN.sub(lambda match: f"{match.group(0)} tak", text)
    return " ".join(text.split())


def normalize_sentiment_batch(values):
    return [normalize_sentiment_text(value) for value in values]


_normalize_batch = normalize_sentiment_batch


def _normalized_key(value) -> str:
    return normalize_sentiment_text(value).casefold()


def _known_synthetic_texts(project_dir: Path) -> set[str]:
    """Read the project's explicitly synthetic examples as an exclusion list."""

    source_path = project_dir / "synthetic_sentiment_examples.csv"
    if not source_path.exists():
        return set()
    source = pd.read_csv(source_path)
    if "comment_text" not in source.columns:
        return set()
    return {
        _normalized_key(value)
        for value in source["comment_text"].dropna()
        if _normalized_key(value)
    }


def prepare_labeled_data(
    frame: pd.DataFrame,
    *,
    known_synthetic_texts=(),
) -> tuple[pd.DataFrame, dict]:
    """Validate labels and exclude known synthetic, unreviewed, or empty rows."""

    if "sentiment" not in frame.columns and "sentiment_label" in frame.columns:
        frame = frame.rename(columns={"sentiment_label": "sentiment"})
    elif "sentiment" in frame.columns and "sentiment_label" in frame.columns:
        left = frame["sentiment"].fillna("").astype(str).str.strip().str.lower()
        right = frame["sentiment_label"].fillna("").astype(str).str.strip().str.lower()
        if not left.equals(right):
            raise ValueError("sentiment and sentiment_label columns disagree.")

    required_columns = {"comment_text", "sentiment"}
    missing_columns = sorted(required_columns - set(frame.columns))
    if missing_columns:
        raise ValueError(
            "Dataset must contain comment_text and sentiment columns; "
            f"missing: {', '.join(missing_columns)}."
        )

    data = frame.copy()
    input_rows = len(data)
    data["_normalized_text"] = data["comment_text"].map(normalize_sentiment_text)
    data["_normalized_key"] = data["_normalized_text"].map(str.casefold)

    synthetic_keys = {_normalized_key(value) for value in known_synthetic_texts}
    synthetic_mask = data["_normalized_key"].isin(synthetic_keys)
    for source_column in ("source_type", "source"):
        if source_column in data.columns:
            source_types = (
                data[source_column].fillna("").astype(str).str.strip().str.lower()
            )
            synthetic_mask |= source_types.isin(SYNTHETIC_SOURCE_NAMES)

    unreviewed_mask = pd.Series(False, index=data.index)
    if "review_status" in data.columns:
        statuses = (
            data["review_status"].fillna("").astype(str).str.strip().str.lower()
        )
        unreviewed_mask = ~statuses.isin(REVIEWED_STATUSES)

    empty_text_mask = data["_normalized_text"].eq("")
    keep_mask = ~synthetic_mask & ~unreviewed_mask & ~empty_text_mask
    data = data.loc[keep_mask].copy()
    data["sentiment"] = (
        data["sentiment"].fillna("").astype(str).str.strip().str.lower()
    )

    if data["sentiment"].eq("").any():
        raise ValueError("Every retained comment needs a sentiment label.")
    unsupported = sorted(set(data["sentiment"]) - set(LABELS))
    if unsupported:
        raise ValueError(
            "Unsupported sentiment labels: " + ", ".join(unsupported) + "."
        )

    conflicting_duplicates = (
        data.groupby("_normalized_key")["sentiment"].nunique().gt(1)
    )
    if conflicting_duplicates.any():
        raise ValueError(
            "Duplicate normalized comments have conflicting sentiment labels. "
            "Resolve those labels before training."
        )

    rows_before_deduplication = len(data)
    data = data.drop_duplicates("_normalized_key", keep="first")
    keep_columns = ["_normalized_text", "sentiment"]
    for optional_column in ("language_or_dialect", "source"):
        if optional_column in data.columns:
            keep_columns.append(optional_column)
            data[optional_column] = (
                data[optional_column].fillna("").astype(str).str.strip()
            )
    data = data[keep_columns].rename(
        columns={"_normalized_text": "comment_text"}
    ).reset_index(drop=True)

    label_counts = {
        label: int(data["sentiment"].eq(label).sum()) for label in LABELS
    }
    summary = {
        "input_rows": int(input_rows),
        "excluded_synthetic_rows": int(synthetic_mask.sum()),
        "excluded_unreviewed_rows": int(
            (unreviewed_mask & ~synthetic_mask).sum()
        ),
        "excluded_empty_text_rows": int(
            (empty_text_mask & ~synthetic_mask & ~unreviewed_mask).sum()
        ),
        "duplicate_rows_removed": int(rows_before_deduplication - len(data)),
        "training_rows": int(len(data)),
        "label_counts": label_counts,
    }
    return data, summary


def _make_pipeline(model_name: str) -> Pipeline:
    if model_name in {"current_baseline", "logistic_regression"}:
        classifier = LogisticRegression(
            class_weight="balanced",
            max_iter=2000,
            random_state=RANDOM_STATE,
        )
    elif model_name == "naive_bayes":
        classifier = MultinomialNB(alpha=0.5)
    elif model_name == "linear_svc":
        classifier = LinearSVC(
            class_weight="balanced",
            max_iter=10000,
            random_state=RANDOM_STATE,
        )
    else:
        raise ValueError(f"Unsupported sentiment model: {model_name}")

    if model_name == "current_baseline":
        # Match the checked-in legacy artifact's model shape and vectorizer
        # settings, using only the training portion of the new comparison data.
        return Pipeline([
            ("normalize", FunctionTransformer(_normalize_batch, validate=False)),
            (
                "tfidf",
                TfidfVectorizer(
                    ngram_range=(1, 2),
                    sublinear_tf=True,
                    max_features=10000,
                ),
            ),
            ("classifier", classifier),
        ])

    text_features = FeatureUnion([
        (
            "word_tfidf",
            TfidfVectorizer(
                ngram_range=(1, 2),
                sublinear_tf=True,
                max_features=15000,
            ),
        ),
        (
            "character_tfidf",
            TfidfVectorizer(
                analyzer="char",
                ngram_range=(2, 5),
                sublinear_tf=True,
                max_features=30000,
            ),
        ),
    ])
    return Pipeline([
        ("normalize", FunctionTransformer(_normalize_batch, validate=False)),
        ("tfidf", text_features),
        ("classifier", classifier),
    ])


def _near_duplicate_groups(texts: list[str]) -> list[int]:
    """Group exact and very close comments so variants cannot cross the split."""

    normalized = [" ".join(str(text).casefold().split()) for text in texts]
    parent = list(range(len(normalized)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    # The labeled training corpus is expected to be modest. Length blocking
    # avoids fuzzy comparisons between comments that cannot meet the threshold.
    for left in range(len(normalized)):
        left_text = normalized[left]
        if len(left_text) < 12:
            continue
        for right in range(left + 1, len(normalized)):
            right_text = normalized[right]
            if len(right_text) < 12:
                continue
            shorter, longer = sorted((len(left_text), len(right_text)))
            if shorter / longer < NEAR_DUPLICATE_THRESHOLD:
                continue
            if difflib.SequenceMatcher(
                None, left_text, right_text, autojunk=False
            ).ratio() >= NEAR_DUPLICATE_THRESHOLD:
                union(left, right)

    roots = {}
    groups = []
    for index in range(len(normalized)):
        root = find(index)
        if root not in roots:
            roots[root] = len(roots)
        groups.append(roots[root])
    return groups


def _grouped_holdout_split(texts: list[str], labels: list[str]):
    """Choose a group-preserving holdout with every label in both partitions."""

    groups = _near_duplicate_groups(texts)
    frame = pd.DataFrame({"label": labels, "group": groups})
    groups_per_label = frame.groupby("label")["group"].nunique()
    if any(groups_per_label.get(label, 0) < 2 for label in LABELS):
        raise ValueError(
            "A duplicate-safe holdout needs at least two independent text groups "
            "for each sentiment class. Add more manually reviewed examples."
        )

    group_count = len(set(groups))
    target_test_group_count = max(
        math.ceil(TEST_SIZE * group_count), len(LABELS)
    )
    effective_test_fraction = target_test_group_count / group_count
    splitter = GroupShuffleSplit(
        n_splits=250,
        test_size=effective_test_fraction,
        random_state=RANDOM_STATE,
    )
    best = None
    target_test_size = len(texts) * TEST_SIZE
    for train_indices, test_indices in splitter.split(texts, labels, groups):
        train_labels = {labels[index] for index in train_indices}
        test_labels = {labels[index] for index in test_indices}
        if not set(LABELS).issubset(train_labels) or not set(LABELS).issubset(test_labels):
            continue
        test_counts = pd.Series([labels[index] for index in test_indices]).value_counts(
            normalize=True
        )
        full_counts = pd.Series(labels).value_counts(normalize=True)
        distribution_error = sum(
            abs(float(test_counts.get(label, 0)) - float(full_counts.get(label, 0)))
            for label in LABELS
        )
        score = abs(len(test_indices) - target_test_size) + distribution_error
        if best is None or score < best[0]:
            best = (score, train_indices, test_indices)

    if best is None:
        raise ValueError(
            "Could not form a group-safe holdout containing all three sentiment "
            "classes. Add more varied, manually reviewed examples."
        )
    _, train_indices, test_indices = best
    if set(groups[index] for index in train_indices) & set(
        groups[index] for index in test_indices
    ):
        raise RuntimeError("Related comments crossed the evaluation split.")
    return train_indices, test_indices, len(set(groups))


def _score_predictions(test_labels, predictions) -> dict:
    report = classification_report(
        test_labels,
        predictions,
        labels=list(LABELS),
        output_dict=True,
        zero_division=0,
    )
    macro = report["macro avg"]
    weighted = report["weighted avg"]
    return {
        "accuracy": float(accuracy_score(test_labels, predictions)),
        "macro_precision": float(macro["precision"]),
        "macro_recall": float(macro["recall"]),
        "macro_f1": float(macro["f1-score"]),
        "weighted_precision": float(weighted["precision"]),
        "weighted_recall": float(weighted["recall"]),
        "weighted_f1": float(weighted["f1-score"]),
        "classification_report": report,
        "confusion_matrix": confusion_matrix(
            test_labels, predictions, labels=list(LABELS)
        ).tolist(),
    }


def _score_by_dialect(test_rows: pd.DataFrame, test_labels, predictions) -> dict:
    """Evaluate only dialect-tagged held-out examples; never infer their labels."""

    if "language_or_dialect" not in test_rows.columns:
        return {}
    dialects = test_rows["language_or_dialect"].fillna("").astype(str).str.strip()
    output = {}
    for dialect in sorted({value for value in dialects if value}):
        indices = [index for index, value in enumerate(dialects) if value == dialect]
        if not indices:
            continue
        result = _score_predictions(
            [test_labels[index] for index in indices],
            [predictions[index] for index in indices],
        )
        output[dialect] = {
            "support": len(indices),
            "accuracy": result["accuracy"],
            "macro_precision": result["macro_precision"],
            "macro_recall": result["macro_recall"],
            "macro_f1": result["macro_f1"],
            "classification_report": result["classification_report"],
            "confusion_matrix": result["confusion_matrix"],
        }
    return output


def _atomic_joblib_dump(value, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        prefix=f".{destination.stem}-",
        suffix=".tmp",
        dir=destination.parent,
        delete=False,
    )
    temporary_path = Path(handle.name)
    handle.close()
    try:
        joblib.dump(value, temporary_path)
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def _atomic_json_dump(value: dict, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=f".{destination.stem}-",
        suffix=".tmp",
        dir=destination.parent,
        delete=False,
    )
    temporary_path = Path(handle.name)
    try:
        with handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def train_and_evaluate(
    dataset_path: Path | str,
    *,
    confirm_human_reviewed: bool = False,
    activate_model: str | None = None,
    artifact_path: Path | str | None = None,
    metrics_path: Path | str | None = None,
) -> dict:
    """Compare Logistic Regression, Naive Bayes, and Linear SVM on one holdout.

    The confirmation is deliberately explicit because a CSV's label columns
    alone cannot establish that its labels were reviewed by a person.
    """

    if not confirm_human_reviewed:
        raise ValueError(
            "Training requires human-reviewed labels. Review the dataset and "
            "rerun with --confirm-human-reviewed."
        )
    if activate_model is not None and activate_model not in MODEL_NAMES:
        raise ValueError(f"activate_model must be one of: {', '.join(MODEL_NAMES)}")

    dataset_path = Path(dataset_path).expanduser().resolve()
    frame = pd.read_csv(dataset_path)
    data, cleaning = prepare_labeled_data(
        frame,
        known_synthetic_texts=_known_synthetic_texts(BASE_DIR),
    )

    label_counts = data["sentiment"].value_counts().reindex(LABELS, fill_value=0)
    if (label_counts < 2).any():
        raise ValueError(
            "After excluding synthetic, unreviewed, empty, and duplicate rows, "
            "at least two examples per sentiment class are required."
        )

    texts = data["comment_text"].tolist()
    labels = data["sentiment"].tolist()
    train_indices, test_indices, group_count = _grouped_holdout_split(texts, labels)
    train_texts = [texts[index] for index in train_indices]
    test_texts = [texts[index] for index in test_indices]
    train_labels = [labels[index] for index in train_indices]
    test_labels = [labels[index] for index in test_indices]
    test_rows = data.iloc[test_indices].reset_index(drop=True)
    groups = _near_duplicate_groups(texts)
    train_group_count = len({groups[index] for index in train_indices})
    test_group_count = len({groups[index] for index in test_indices})

    model_metrics = {}
    final_models = {}
    for model_name in MODEL_NAMES:
        evaluation_model = _make_pipeline(model_name)
        # Each pipeline fits its own word and character TF-IDF features on train_texts only.
        evaluation_model.fit(train_texts, train_labels)
        predictions = evaluation_model.predict(test_texts)
        scored = _score_predictions(test_labels, predictions)
        scored["dialect_metrics"] = _score_by_dialect(
            test_rows, test_labels, predictions
        )
        model_metrics[model_name] = scored

        final_model = _make_pipeline(model_name)
        final_model.fit(texts, labels)
        final_models[model_name] = final_model

    metrics = {
        "format_version": 2,
        "dataset_name": dataset_path.name,
        "dataset_rows": len(data),
        "train_rows": len(train_texts),
        "test_rows": len(test_texts),
        "test_size": len(test_texts) / len(texts),
        "requested_test_size": TEST_SIZE,
        "random_state": RANDOM_STATE,
        "labels": list(LABELS),
        "confusion_matrix_label_order": list(LABELS),
        "split_strategy": "near_duplicate_group_holdout",
        "related_text_group_count": group_count,
        "train_group_count": train_group_count,
        "test_group_count": test_group_count,
        "dialect_tagged_test_rows": int(
            test_rows.get("language_or_dialect", pd.Series(dtype=str))
            .fillna("").astype(str).str.strip().ne("").sum()
        ),
        "human_review_confirmed": True,
        "active_model": activate_model,
        "cleaning": cleaning,
        "models": model_metrics,
    }
    bundle = {
        "format_version": 2,
        "active_model": activate_model,
        "models": final_models,
        "metrics": metrics,
    }

    artifact_path = Path(artifact_path or BASE_DIR / "sentiment_models.joblib")
    metrics_path = Path(metrics_path or BASE_DIR / "sentiment_model_metrics.json")
    _atomic_joblib_dump(bundle, artifact_path)
    _atomic_json_dump(metrics, metrics_path)
    return metrics


def load_active_model(project_dir: Path | str = BASE_DIR, *, logger=None):
    """Load an explicitly activated comparison model, else legacy LogisticRegression."""

    project_dir = Path(project_dir)
    bundle_path = project_dir / "sentiment_models.joblib"
    legacy_path = project_dir / "sentiment_model_cafe.joblib"

    metrics = load_evaluation_metrics(project_dir)
    active_name = metrics.get("active_model") if metrics else None
    if bundle_path.exists() and active_name in MODEL_NAMES:
        try:
            bundle = joblib.load(bundle_path)
            models = bundle.get("models", {}) if isinstance(bundle, dict) else {}
            bundle_active_name = (
                bundle.get("active_model") if isinstance(bundle, dict) else None
            )
            if bundle_active_name != active_name:
                raise ValueError("The model bundle and evaluation report do not match.")
            active_model = models.get(active_name)
            if active_model is not None and callable(getattr(active_model, "predict", None)):
                return active_model, active_name
            raise ValueError("The activated sentiment model is missing or invalid.")
        except Exception as error:
            if logger is not None:
                logger.warning(
                    "Could not load the activated sentiment model bundle (type=%s)",
                    type(error).__name__,
                )

    if legacy_path.exists():
        return joblib.load(legacy_path), "legacy_logistic_regression"
    raise FileNotFoundError("No trained sentiment model is available.")


def has_prediction_model(project_dir: Path | str = BASE_DIR) -> bool:
    """Return whether Flask has an available legacy or explicitly active model."""

    project_dir = Path(project_dir)
    if (project_dir / "sentiment_model_cafe.joblib").exists():
        return True
    metrics = load_evaluation_metrics(project_dir)
    return bool(
        (project_dir / "sentiment_models.joblib").exists()
        and metrics
        and metrics.get("active_model") in MODEL_NAMES
    )


def load_evaluation_metrics(project_dir: Path | str = BASE_DIR) -> dict | None:
    """Return only complete, human-review-confirmed evaluation reports."""

    metrics_path = Path(project_dir) / "sentiment_model_metrics.json"
    if not metrics_path.exists():
        return None
    try:
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    if not isinstance(metrics, dict) or metrics.get("human_review_confirmed") is not True:
        return None
    models = metrics.get("models")
    if not isinstance(models, dict):
        return None
    if metrics.get("split_strategy") != "near_duplicate_group_holdout":
        return None
    for model_name in MODEL_NAMES:
        model_result = models.get(model_name)
        if not isinstance(model_result, dict):
            return None
        for metric_name in ("accuracy", "macro_precision", "macro_recall", "macro_f1"):
            value = model_result.get(metric_name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0 <= value <= 1
            ):
                return None
        matrix = model_result.get("confusion_matrix")
        if (
            not isinstance(matrix, list)
            or len(matrix) != len(LABELS)
            or any(not isinstance(row, list) or len(row) != len(LABELS) for row in matrix)
            or any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for row in matrix for value in row
            )
        ):
            return None
    return metrics


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare the existing TF-IDF Logistic Regression baseline, a word/character "
            "Logistic Regression model, Multinomial Naive Bayes, and LinearSVC on a "
            "human-reviewed SocialBench sentiment CSV."
        )
    )
    parser.add_argument("dataset", type=Path, help="CSV with comment_text and sentiment columns")
    parser.add_argument(
        "--confirm-human-reviewed",
        action="store_true",
        help="Confirm the retained labels were reviewed by a human and are not generated labels.",
    )
    parser.add_argument(
        "--activate",
        choices=MODEL_NAMES,
        help="Optionally make the selected trained model active for Flask predictions.",
    )
    args = parser.parse_args(argv)

    try:
        metrics = train_and_evaluate(
            args.dataset,
            confirm_human_reviewed=args.confirm_human_reviewed,
            activate_model=args.activate,
        )
    except (OSError, ValueError, pd.errors.ParserError) as error:
        parser.error(str(error))

    print(
        f"Evaluated {metrics['dataset_rows']} reviewed rows "
        f"({metrics['train_rows']} train / {metrics['test_rows']} held out; "
        f"random_state={metrics['random_state']})."
    )
    print(
        "Excluded rows: "
        f"synthetic={metrics['cleaning']['excluded_synthetic_rows']}, "
        f"unreviewed={metrics['cleaning']['excluded_unreviewed_rows']}, "
        f"empty={metrics['cleaning']['excluded_empty_text_rows']}, "
        f"duplicates={metrics['cleaning']['duplicate_rows_removed']}"
    )
    for model_name, result in metrics["models"].items():
        print(
            f"{model_name}: accuracy={result['accuracy']:.3f}, "
            f"macro precision={result['macro_precision']:.3f}, "
            f"macro recall={result['macro_recall']:.3f}, "
            f"macro F1={result['macro_f1']:.3f}"
        )
        print(
            classification_report_text(
                result["classification_report"], metrics["labels"]
            )
        )
        print("Confusion matrix (rows=actual, columns=predicted; order: "
              + ", ".join(metrics["confusion_matrix_label_order"]) + "):")
        for row in result["confusion_matrix"]:
            print("  " + "  ".join(str(value) for value in row))
        if result["dialect_metrics"]:
            for dialect, dialect_result in result["dialect_metrics"].items():
                print(
                    f"  {dialect}: n={dialect_result['support']}, "
                    f"accuracy={dialect_result['accuracy']:.3f}, "
                    f"macro precision={dialect_result['macro_precision']:.3f}, "
                    f"macro recall={dialect_result['macro_recall']:.3f}, "
                    f"macro F1={dialect_result['macro_f1']:.3f}"
                )
        else:
            print("  No dialect-tagged rows were available in the held-out split.")
    if args.activate:
        print(f"Activated model for future Flask predictions: {args.activate}")
    else:
        print("No model was activated; Flask will continue using the existing model.")
    print("Saved sentiment_models.joblib and sentiment_model_metrics.json.")
    return 0


def classification_report_text(report: dict, labels) -> str:
    """Format the stored report without rerunning predictions."""

    lines = ["  class       precision   recall   f1-score   support"]
    for label in labels:
        result = report.get(label, {})
        lines.append(
            f"  {label:<12} {result.get('precision', 0):>8.3f} "
            f"{result.get('recall', 0):>8.3f} "
            f"{result.get('f1-score', 0):>9.3f} "
            f"{int(result.get('support', 0)):>9}"
        )
    for report_label in ("macro avg", "weighted avg"):
        result = report.get(report_label, {})
        lines.append(
            f"  {report_label:<12} {result.get('precision', 0):>8.3f} "
            f"{result.get('recall', 0):>8.3f} "
            f"{result.get('f1-score', 0):>9.3f} "
            f"{int(result.get('support', 0)):>9}"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
