
from pathlib import Path

import joblib
import pandas as pd
from sklearn.model_selection import train_test_split

BASE_DIR = Path(__file__).resolve().parent

DATASET_PATH = BASE_DIR / "sentiment_dataset_expanded.csv"
ORIGINAL_MODEL_PATH = BASE_DIR / "sentiment_model.joblib"
EXPANDED_MODEL_PATH = BASE_DIR / "sentiment_model_expanded.joblib"

data = pd.read_csv(DATASET_PATH).dropna(
    subset=["comment_text", "sentiment"]
).copy()

data["comment_text"] = data["comment_text"].astype(str).str.strip()
data["sentiment"] = data["sentiment"].astype(str).str.strip().str.lower()
data = data[data["comment_text"] != ""]

_, X_test, _, y_test = train_test_split(
    data["comment_text"],
    data["sentiment"],
    test_size=0.25,
    random_state=42,
    stratify=data["sentiment"],
)

original_model = joblib.load(ORIGINAL_MODEL_PATH)
expanded_model = joblib.load(EXPANDED_MODEL_PATH)

results = pd.DataFrame({
    "comment_text": X_test.values,
    "actual": y_test.values,
    "original_prediction": original_model.predict(X_test),
    "expanded_prediction": expanded_model.predict(X_test),
})

results["original_correct"] = (
    results["actual"] == results["original_prediction"]
)
results["expanded_correct"] = (
    results["actual"] == results["expanded_prediction"]
)

print("Cases where the original model was correct but the expanded model was wrong:")
print(
    results.loc[
        results["original_correct"] & ~results["expanded_correct"],
        ["comment_text", "actual", "original_prediction", "expanded_prediction"],
    ].to_string(index=False)
)

print("\nCases where the expanded model was correct but the original model was wrong:")
print(
    results.loc[
        ~results["original_correct"] & results["expanded_correct"],
        ["comment_text", "actual", "original_prediction", "expanded_prediction"],
    ].to_string(index=False)
)

print("\nNo model or dataset files were modified.")
