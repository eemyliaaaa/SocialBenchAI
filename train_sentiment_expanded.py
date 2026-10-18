
"""
Train a separate SocialBench AI model using the expanded dataset.
The original training script and model backup remain untouched.
Synthetic examples are included, so evaluation is preliminary.
"""

from pathlib import Path

import joblib
import pandas as pd

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report, accuracy_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline

BASE_DIR = Path(__file__).resolve().parent

DATASET_PATH = BASE_DIR / "sentiment_dataset_expanded.csv"
MODEL_PATH = BASE_DIR / "sentiment_model_expanded.joblib"

LABELS = ["positive", "negative", "neutral"]


def main():
    if not DATASET_PATH.exists():
        raise FileNotFoundError(
            f"Dataset not found: {DATASET_PATH}"
        )

    data = pd.read_csv(DATASET_PATH)

    required_columns = {"comment_text", "sentiment"}
    if not required_columns.issubset(data.columns):
        raise ValueError(
            "Dataset must contain comment_text and sentiment columns."
        )

    data = data.dropna(
        subset=["comment_text", "sentiment"]
    ).copy()

    data["comment_text"] = (
        data["comment_text"].astype(str).str.strip()
    )
    data["sentiment"] = (
        data["sentiment"].astype(str).str.strip().str.lower()
    )

    data = data[data["comment_text"] != ""]

    if not set(data["sentiment"].unique()).issubset(LABELS):
        raise ValueError("Dataset contains unsupported sentiment labels.")

    if data["sentiment"].value_counts().reindex(
        LABELS, fill_value=0
    ).min() < 2:
        raise ValueError(
            "Each sentiment class needs at least two examples."
        )

    X_train, X_test, y_train, y_test = train_test_split(
        data["comment_text"],
        data["sentiment"],
        test_size=0.25,
        random_state=42,
        stratify=data["sentiment"],
    )

    model = Pipeline([
        (
            "tfidf",
            TfidfVectorizer(
                ngram_range=(1, 2),
                sublinear_tf=True,
            ),
        ),
        (
            "classifier",
            LogisticRegression(
                max_iter=1000,
                class_weight="balanced",
                random_state=42,
            ),
        ),
    ])

    model.fit(X_train, y_train)

    predictions = model.predict(X_test)

    print(f"Dataset rows: {len(data)}")
    print(f"Training rows: {len(X_train)}")
    print(f"Test rows: {len(X_test)}")

    print(
        "\nPreliminary evaluation on the held-out split:"
    )
    print(f"Accuracy: {accuracy_score(y_test, predictions):.2%}")

    print(
        classification_report(
            y_test,
            predictions,
            labels=LABELS,
            zero_division=0,
        )
    )

    joblib.dump(model, MODEL_PATH)

    print(f"Expanded model saved to: {MODEL_PATH}")
    print("Original model and backup were not overwritten.")


if __name__ == "__main__":
    main()
