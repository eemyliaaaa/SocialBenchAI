
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
DATASET_PATH = BASE_DIR / "sentiment_dataset_expanded.csv"

data = pd.read_csv(DATASET_PATH)

keywords = [
    "tak",
    "tidak",
    "belum",
    "bukan",
    "tapi",
    "but",
    "although",
    "never",
    "not",
    "no ",
]

mask = data["comment_text"].fillna("").astype(str).str.lower().apply(
    lambda text: any(word in text for word in keywords)
)

review = data.loc[mask, ["comment_text", "sentiment"]].copy()

print("Comments containing negation or contrast")
print("=" * 55)
print("Total:", len(review))
print(review.to_string(index=False))

output_path = BASE_DIR / "negation_comments_for_review.csv"
review.to_csv(output_path, index=False, encoding="utf-8-sig")

print(f"\nSaved review file: {output_path.name}")
print("No dataset or model files were modified.")
