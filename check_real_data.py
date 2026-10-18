
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
CSV_PATH = BASE_DIR / "real_social_media_data.csv"

required_columns = [
    "platform",
    "account_name",
    "post_url",
    "comment_text",
    "collected_at",
    "source_type",
    "sentiment",
]

if not CSV_PATH.exists():
    raise FileNotFoundError(f"File not found: {CSV_PATH}")

data = pd.read_csv(CSV_PATH)

missing_columns = [
    column for column in required_columns
    if column not in data.columns
]

if missing_columns:
    print("Missing columns:", missing_columns)
else:
    print("CSV structure: OK")

print("Rows:", len(data))
print("Columns:", data.columns.tolist())

if data.empty:
    print("\nNo real comments collected yet.")
    print("Next: collect permitted public comments.")
else:
    print("\nComments per platform:")
    print(data["platform"].value_counts(dropna=False).to_string())

    print("\nSource types:")
    print(data["source_type"].value_counts(dropna=False).to_string())

    print("\nSentiment labels:")
    print(data["sentiment"].value_counts(dropna=False).to_string())

print("\nNo files were modified.")
