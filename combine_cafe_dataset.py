
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent

OLD_DATASET = BASE_DIR / "sentiment_dataset_expanded.csv"
NEW_DATASET = BASE_DIR / "cafe_sentiment_additional_180.csv"
OUTPUT_DATASET = BASE_DIR / "sentiment_dataset_cafe_300.csv"

# Check that both files exist.
for file in [OLD_DATASET, NEW_DATASET]:
    if not file.exists():
        raise FileNotFoundError(f"File not found: {file.name}")

# Read both datasets.
old_data = pd.read_csv(OLD_DATASET)
new_data = pd.read_csv(NEW_DATASET)

required = {"comment_text", "sentiment"}

for name, data in [
    ("Existing dataset", old_data),
    ("New dataset", new_data)
]:
    if not required.issubset(data.columns):
        raise ValueError(f"{name} must contain comment_text and sentiment.")

# Combine datasets.
combined = pd.concat(
    [old_data, new_data],
    ignore_index=True
)

# Clean text and labels.
combined["comment_text"] = (
    combined["comment_text"].fillna("").astype(str).str.strip()
)

combined["sentiment"] = (
    combined["sentiment"].fillna("").astype(str).str.strip().str.lower()
)

combined = combined[
    (combined["comment_text"] != "") &
    (combined["sentiment"].isin(["positive", "negative", "neutral"]))
].copy()

# Check for duplicate comments.
duplicates = combined[
    combined["comment_text"].str.lower().duplicated(keep=False)
]

if not duplicates.empty:
    print("Duplicate comments found:")
    print(duplicates[["comment_text", "sentiment"]].to_string(index=False))
    raise ValueError(
        "Resolve duplicate comments before creating the final dataset."
    )

# Check sentiment balance.
counts = combined["sentiment"].value_counts()

print("\nSentiment distribution:")
print(counts.to_string())

if len(combined) != 300 or any(
    counts.get(label, 0) != 100
    for label in ["positive", "negative", "neutral"]
):
    raise ValueError(
        "Expected exactly 300 comments: 100 per sentiment."
    )

# Save as a new dataset.
combined.to_csv(
    OUTPUT_DATASET,
    index=False,
    encoding="utf-8-sig"
)

print("\nDataset successfully created!")
print(f"Total comments: {len(combined)}")
print(f"Saved as: {OUTPUT_DATASET.name}")
