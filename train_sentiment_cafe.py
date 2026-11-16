
import pandas as pd
import joblib

from pathlib import Path
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix
)

# ==========================================
# 1. FILE PATHS
# ==========================================

BASE_DIR = Path(__file__).resolve().parent

DATASET_PATH = BASE_DIR / "sentiment_dataset_cafe_300.csv"
MODEL_PATH = BASE_DIR / "sentiment_model_cafe.joblib"

# ==========================================
# 2. LOAD DATASET
# ==========================================

print("\nLoading cafe sentiment dataset...")

df = pd.read_csv(DATASET_PATH)

df["comment_text"] = df["comment_text"].astype(str).str.strip()
df["sentiment"] = df["sentiment"].astype(str).str.lower().str.strip()

df = df.dropna(subset=["comment_text", "sentiment"])
df = df[df["comment_text"] != ""]

X = df["comment_text"]
y = df["sentiment"]

print("\nDataset distribution:")
print(y.value_counts())

# ==========================================
# 3. SPLIT DATASET
# ==========================================

X_train, X_test, y_train, y_test = train_test_split(
    X,
    y,
    test_size=0.20,
    random_state=42,
    stratify=y
)

print("\nTraining comments:", len(X_train))
print("Testing comments:", len(X_test))

# ==========================================
# 4. BUILD SENTIMENT MODEL
# ==========================================

model = Pipeline([
    (
        "tfidf",
        TfidfVectorizer(
            ngram_range=(1, 2),
            sublinear_tf=True,
            max_features=10000
        )
    ),
    (
        "classifier",
        LogisticRegression(
            max_iter=2000,
            class_weight="balanced",
            random_state=42
        )
    )
])

# ==========================================
# 5. TRAIN MODEL
# ==========================================

print("\nTraining cafe sentiment model...")

model.fit(X_train, y_train)

print("Training completed!")

# ==========================================
# 6. EVALUATE MODEL
# ==========================================

y_pred = model.predict(X_test)

accuracy = accuracy_score(y_test, y_pred)

print("\n===================================")
print("CAFE SENTIMENT MODEL EVALUATION")
print("===================================")

print(f"\nAccuracy: {accuracy * 100:.2f}%")

print("\nClassification Report:")
print(
    classification_report(
        y_test,
        y_pred,
        labels=["positive", "negative", "neutral"],
        zero_division=0
    )
)

print("\nConfusion Matrix:")
print(
    confusion_matrix(
        y_test,
        y_pred,
        labels=["positive", "negative", "neutral"]
    )
)

# ==========================================
# 7. SAVE MODEL
# ==========================================

joblib.dump(model, MODEL_PATH)

print("\n===================================")
print("MODEL SAVED SUCCESSFULLY!")
print("===================================")

print("Saved as:", MODEL_PATH.name)
print("Original sentiment model remains unchanged.")

# ==========================================
# 8. TEST SAMPLE COMMENTS
# ==========================================

test_comments = [
    "Makanan sangat sedap dan service memang terbaik!",
    "Makanan lambat sampai dan staff kurang mesra.",
    "Cafe ini menyediakan makanan dan minuman."
]

print("\nSample Predictions:")

for comment in test_comments:
    prediction = model.predict([comment])[0]
    probabilities = model.predict_proba([comment])[0]
    confidence = max(probabilities) * 100

    print("\nComment:", comment)
    print("Predicted sentiment:", prediction)
    print(f"Confidence: {confidence:.2f}%")
