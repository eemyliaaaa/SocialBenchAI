
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent

ORIGINAL_PATH = BASE_DIR / "sentiment_dataset.csv"
SYNTHETIC_PATH = BASE_DIR / "synthetic_sentiment_examples.csv"

original = pd.read_csv(ORIGINAL_PATH)
synthetic = pd.read_csv(SYNTHETIC_PATH)

# Normalize text for duplicate checking.
original_text = set(
    original["comment_text"]
    .dropna()
    .astype(str)
    .str.strip()
    .str.lower()
)

synthetic["comment_text"] = (
    synthetic["comment_text"].fillna("").astype(str).str.strip()
)
synthetic["sentiment"] = (
    synthetic["sentiment"].fillna("").astype(str).str.strip().str.lower()
)

synthetic["duplicate_in_original"] = (
    synthetic["comment_text"].str.lower().isin(original_text)
)

synthetic["valid_label"] = synthetic["sentiment"].isin(
    ["positive", "negative", "neutral"]
)

synthetic["valid_text"] = synthetic["comment_text"].ne("")

print("Original dataset:", len(original))
print("Synthetic examples:", len(synthetic))
print("\nSynthetic label counts:")
print(synthetic["sentiment"].value_counts().to_string())

print("\nValidation summary:")
print("Missing/empty text:", (~synthetic["valid_text"]).sum())
print("Invalid labels:", (~synthetic["valid_label"]).sum())
print("Duplicates within synthetic data:",
      synthetic["comment_text"].str.lower().duplicated().sum())
print("Duplicates in original dataset:",
      synthetic["duplicate_in_original"].sum())

print("\nExamples requiring attention:")
review = synthetic[
    ~synthetic["valid_text"]
    | ~synthetic["valid_label"]
    | synthetic["duplicate_in_original"]
]
print(
    review[["comment_text", "sentiment"]].to_string(index=False)
    if not review.empty
    else "No structural issues or cross-dataset duplicates detected."
)

# Save a review copy; never overwrite the original dataset.
review_path = BASE_DIR / "synthetic_sentiment_review.csv"
synthetic.to_csv(review_path, index=False, encoding="utf-8-sig")
print(f"\nReview file saved: {review_path.name}")
