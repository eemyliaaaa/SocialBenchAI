
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
DATASET_PATH = BASE_DIR / "sentiment_dataset_expanded.csv"

data = pd.read_csv(DATASET_PATH)

patterns = {
    "Malay-English mixed": [
        "and", "but", "tak", "sangat", "memang", "pun",
        "je", "lah", "weh", "gila",
    ],
    "Positive experience": [
        "tiptop", "friendly", "smooth", "coming back",
        "repeat", "recommended", "puas hati",
    ],
    "Negative experience": [
        "lambat", "teruk", "kecewa", "salah",
        "tak puas hati", "poor quality", "refund",
    ],
    "Price and quality": [
        "harga", "mahal", "murah", "quality",
        "portion", "worth it", "premium",
    ],
    "Negation and contrast": [
        "tak", "tidak", "belum", "bukan",
        "tapi", "but", "although",
    ],
}

print("DATASET LANGUAGE-COVERAGE CHECK")
print("=" * 45)

for category, keywords in patterns.items():
    matches = data[
        data["comment_text"].astype(str).str.lower().apply(
            lambda text: any(word in text for word in keywords)
        )
    ]

    print(f"\n{category}: {len(matches)} comments")
    print(matches["sentiment"].value_counts().to_string())

print("\nThis is a keyword-based screening, not a language-quality score.")
print("Review actual comments before drawing conclusions.")
