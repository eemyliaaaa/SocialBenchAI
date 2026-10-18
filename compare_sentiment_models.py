
from pathlib import Path

import joblib
import pandas as pd

from sklearn.metrics import accuracy_score, classification_report
from sklearn.model_selection import train_test_split

BASE_DIR = Path(__file__).resolve().parent

DATASET_PATH = BASE_DIR / "sentiment_dataset_expanded.csv"
ORIGINAL_MODEL_PATH = BASE_DIR / "sentiment_model.joblib"
EXPANDED_MODEL_PATH = BASE_DIR / "sentiment_model_expanded.joblib"

data = pd.read_csv(DATASET_PATH).dropna(
    subset=["comment_text", "sentiment"]
)

data["comment_text"] = data["comment_text"].astype(str).str.strip()
data["sentiment"] = data["sentiment"].astype(str).str.strip().str.lower()
data = data[data["comment_text"] != ""]

# Use exactly the same held-out rows for both models.
X_train, X_test, y_train, y_test = train_test_split(
    data["comment_text"],
    data["sentiment"],
    test_size=0.25,
    random_state=42,
    stratify=data["sentiment"],
)

models = {
    "Original model": ORIGINAL_MODEL_PATH,
    "Expanded model": EXPANDED_MODEL_PATH,
}

results = []

for name, path in models.items():
    if not path.exists():
        raise FileNotFoundError(f"Model not found: {path}")

    model = joblib.load(path)
    predictions = model.predict(X_test)

    accuracy = accuracy_score(y_test, predictions)

    results.append({
        "Model": name,
        "Accuracy (%)": round(accuracy * 100, 2),
    })

    print(f"\n{'=' * 50}")
    print(name)
    print(f"Accuracy: {accuracy:.2%}")
    print(
        classification_report(
            y_test,
            predictions,
            labels=["positive", "negative", "neutral"],
            zero_division=0,
        )
    )

print("\nAccuracy comparison")
print(pd.DataFrame(results).to_string(index=False))
print("\nNo model files were modified.")
