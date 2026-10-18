
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_PATH = BASE_DIR / "synthetic_sentiment_examples.csv"

# Illustrative synthetic examples for pipeline development.
# These are not genuine customer comments.
examples = [
    # Positive
    ("Makanan sedap gila, will come again!", "positive"),
    ("Service memang tiptop, staff sangat friendly.", "positive"),
    ("Harga berbaloi dengan portion yang dapat.", "positive"),
    ("Coffee dia nice sangat, love it!", "positive"),
    ("Tempat cantik and suasana sangat cozy.", "positive"),
    ("Memang puas hati dengan service hari ni.", "positive"),
    ("Rasa dia best, recommended sangat!", "positive"),
    ("Fast service, makanan pun fresh.", "positive"),
    ("Staff helpful and order sampai cepat.", "positive"),
    ("Sedap weh 😍 confirm repeat lagi.", "positive"),

    # Negative
    ("Makanan lambat sangat sampai, kecewa betul.", "negative"),
    ("Service teruk and staff tak friendly.", "negative"),
    ("Mahal sangat but portion sikit je.", "negative"),
    ("Coffee dah sejuk masa sampai.", "negative"),
    ("Order salah, tunggu lama pulak tu.", "negative"),
    ("Rasa makanan biasa je, tak worth it.", "negative"),
    ("Tempat bising and susah nak relax.", "negative"),
    ("Staff tak layan customer dengan baik.", "negative"),
    ("Packaging bocor, makanan habis tumpah.", "negative"),
    ("Tak puas hati langsung dengan service 😤", "negative"),

    # Neutral
    ("Kedai buka pukul 10 pagi setiap hari.", "neutral"),
    ("Menu ada kopi, teh dan beberapa makanan.", "neutral"),
    ("Order dibuat melalui aplikasi telefon.", "neutral"),
    ("Cafe ni terletak dekat kawasan bandar.", "neutral"),
    ("Ada tempat duduk di dalam dan luar.", "neutral"),
    ("Waktu operasi hari ini sampai pukul 9 malam.", "neutral"),
    ("Pembayaran boleh dibuat menggunakan QR.", "neutral"),
    ("Menu baru akan diperkenalkan bulan depan.", "neutral"),
    ("Pesanan dibuat untuk dua orang.", "neutral"),
    ("Cafe menyediakan pilihan minuman panas dan sejuk.", "neutral"),
]

new_data = pd.DataFrame(
    examples,
    columns=["comment_text", "sentiment"]
)

new_data["source_type"] = "synthetic"
new_data["review_status"] = "needs_review"

# Validate before saving.
new_data["comment_text"] = new_data["comment_text"].str.strip()
new_data["sentiment"] = new_data["sentiment"].str.strip().str.lower()

assert new_data["comment_text"].ne("").all()
assert new_data["sentiment"].isin(
    ["positive", "negative", "neutral"]
).all()
assert not new_data["comment_text"].str.lower().duplicated().any()

new_data.to_csv(OUTPUT_PATH, index=False, encoding="utf-8-sig")

print(f"Created: {OUTPUT_PATH.name}")
print(f"Total examples: {len(new_data)}")
print("\nExamples per sentiment:")
print(new_data["sentiment"].value_counts().to_string())
print("\nReview status:")
print("All examples are synthetic and need review.")
print("The original dataset and model were not modified.")
