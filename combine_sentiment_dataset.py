
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent

ORIGINAL_PATH = BASE_DIR / "sentiment_dataset.csv"
SYNTHETIC_PATH = BASE_DIR / "synthetic_sentiment_review.csv"
OUTPUT_PATH = BASE_DIR / "sentiment_dataset_expanded.csv"

original = pd.read_csv(ORIGINAL_PATH)
synthetic = pd.read_csv(SYNTHETIC_PATH)

# Require manual approval before synthetic examples enter training data.
if "review_status" not in synthetic.columns:
    raise ValueError("Missing review_status column.")

approved = synthetic[
    synthetic["review_status"].astype(str).str.strip().str.lower()
    == "approved"
].copy()

# Keep only the two columns required by train_sentiment.py.
original = original[["comment_text", "sentiment"]].copy()
approved = approved[["comment_text", "sentiment"]].copy()

combined = pd.concat([original, approved], ignore_index=True)

combined["comment_text"] = (
    combined["comment_text"].fillna("").astype(str).str.strip()
)
combined["sentiment"] = (
    combined["sentiment"].fillna("").astype(str).str.strip().str.lower()
)

combined = combined[
    combined["comment_text"].ne("")
    & combined["sentiment"].isin(["positive", "negative", "neutral"])
].copy()

# Avoid duplicate comments in the combined dataset.
combined["_normalized"] = combined["comment_text"].str.lower()
combined = combined.drop_duplicates("_normalized", keep="first")
combined = combined.drop(columns="_normalized")

combined.to_csv(OUTPUT_PATH, index=False, encoding="utf-8-sig")

print("Original rows:", len(original))
print("Synthetic examples approved:", len(approved))
print("Combined rows:", len(combined))
print("\nSentiment distribution:")
print(combined["sentiment"].value_counts().to_string())
print("\nSaved:", OUTPUT_PATH.name)
print("Original dataset and model files were not modified.")
