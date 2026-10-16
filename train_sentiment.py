"""
Train a starter SocialBench AI sentiment classifier.
The small starter dataset is for pipeline testing only, not research-grade evaluation.
"""
from pathlib import Path
import joblib
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import classification_report
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline

BASE_DIR = Path(__file__).resolve().parent
DATASET_PATH = BASE_DIR / "sentiment_dataset.csv"
MODEL_PATH = BASE_DIR / "sentiment_model.joblib"
LABELS = {"positive", "negative", "neutral"}

def main():
    if not DATASET_PATH.exists():
        raise FileNotFoundError(f"Dataset not found: {DATASET_PATH}")

    data = pd.read_csv(DATASET_PATH)
    required = {"comment_text", "sentiment"}
    if not required.issubset(data.columns):
        raise ValueError("CSV must contain comment_text and sentiment columns.")

    data = data.dropna(subset=["comment_text", "sentiment"]).copy()
    data["comment_text"] = data["comment_text"].astype(str).str.strip()
    data["sentiment"] = data["sentiment"].astype(str).str.strip().str.lower()
    data = data[data["comment_text"] != ""]

    unknown = set(data["sentiment"].unique()) - LABELS
    if unknown:
        raise ValueError(f"Unsupported labels: {sorted(unknown)}")
    if data["sentiment"].value_counts().reindex(LABELS, fill_value=0).min() < 2:
        raise ValueError("Add at least two examples for each sentiment label.")

    X_train, X_test, y_train, y_test = train_test_split(
        data["comment_text"], data["sentiment"],
        test_size=0.25, random_state=42, stratify=data["sentiment"]
    )
    model = Pipeline([
        ("tfidf", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True)),
        ("classifier", LogisticRegression(
            max_iter=1000, class_weight="balanced", random_state=42
        )),
    ])
    model.fit(X_train, y_train)
    predictions = model.predict(X_test)

    print(f"Dataset rows: {len(data)}")
    print(f"Training rows: {len(X_train)} | Test rows: {len(X_test)}")
    print("\nHeld-out starter-set evaluation:")
    print(classification_report(
        y_test, predictions,
        labels=["positive", "negative", "neutral"], zero_division=0
    ))
    joblib.dump(model, MODEL_PATH)
    print(f"\nSaved model to: {MODEL_PATH}")

    samples = [
        "Service memang bagus, thank you!",
        "Barang rosak and seller tak reply.",
        "Kedai buka pukul 10 pagi.",
    ]
    print("\nExample predictions (demonstration only):")
    for comment, label in zip(samples, model.predict(samples)):
        print(f"- {comment} -> {label}")

if __name__ == "__main__":
    main()
