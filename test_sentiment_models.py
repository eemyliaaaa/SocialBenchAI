"""Tests for the reviewed-data NB/SVM training and Flask model-loading path.

All labels in this file are test fixtures. They are never written to the
project dataset or presented as real model evaluation results.
"""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import app as socialbench
from sentiment_models import (
    MODEL_NAMES,
    _grouped_holdout_split,
    _near_duplicate_groups,
    _score_by_dialect,
    load_active_model,
    load_evaluation_metrics,
    normalize_sentiment_text,
    prepare_labeled_data,
    train_and_evaluate,
)


class SentimentModelWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_root = tempfile.TemporaryDirectory(prefix="socialbench-model-tests-")
        self.root = Path(self.temp_root.name)

    def tearDown(self):
        self.temp_root.cleanup()

    @staticmethod
    def labeled_fixture():
        examples = []
        phrases = {
            "positive": [
                "service memang excellent and staff are kind",
                "makanan sedap and coffee is wonderful",
                "very happy with the friendly service",
                "best experience, will come again",
                "harga berbaloi and quality is great",
                "staff helpful, order sampai cepat",
            ],
            "negative": [
                "service teruk and staff are rude",
                "makanan tak sedap and coffee is cold",
                "very disappointed with the slow service",
                "bad experience, will not come again",
                "harga mahal and quality is poor",
                "staff tak helpful, order sampai lambat",
            ],
            "neutral": [
                "the cafe opens at nine in the morning",
                "menu ada kopi, teh and beberapa makanan",
                "the shop is located near the station",
                "opening hours are listed on the website",
                "cafe ini mempunyai ruang duduk di luar",
                "orders can be placed at the counter",
            ],
        }
        for label, texts in phrases.items():
            for index, text in enumerate(texts):
                examples.append({
                    "comment_text": f"{text} fixture{index}",
                    "sentiment": label,
                })
        return pd.DataFrame(examples)

    def test_preprocessing_handles_missing_urls_spacing_emojis_and_punctuation(self):
        self.assertEqual(normalize_sentiment_text(None), "")
        self.assertEqual(normalize_sentiment_text("  \n  "), "")
        normalized = normalize_sentiment_text(
            "Service memang nice!!! 😍  https://example.test/post  tak best..."
        )
        self.assertIn("URL", normalized)
        self.assertIn("😍", normalized)
        self.assertIn("!!!", normalized)
        self.assertIn("tak best...", normalized)
        self.assertNotIn("  ", normalized)
        self.assertEqual(
            normalize_sentiment_text("Nice https://social.test/post!!! 😍"),
            "Nice URL!!! 😍",
        )

    def test_preprocessing_adds_cautious_malay_variants_and_keeps_meaningful_cues(self):
        sedak = normalize_sentiment_text("Makanan ni sedak doh! 😍")
        negated = normalize_sentiment_text("Servis lambat, tok puas hati.")
        wait_phrase = normalize_sentiment_text("Dok sabar nak datang lagi")

        self.assertEqual(sedak, "Makanan ni sedak sedap doh! 😍")
        self.assertEqual(negated, "Servis lambat, tok tak puas hati.")
        self.assertEqual(wait_phrase, "Dok sabar nak datang lagi")
        self.assertEqual(normalize_sentiment_text(sedak), sedak)
        self.assertEqual(normalize_sentiment_text("Noooo!!! 😭"), "Noo!!! 😭")
        self.assertEqual(normalize_sentiment_text("x sedap, tk puas hati 😡😡😡"),
                         "x tak sedap, tk tak puas hati 😡😡😡")
        self.assertEqual(normalize_sentiment_text("RM1000, table X, 3 x latte"),
                         "RM1000, table X, 3 x latte")

    def test_template_label_column_is_accepted_and_synthetic_source_is_excluded(self):
        frame = pd.DataFrame([
            {"comment_text": "Real reviewed comment", "sentiment_label": "positive", "language_or_dialect": "Rojak", "source": "manual"},
            {"comment_text": "Generated example", "sentiment_label": "negative", "language_or_dialect": "Kelantan Malay", "source": "synthetic"},
        ])
        prepared, summary = prepare_labeled_data(frame)

        self.assertEqual(prepared["comment_text"].tolist(), ["Real reviewed comment"])
        self.assertEqual(prepared["language_or_dialect"].tolist(), ["Rojak"])
        self.assertEqual(summary["excluded_synthetic_rows"], 1)

    def test_near_duplicate_groups_are_kept_separate_from_holdout_partitions(self):
        texts = [
            "The coffee tasted wonderful and the staff were friendly today",
            "The coffee tasted wonderful and staff were friendly today",
            "A lovely meal with kind staff and quick table service",
            "A lovely meal with kind staff and very quick table service",
            "Service was extremely slow and the coffee arrived cold",
            "Service was very slow and the coffee arrived cold",
            "The meal was disappointing and the staff ignored our table",
            "The meal was disappointing and staff ignored our table",
            "The cafe opens at nine and closes after the evening rush",
            "This cafe opens at nine and closes after the evening rush",
            "Menu lists coffee, tea, rice and several noodle dishes",
            "The menu lists coffee, tea, rice and several noodle dishes",
        ]
        labels = [
            "positive", "positive", "positive", "positive",
            "negative", "negative", "negative", "negative",
            "neutral", "neutral", "neutral", "neutral",
        ]

        train_indices, test_indices, group_count = _grouped_holdout_split(texts, labels)
        groups = _near_duplicate_groups(texts)

        self.assertGreaterEqual(group_count, 6)
        self.assertFalse(
            {groups[index] for index in train_indices}
            & {groups[index] for index in test_indices}
        )

    def test_dialect_metrics_use_only_tagged_held_out_rows(self):
        result = _score_by_dialect(
            pd.DataFrame({
                "language_or_dialect": ["Kelantan Malay", "Rojak", "Kelantan Malay"]
            }),
            ["positive", "negative", "negative"],
            ["positive", "negative", "positive"],
        )

        self.assertEqual(result["Kelantan Malay"]["support"], 2)
        self.assertEqual(result["Kelantan Malay"]["accuracy"], 0.5)
        self.assertEqual(sum(map(sum, result["Kelantan Malay"]["confusion_matrix"])), 2)

    def test_known_synthetic_and_unreviewed_rows_are_excluded(self):
        frame = pd.DataFrame([
            {"comment_text": "Good service 👍!!!", "sentiment": "positive", "source_type": "manual", "review_status": "reviewed"},
            {"comment_text": "  good   service 👍!!! ", "sentiment": "positive", "source_type": "manual", "review_status": "approved"},
            {"comment_text": "Makanan sedap", "sentiment": "positive", "source_type": "manual", "review_status": "reviewed"},
            {"comment_text": "Service lambat", "sentiment": "negative", "source_type": "manual", "review_status": "reviewed"},
            {"comment_text": "Kedai buka pukul sembilan", "sentiment": "neutral", "source_type": "manual", "review_status": "reviewed"},
            {"comment_text": "Generated fixture", "sentiment": "positive", "source_type": "synthetic", "review_status": "approved"},
            {"comment_text": "Needs a label review", "sentiment": "positive", "source_type": "manual", "review_status": "needs_review"},
            {"comment_text": "   ", "sentiment": "neutral", "source_type": "manual", "review_status": "reviewed"},
        ])

        prepared, summary = prepare_labeled_data(
            frame,
            known_synthetic_texts=["Generated fixture"],
        )

        self.assertEqual(len(prepared), 4)
        self.assertEqual(summary["excluded_synthetic_rows"], 1)
        self.assertEqual(summary["excluded_unreviewed_rows"], 1)
        self.assertEqual(summary["excluded_empty_text_rows"], 1)
        self.assertEqual(summary["duplicate_rows_removed"], 1)
        self.assertNotIn("Generated fixture", prepared["comment_text"].tolist())

    def test_invalid_labels_and_conflicting_duplicate_labels_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "Unsupported sentiment labels"):
            prepare_labeled_data(pd.DataFrame([
                {"comment_text": "A comment", "sentiment": "mixed"}
            ]))

        with self.assertRaisesRegex(ValueError, "conflicting sentiment labels"):
            prepare_labeled_data(pd.DataFrame([
                {"comment_text": "Same text", "sentiment": "positive"},
                {"comment_text": " same   text ", "sentiment": "negative"},
            ]))

    def test_training_requires_explicit_human_review_confirmation(self):
        with self.assertRaisesRegex(ValueError, "human-reviewed labels"):
            train_and_evaluate(self.root / "does-not-exist.csv")

    def test_model_comparison_shares_holdout_and_optional_bundle_activates_in_flask(self):
        dataset_path = self.root / "reviewed_fixture.csv"
        self.labeled_fixture().to_csv(dataset_path, index=False)
        bundle_path = self.root / "sentiment_models.joblib"
        metrics_path = self.root / "sentiment_model_metrics.json"

        metrics = train_and_evaluate(
            dataset_path,
            confirm_human_reviewed=True,
            activate_model="linear_svc",
            artifact_path=bundle_path,
            metrics_path=metrics_path,
        )

        self.assertEqual(metrics["dataset_rows"], 18)
        self.assertEqual(metrics["train_rows"] + metrics["test_rows"], 18)
        self.assertEqual(metrics["test_rows"], 5)
        self.assertEqual(set(metrics["models"]), set(MODEL_NAMES))
        self.assertEqual(metrics["split_strategy"], "near_duplicate_group_holdout")
        for result in metrics["models"].values():
            for name in ("accuracy", "macro_precision", "macro_recall", "macro_f1"):
                self.assertGreaterEqual(result[name], 0)
                self.assertLessEqual(result[name], 1)
            self.assertEqual(result["classification_report"]["macro avg"]["support"], 5)
            self.assertEqual(
                sum(sum(row) for row in result["confusion_matrix"]), 5
            )
            self.assertEqual(len(result["confusion_matrix"]), 3)

        model, active_name = load_active_model(self.root)
        self.assertEqual(active_name, "linear_svc")
        prediction = model.predict(["service memang excellent and kind 😍"])[0]
        self.assertIn(prediction, {"positive", "negative", "neutral"})
        self.assertIsNotNone(load_evaluation_metrics(self.root))

    def test_activated_model_saves_predictions_through_existing_flask_flow(self):
        dataset_path = self.root / "reviewed_fixture.csv"
        self.labeled_fixture().to_csv(dataset_path, index=False)
        train_and_evaluate(
            dataset_path,
            confirm_human_reviewed=True,
            activate_model="naive_bayes",
            artifact_path=self.root / "sentiment_models.joblib",
            metrics_path=self.root / "sentiment_model_metrics.json",
        )

        original_database = socialbench.DATABASE
        original_base_dir = socialbench.BASE_DIR
        socialbench.DATABASE = self.root / "test.db"
        socialbench.BASE_DIR = self.root
        try:
            with socialbench.app.app_context():
                socialbench.init_db()
                db = socialbench.get_db()
                created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                db.execute(
                    "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    ("Model Test", "model@example.test", "test-hash", created_at),
                )
                cursor = db.execute(
                    """INSERT INTO social_media_data (
                           user_id, platform, competitor_name, business_name, record_type,
                           comment_text, collected_at
                       ) VALUES (1, 'facebook', ?, ?, 'comment', ?, ?)""",
                    (
                        socialbench.MAIN_BUSINESS,
                        socialbench.MAIN_BUSINESS,
                        "Makanan sedap and friendly service 😍",
                        created_at,
                    ),
                )
                record_id = cursor.lastrowid
                db.commit()

                count, error = socialbench._analyse_comment_ids(db, 1, [record_id])
                self.assertIsNone(error)
                self.assertEqual(count, 1)
                saved = db.execute(
                    """SELECT sa.sentiment, sp.model_name
                       FROM sentiment_analysis AS sa
                       JOIN sentiment_predictions AS sp
                         ON sp.social_media_data_id = sa.social_media_data_id
                       WHERE sa.social_media_data_id = ?""",
                    (record_id,),
                ).fetchone()
                self.assertIn(saved["sentiment"], {"positive", "negative", "neutral"})
                self.assertEqual(saved["model_name"], "existing_ml")

                client = socialbench.app.test_client()
                with client.session_transaction() as user_session:
                    user_session["user_id"] = 1
                    user_session["user_name"] = "Model Test"
                    user_session["user_email"] = "model@example.test"
                dashboard = client.get("/dashboard?range=all")
                self.assertEqual(dashboard.status_code, 200)
                self.assertIn(b"Sentiment model comparison", dashboard.data)
                self.assertIn(b"Confusion matrix", dashboard.data)
                self.assertIn(b"Current word TF-IDF + Logistic Regression", dashboard.data)
                self.assertIn(b"Multinomial Naive Bayes", dashboard.data)
                self.assertIn(b"Linear SVM", dashboard.data)
                self.assertIn(b"reviewed_fixture.csv", dashboard.data)
        finally:
            socialbench.DATABASE = original_database
            socialbench.BASE_DIR = original_base_dir

    def test_flask_normalizes_model_input_without_changing_stored_comment(self):
        original_database = socialbench.DATABASE
        original_base_dir = socialbench.BASE_DIR
        socialbench.DATABASE = self.root / "normalization.db"
        socialbench.BASE_DIR = self.root
        observed = []

        class RecordingModel:
            def predict(self, texts):
                observed.extend(texts)
                return ["positive"] * len(texts)

        try:
            with socialbench.app.app_context():
                socialbench.init_db()
                db = socialbench.get_db()
                created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                db.execute(
                    "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    ("Model Test", "normalize@example.test", "test-hash", created_at),
                )
                original_text = "Makanan ni sedak doh! 😍"
                cursor = db.execute(
                    """INSERT INTO social_media_data (
                           user_id, platform, competitor_name, business_name,
                           record_type, comment_text, collected_at
                       ) VALUES (1, 'instagram', ?, ?, 'comment', ?, ?)""",
                    (
                        socialbench.MAIN_BUSINESS,
                        socialbench.MAIN_BUSINESS,
                        original_text,
                        created_at,
                    ),
                )
                comment_id = cursor.lastrowid
                db.commit()

                with patch.object(socialbench, "has_prediction_model", return_value=True), patch.object(
                    socialbench,
                    "load_active_model",
                    return_value=(RecordingModel(), "test-model"),
                ):
                    count, error = socialbench._analyse_comment_ids(db, 1, [comment_id])

                self.assertIsNone(error)
                self.assertEqual(count, 1)
                self.assertEqual(observed, ["Makanan ni sedak sedap doh! 😍"])
                stored = db.execute(
                    "SELECT comment_text FROM social_media_data WHERE id = ?",
                    (comment_id,),
                ).fetchone()["comment_text"]
                self.assertEqual(stored, original_text)
        finally:
            socialbench.DATABASE = original_database
            socialbench.BASE_DIR = original_base_dir


if __name__ == "__main__":
    unittest.main()
