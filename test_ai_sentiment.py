"""Regression tests for local sentiment analysis and authenticated data flows."""

import csv
import io
import json
import re
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import app as socialbench


CSV_COLUMNS = [
    "platform", "business_name", "business_type", "account_name", "post_url",
    "comment_text", "likes", "shares", "views", "collected_at",
    "source_type", "sentiment", "comment_id", "post_id",
    "comment_published_at", "post_published_at",
]


def make_dataset_csv(rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(CSV_COLUMNS)
    writer.writerows(rows)
    return output.getvalue().encode("utf-8")


class AISentimentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_database = socialbench.DATABASE
        cls.temp_root = tempfile.TemporaryDirectory(prefix="socialbench-ai-tests-")
        socialbench.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        socialbench.DATABASE = cls.original_database
        cls.temp_root.cleanup()

    def setUp(self):
        self.database = Path(self.temp_root.name) / f"{self._testMethodName}.db"
        socialbench.DATABASE = self.database
        with socialbench.app.app_context():
            socialbench.init_db()
            db = socialbench.get_db()
            created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.executemany(
                """INSERT INTO users (name, email, password_hash, created_at)
                   VALUES (?, ?, ?, ?)""",
                [
                    ("Test User", "first@example.test", "test-hash", created_at),
                    ("Second User", "second@example.test", "test-hash", created_at),
                ],
            )
            db.executemany('INSERT INTO workspace_identity(user_id,main_business) VALUES (?,?)',[(1,socialbench.MAIN_BUSINESS),(2,socialbench.MAIN_BUSINESS)])
            db.executemany('INSERT INTO workspace_competitors(user_id,name) VALUES (?,?)',[(1,'Lepark Thai'),(2,'Lepark Thai')])
            db.commit()

    def tearDown(self):
        if self.database.exists():
            self.database.unlink()

    def add_comment(self, user_id, text):
        with socialbench.app.app_context():
            db = socialbench.get_db()
            cursor = db.execute(
                """INSERT INTO social_media_data (
                       user_id, platform, competitor_name, business_name, record_type,
                       comment_text, collected_at
                   ) VALUES (?, 'facebook', ?, ?, 'comment', ?, ?)""",
                (
                    user_id,
                    socialbench.MAIN_BUSINESS,
                    socialbench.MAIN_BUSINESS,
                    text,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            db.commit()
            return cursor.lastrowid

    def save_prediction(self, comment_id, user_id, model_name, sentiment):
        with socialbench.app.app_context():
            db = socialbench.get_db()
            saved = socialbench._upsert_sentiment_prediction(
                db,
                social_media_data_id=comment_id,
                user_id=user_id,
                model_name=model_name,
                sentiment=sentiment,
                confidence=0.8,
                explanation="Sentiment regression-test fixture.",
            )
            db.commit()
            return saved

    def logged_in_client(self, user_id=1, name="Test User", email="first@example.test"):
        client = socialbench.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["user_name"] = name
            session["user_email"] = email
        return client

    def test_existing_ml_model_stores_its_prediction(self):
        comment_id = self.add_comment(
            1, "The coffee was delicious and the staff were so kind 😊"
        )
        with socialbench.app.app_context():
            count, error = socialbench._analyse_comment_ids(
                socialbench.get_db(), 1, [comment_id]
            )
            self.assertIsNone(error)
            self.assertEqual(count, 1)
            legacy = socialbench.get_db().execute(
                "SELECT sentiment FROM sentiment_analysis WHERE social_media_data_id = ?",
                (comment_id,),
            ).fetchone()
            prediction = socialbench.get_db().execute(
                """SELECT model_name, sentiment, confidence, analyzed_at
                   FROM sentiment_predictions WHERE social_media_data_id = ?""",
                (comment_id,),
            ).fetchone()
            self.assertIn(legacy["sentiment"], socialbench.SENTIMENT_LABELS)
            self.assertEqual(prediction["model_name"], "existing_ml")
            self.assertEqual(prediction["sentiment"], legacy["sentiment"])
            self.assertIsNotNone(prediction["confidence"])
            self.assertTrue(prediction["analyzed_at"])

    def test_legacy_results_are_migrated_without_removing_them(self):
        comment_id = self.add_comment(1, "Existing labelled comment")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute(
                "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'neutral')",
                (comment_id,),
            )
            db.commit()
            socialbench.init_db()
            legacy = db.execute(
                "SELECT sentiment FROM sentiment_analysis WHERE social_media_data_id = ?",
                (comment_id,),
            ).fetchone()
            migrated = db.execute(
                """SELECT sentiment, model_name, confidence
                   FROM sentiment_predictions WHERE social_media_data_id = ?""",
                (comment_id,),
            ).fetchone()
            self.assertEqual(legacy["sentiment"], "neutral")
            self.assertEqual(migrated["model_name"], "existing_ml")
            self.assertEqual(migrated["sentiment"], "neutral")
            self.assertIsNone(migrated["confidence"])

    def test_dashboard_login_registration_and_profile_still_render(self):
        client = socialbench.app.test_client()
        login_page = client.get("/login")
        self.assertEqual(login_page.status_code, 200)

        registration = client.post(
            "/register",
            data={
                "name": "New Test User",
                "email": "new@example.test",
                "password": "ValidPass123!",
                "terms": "on",
            },
            follow_redirects=True,
        )
        self.assertEqual(registration.status_code, 200)
        self.assertIn(b"Set up your workspace", registration.data)
        with client.session_transaction() as state: token=state['workspace_setup_csrf']
        registration=client.post('/workspace-setup',data=dict(csrf_token=token,main_business=socialbench.MAIN_BUSINESS),follow_redirects=True)
        self.assertIn(b"Your workspace is ready", registration.data)
        self.assertNotIn(b"AI Model Comparison", registration.data)
        self.assertIn(b"import a CSV", registration.data)

        with client.session_transaction() as session:
            registered_user_id = session["user_id"]
        comment_id = self.add_comment(
            registered_user_id, "A real comment for the dashboard"
        )
        self.save_prediction(
            comment_id, registered_user_id, "existing_ml", "positive"
        )
        populated_dashboard = client.get("/dashboard")
        self.assertEqual(populated_dashboard.status_code, 200)
        self.assertNotIn(b"AI Model Comparison", populated_dashboard.data)
        self.assertNotIn(b"OpenAI", populated_dashboard.data)

        profile = client.get("/profile")
        self.assertEqual(profile.status_code, 200)
        self.assertIn(b"My Profile", profile.data)

        client.post("/logout", follow_redirects=True)
        signed_in = client.post(
            "/login",
            data={"email": "new@example.test", "password": "ValidPass123!"},
            follow_redirects=True,
        )
        self.assertEqual(signed_in.status_code, 200)
        self.assertNotIn(b"AI Model Comparison", signed_in.data)

    def test_profile_changes_only_the_signed_in_account(self):
        client = self.logged_in_client()
        page = client.get("/profile?user_id=2")
        self.assertIn(b"Test User", page.data)
        self.assertNotIn(b"second@example.test", page.data)
        self.assertIn(b"Personal Information", page.data)
        self.assertIn(b"Account Settings", page.data)
        self.assertIn(b"Workspace Information", page.data)
        self.assertNotIn(b"<progress", page.data)
        self.assertNotIn(b"Sign-in activity", page.data)
        self.assertEqual(page.data.count(b"data-profile-edit>"), 1)
        with client.session_transaction() as session:
            csrf = session["profile_csrf_token"]

        fields = {
            "action": "update_profile", "name": "Updated User",
            "email": "new-address@example.test", "avatar_color": "#687344",
            "user_id": "2",
        }
        rejected = client.post("/profile", data=fields, follow_redirects=True)
        self.assertIn(b"account form expired", rejected.data)
        duplicate = client.post("/profile", data={**fields, "csrf_token": csrf, "email": "second@example.test"})
        self.assertIn(b"This email address is already in use.", duplicate.data)
        self.assertIn(b'data-open-on-load', duplicate.data)

        saved = client.post("/profile", data={**fields, "csrf_token": csrf}, follow_redirects=True)
        self.assertIn(b"Your profile has been updated.", saved.data)
        self.assertIn(b"new-address@example.test", saved.data)
        with client.session_transaction() as session:
            self.assertEqual(session["user_email"], "new-address@example.test")
        with socialbench.app.app_context():
            rows = socialbench.get_db().execute(
                "SELECT name, email, avatar_color FROM users ORDER BY id"
            ).fetchall()
            self.assertEqual(tuple(rows[0]), ("Updated User", "new-address@example.test", "#687344"))
            self.assertEqual(tuple(rows[1]), ("Second User", "second@example.test", "#7A263A"))

    def test_settings_sections_save_independently_and_reset(self):
        client = self.logged_in_client()
        partial_headers = {"X-SocialBench-Partial": "settings"}
        for section in ("account", "appearance", "security", "data", "analysis", "about", "notifications"):
            page = client.get(f"/settings?section={section}")
            self.assertEqual(page.status_code, 200)
            self.assertIn(f'href="/settings?section={section}" aria-current="page"'.encode(), page.data)
            fragment = client.get(f"/settings?section={section}", headers=partial_headers)
            self.assertEqual(fragment.headers["X-SocialBench-Panel"], "settings")
            self.assertIn("no-store", fragment.headers["Cache-Control"])
            self.assertIn(f'data-settings-section="{section}"'.encode(), fragment.data)
            self.assertNotIn(b"<html", fragment.data)
        self.assertIn(b'aria-label="Collection activity"', page.data)
        self.assertIn(b'data-settings-section="analysis"', client.get("/settings?section=general").data)
        guest = socialbench.app.test_client()
        self.assertEqual(guest.get("/settings?section=data", headers=partial_headers).status_code, 302)
        self.assertEqual(guest.post("/settings?section=analysis").status_code, 302)
        with client.session_transaction() as session:
            csrf = session["settings_csrf_token"]

        unsaved = client.post("/settings?section=appearance", data={
            "csrf_token": "invalid", "sidebar_density": "compact",
        }, follow_redirects=True)
        self.assertIn(b"Your settings form expired", unsaved.data)
        self.assertIn(b'data-sidebar-density="comfortable"', unsaved.data)
        client.post("/settings?section=general", data={
            "csrf_token": csrf, "date_format": "YYYY-MM-DD", "default_platform": "instagram",
            "default_sentiment": "negative", "report_export_format": "csv",
        })
        saved = client.post("/settings?section=appearance", data={
            "csrf_token": csrf, "theme_mode": "light", "theme_color": "pastel",
            "sidebar_density": "compact",
        }, follow_redirects=True)
        self.assertIn(b"SocialBench AI uses the light lavender theme", saved.data)
        self.assertIn(b'data-sidebar-density="compact"', saved.data)
        self.add_comment(1, "Saved feedback makes dashboard filters available")
        returning = self.logged_in_client()
        dashboard = returning.get("/dashboard").data
        self.assertIn(b'data-sidebar-density="compact"', dashboard)
        self.assertRegex(dashboard, rb'<option value="negative"\s+selected>Negative</option>')
        explicit_filter = returning.get("/dashboard?sentiment=positive").data
        self.assertRegex(explicit_filter, rb'<option value="positive"\s+selected>Positive</option>')
        other = self.logged_in_client(2)
        self.assertIn(b'data-sidebar-density="comfortable"', other.get("/dashboard").data)
        invalid = client.post("/settings?section=appearance", data={
            "csrf_token": csrf, "theme_mode": "unsupported",
        }, follow_redirects=True)
        self.assertIn(b"Choose a valid value for theme mode", invalid.data)
        with socialbench.app.app_context():
            preferences = socialbench.get_user_preferences(1)
            self.assertEqual(preferences["date_format"], "YYYY-MM-DD")
            self.assertEqual(preferences["default_platform"], "instagram")
            self.assertEqual(preferences["theme_mode"], "light")
            self.assertEqual(preferences["theme_color"], "pastel")
            self.assertEqual(preferences["report_export_format"], "csv")
            self.assertEqual(socialbench.get_user_preferences(2), socialbench.DEFAULT_USER_PREFERENCES)

        reset = client.post("/settings?section=general", data={
            "csrf_token": csrf, "action": "reset",
        }, follow_redirects=True)
        self.assertIn(b"preferences have been reset", reset.data)
        self.assertIn(b'data-date-format="DD/MM/YYYY"', reset.data)
        with socialbench.app.app_context():
            self.assertEqual(socialbench.get_user_preferences(1), socialbench.DEFAULT_USER_PREFERENCES)

    def test_settings_data_counts_only_current_users_saved_records_and_completed_analyses(self):
        analysed = self.add_comment(1, "An analysed comment")
        self.add_comment(1, "A pending comment")
        self.add_comment(2, "Another user's comment")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute(
                "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'positive')",
                (analysed,),
            )
            db.execute(
                """INSERT INTO social_media_data (
                       user_id, platform, competitor_name, business_name, record_type, collected_at
                   ) VALUES (1, 'instagram', 'Lepark Thai', 'Lepark Thai', 'post', '2026-11-11')"""
            )
            db.commit()

        page = self.logged_in_client().get("/settings?section=data&user_id=2")
        self.assertEqual(page.status_code, 200)
        for key, count in (("records", 3), ("posts", 1), ("comments", 2), ("analysed", 1)):
            self.assertIn(f'data-settings-count="{key}">{count}</dd>'.encode(), page.data)
        panel = page.data.split(b'id="settings-panel"', 1)[1]
        self.assertIn(b"Lepark Thai", panel)
        self.assertIn(b"Instagram", panel)
        self.assertIn(b"Suwarin Jinda Cafe", panel)
        self.assertIn(b"Facebook", panel)
        other = self.logged_in_client(2).get("/settings?section=data").data
        self.assertIn(b'data-settings-count="records">1</dd>', other)
        self.assertIn(b'data-settings-count="analysed">0</dd>', other)

    def test_security_updates_the_existing_password_hash(self):
        old_password = "OldPassword123!"
        new_password = "NewPassword123!"
        old_hash = socialbench.generate_password_hash(old_password)
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute("UPDATE users SET password_hash = ? WHERE id = 1", (old_hash,))
            db.commit()

        client = self.logged_in_client()
        self.assertIn(b"Change password", client.get("/settings?section=security").data)
        with client.session_transaction() as session:
            csrf = session["profile_csrf_token"]
        fields = {
            "action": "change_password", "csrf_token": csrf, "current_password": old_password,
            "new_password": new_password, "confirm_password": new_password, "return_to": "profile",
        }
        wrong = client.post("/profile", data={**fields, "current_password": "incorrect"}, follow_redirects=True)
        self.assertIn(b"Your current password is incorrect", wrong.data)
        self.assertIn(b'id="profile-password" open', wrong.data)
        mismatch = client.post("/profile", data={**fields, "confirm_password": "Different123!"}, follow_redirects=True)
        self.assertIn(b"The new passwords do not match", mismatch.data)
        updated = client.post("/profile", data=fields, follow_redirects=True)
        self.assertIn(b"Your password has been changed successfully", updated.data)
        with socialbench.app.app_context():
            password_row = socialbench.get_db().execute(
                "SELECT password_hash, password_updated_at FROM users WHERE id = 1"
            ).fetchone()
            current_hash = password_row["password_hash"]
            self.assertIsNotNone(password_row["password_updated_at"])
            self.assertNotEqual(current_hash, new_password)
            self.assertFalse(socialbench.check_password_hash(current_hash, old_password))
            self.assertTrue(socialbench.check_password_hash(current_hash, new_password))
        client.post("/logout")
        response = client.post("/login", data={
            "email": "first@example.test", "password": new_password,
        })
        self.assertTrue(response.location.endswith("/dashboard"))

    def test_profile_photo_is_validated_reencoded_and_owner_scoped(self):
        from PIL import Image

        client = self.logged_in_client()
        first = client.get("/profile?edit=1")
        self.assertIn(b"Upload profile photo", first.data)
        self.assertNotIn(b'<img src="/profile/photo"', first.data)
        self.assertIn(b'method="post" action="/profile" enctype="multipart/form-data"', first.data)
        with client.session_transaction() as user_session:
            token = user_session["profile_csrf_token"]
        fields = {
            "action": "update_profile", "csrf_token": token, "name": "Test User",
            "email": "first@example.test", "avatar_color": "#7A263A",
        }
        payload = io.BytesIO()
        Image.new("RGBA", (10, 20), (100, 133, 245, 180)).save(payload, "PNG")
        trailer = b"non-image content"
        photo = client.post("/profile?user_id=2", data={
            **fields, "avatar_image": (io.BytesIO(payload.getvalue() + trailer), "avatar.png"),
        }, follow_redirects=True)
        self.assertIn(b'<img src="/profile/photo"', photo.data)
        image_response = client.get("/profile/photo?user_id=2")
        self.assertEqual(image_response.content_type, "image/jpeg")
        self.assertEqual(image_response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(image_response.headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn(trailer, image_response.data)
        with Image.open(io.BytesIO(image_response.data)) as image:
            self.assertEqual(image.size, (384, 384))
        self.assertEqual(self.logged_in_client(2).get("/profile/photo?user_id=1").status_code, 404)
        self.assertEqual(socialbench.app.test_client().get("/profile/photo").status_code, 302)

        for filename, contents, message in (
            ("avatar.exe", payload.getvalue(), b"Choose a JPG, PNG, or WebP photo"),
            ("avatar.png", b"this is an invalid PNG", b"not a readable JPG, PNG, or WebP photo"),
            ("avatar.png", b"x" * (socialbench.PROFILE_PHOTO_LIMIT + 1), b"2 MB or smaller"),
        ):
            rejected = client.post("/profile", data={**fields, "avatar_image": (io.BytesIO(contents), filename)})
            self.assertIn(message, rejected.data)
            self.assertEqual(client.get("/profile/photo").data, image_response.data)

        removed = client.post("/profile", data={**fields, "remove_avatar": "1"}, follow_redirects=True)
        self.assertNotIn(b'<img src="/profile/photo"', removed.data)
        self.assertEqual(client.get("/profile/photo").status_code, 404)

    def test_profile_preferences_control_dashboard_defaults_and_header_activity(self):
        client = self.logged_in_client()
        self.add_comment(1, "A saved record for the workspace activity menu")
        profile_page = client.get("/profile")
        self.assertIn(b"Workspace Information", profile_page.data)
        self.assertIn(b"Suwarin Jinda Cafe", profile_page.data)
        self.assertNotIn(b"Available platforms", profile_page.data)
        self.assertIn(b"Facebook comment", profile_page.data)
        with client.session_transaction() as user_session:
            token = user_session["settings_csrf_token"]
        preference_result = client.post("/settings?section=general", data={
            "return_to": "profile", "csrf_token": token, "date_format": "YYYY-MM-DD",
            "default_platform": "tiktok", "default_business": "Lepark Thai",
        })
        self.assertTrue(preference_result.location.endswith("/profile?notice=preferences#profile-preferences"))
        self.assertIn(b'data-date-format="YYYY-MM-DD"', client.get("/profile").data)
        self.assertIn(b'value="Lepark Thai" selected', client.get("/dashboard").data)
        self.assertIn(b'value="tiktok" selected', client.get("/reports").data)

        notify = {"return_to": "profile", "csrf_token": token, "notify_data_collection": "0"}
        updated = client.post("/settings?section=notifications", data=notify)
        self.assertTrue(updated.location.endswith("/profile?notice=notifications#profile-notifications"))
        profile_hidden = client.get("/profile")
        self.assertIn(b"Collection activity is turned off", profile_hidden.data)
        bell, activity_menu = profile_hidden.data.split(b'class="workspace-menu workspace-activity-menu"', 1)
        self.assertNotIn(b"Collection activity is turned off", bell)
        self.assertIn(b"Collection activity is turned off", activity_menu)
        self.assertNotIn(b"Facebook comment", profile_hidden.data)
        client.post("/settings?section=notifications", data={**notify, "notify_data_collection": "1"})
        self.assertIn(b"Facebook comment", client.get("/profile").data)
        with socialbench.app.app_context():
            self.assertEqual(socialbench.get_user_preferences(1)["date_format"], "YYYY-MM-DD")
            self.assertEqual(socialbench.get_user_preferences(2), socialbench.DEFAULT_USER_PREFERENCES)

    def test_profile_export_contains_only_the_authenticated_account(self):
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.executemany(
                """INSERT INTO login_activity (user_id, logged_in_at, device, browser)
                   VALUES (?, '2026-11-11T12:00:00+00:00', 'desktop', ?)""",
                [(1, "First Browser"), (2, "Second Browser")],
            )
            db.commit()
        client = self.logged_in_client()
        response = client.get("/profile/export?user_id=2")
        self.assertEqual(response.mimetype, "application/json")
        self.assertIn('attachment; filename="socialbench-account.json"', response.headers["Content-Disposition"])
        self.assertEqual(response.get_json()["account"]["email"], "first@example.test")
        self.assertIn(b"First Browser", response.data)
        history = client.get("/settings?section=security")
        self.assertIn(b"First Browser", history.data)
        self.assertNotIn(b"Second Browser", history.data)
        self.assertNotIn(b"First Browser", client.get("/profile").data)
        for disallowed in (b"second@example.test", b"Second Browser", b"password_hash", b"test-hash", b"token_hash"):
            self.assertNotIn(disallowed, response.data)
        self.assertEqual(socialbench.app.test_client().get("/profile/export").status_code, 302)

    def test_retired_external_sentiment_route_is_unavailable(self):
        client = self.logged_in_client()
        response = client.get("/sentiment-analysis")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"OpenAI", response.data)
        self.assertNotIn(b"modelComparisonChart", response.data)
        self.assertEqual(
            client.post("/sentiment-analysis/openai").status_code, 404
        )

    def test_authenticated_pages_and_exports_render(self):
        client = self.logged_in_client()
        paths = [
            "/dashboard?range=7&platform=facebook",
            "/data-collection",
            "/sentiment-analysis",
            "/competitor-benchmarking",
            "/reports",
            "/profile",
            "/settings",
            "/data-collection/export",
            "/data-collection/master.csv",
            "/data-collection/template",
            "/reports/export-csv",
        ]
        for path in paths:
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)

        csv_template = client.get("/data-collection/template")
        template_headers = next(csv.reader(io.StringIO(csv_template.get_data(as_text=True).lstrip("\ufeff"))))
        self.assertEqual(template_headers, CSV_COLUMNS)

        empty_benchmark = client.get("/competitor-benchmarking")
        self.assertEqual(empty_benchmark.status_code, 200)
        for business in ("Suwarin Jinda Cafe", "Lepark Thai Street Food"):
            self.assertIn(business.encode(), empty_benchmark.data)
        self.assertIn(b"Start your first business comparison", empty_benchmark.data)
        self.assertEqual(empty_benchmark.data.count(b'class="competitor-data-row"'), 0)

        collection_page = client.get("/data-collection").get_data(as_text=True)
        self.assertIn("Upload Main Business Dataset", collection_page)
        self.assertIn("Preview file", collection_page)
        self.assertIn("Import CSV", collection_page)
        self.assertIn('id="csvImportForm-main"', collection_page)
        self.assertIn(b'id="csvImportForm-competitors"', empty_benchmark.data)
        for old_feature in ("csvImportForm-competitors", "csvImportForm-combined", "Master CSV dataset",
                            "CSV import history", "Export CSV", "Lepark Thai Street Food"):
            self.assertNotIn(old_feature, collection_page)

        rules = [rule.rule.lower() for rule in socialbench.app.url_map.iter_rules()]
        self.assertFalse(any("apify" in rule for rule in rules))

    def test_manual_collection_saves_posts_and_analyzes_comments_on_every_platform(self):
        client = self.logged_in_client()
        master_path = Path(self.temp_root.name) / "manual-platforms.csv"
        links = {
            "facebook": "https://www.facebook.com/cafe/posts/123",
            "instagram": "https://www.instagram.com/p/CafeExample/",
            "tiktok": "https://www.tiktok.com/@cafe/video/123456789",
        }
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path):
            client.get("/data-collection")
            with client.session_transaction() as session:
                token = session["collection_history_csrf_token"]
            for platform, link in links.items():
                for kind in ("post", "comment"):
                    response = client.post("/data-collection", data={
                        "action": "save_manual", "csrf_token": token,
                        "platform": platform, "kind": kind, "post_url": link,
                        "business_name": socialbench.MAIN_BUSINESS,
                        "account_name": "Cafe page", "text": f"Original {platform} {kind}",
                        "post_id": f"{platform}-post", "likes": "0", "views": "83",
                        "post_published_at": "2026-11-09" if platform == "tiktok" else "",
                    }, follow_redirects=True)
                    self.assertIn(f"{kind.title()} saved.".encode(), response.data)

        with socialbench.app.app_context():
            records = socialbench.get_db().execute(
                """SELECT sm.*, sa.sentiment FROM social_media_data AS sm
                   LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
                   ORDER BY sm.id"""
            ).fetchall()
            self.assertEqual(len(records), 6)
            self.assertTrue(all(row["created_at"] and row["collected_at"] for row in records))
            self.assertTrue(all(row["shares"] is None and row["likes"] == 0 for row in records))
            self.assertTrue(all(row["sentiment"] in socialbench.SENTIMENT_LABELS for row in records))
            self.assertEqual(records[-1]["business_name"], socialbench.MAIN_BUSINESS)
            self.assertIsNone(records[-1]["published_at"])
            self.assertEqual(records[-1]["post_published_at"], "2026-11-09")
            self.assertEqual(records[-2]["published_at"], "2026-11-09")
            self.assertIsNone(records[0]["published_at"])
            collected_day = records[-1]["collected_at"][:10]

        query = f"?scope=all&platform=tiktok&kind=comment&from_date={collected_day}&q=Original"
        page = client.get("/data-collection" + query)
        self.assertEqual(page.data.count(b'class="collection-comment-row"'), 1)
        exported = client.get("/data-collection/export" + query)
        exported_rows = list(csv.DictReader(io.StringIO(exported.get_data(as_text=True).lstrip("\ufeff"))))
        self.assertEqual(len(exported_rows), 1)
        self.assertEqual(exported_rows[0]["post_published_at"], "2026-11-09")
        self.assertEqual(exported_rows[0]["comment_published_at"], "")
        dashboard = client.get("/dashboard?range=all")
        self.assertRegex(dashboard.get_data(as_text=True), r"Total records</span>\s*<strong>6</strong>")
        for path in ("/dashboard", "/competitor-benchmarking", "/sentiment-analysis", "/reports"):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"TikTok", response.data)

    def test_manual_collection_validation_deduplication_and_edit_ownership(self):
        owner = self.logged_in_client()
        other = self.logged_in_client(2, "Second User", "second@example.test")
        master_path = Path(self.temp_root.name) / "manual-changes.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path):
            owner.get("/competitor-benchmarking")
            other.get("/competitor-benchmarking")
            with owner.session_transaction() as session:
                token = session["collection_history_csrf_token"]
            with other.session_transaction() as session:
                other_token = session["collection_history_csrf_token"]
            fields = {
                "action": "save_manual", "csrf_token": token, "business_name": "Lepark Thai Street Food",
                "kind": "comment", "platform": "instagram", "post_url": "https://www.instagram.com/p/CafeExample/",
                "account_name": "Cafe", "text": "Original comment", "likes": "1", "comment_id": "123",
            }
            for updates, message in (
                ({"post_url": "https://www.tiktok.com/@cafe/video/123"}, b"match the selected social-media platform"),
                ({"likes": "-1"}, b"likes cannot be negative"),
                ({"text": "", "comment_id": ""}, b"Enter the customer comment"),
                ({"csrf_token": ""}, b"collection form expired"),
            ):
                result = owner.post("/competitor-benchmarking", data={**fields, **updates}, follow_redirects=True)
                self.assertIn(message, result.data)
            self.assertIn(b"Comment saved.", owner.post("/competitor-benchmarking", data=fields, follow_redirects=True).data)
            dupe = owner.post("/competitor-benchmarking", data={
                **fields, "post_url": fields["post_url"] + "?igsh=tracker",
            }, follow_redirects=True)
            self.assertIn(b"A matching record already exists", dupe.data)
            denied = other.post("/competitor-benchmarking/1/edit", data={**fields, "csrf_token": other_token}, follow_redirects=True)
            self.assertIn(b"This record could not be found", denied.data)
            denied = other.post("/competitor-benchmarking/1/delete", data={"csrf_token": other_token}, follow_redirects=True)
            self.assertIn(b"This record could not be found", denied.data)

            with socialbench.app.app_context():
                first = socialbench.get_db().execute(
                    "SELECT created_at, collected_at FROM social_media_data WHERE id=1"
                ).fetchone()
            edited = owner.post("/competitor-benchmarking/1/edit", data={
                **fields, "text": "Updated customer comment", "likes": "4",
            }, follow_redirects=True)
            self.assertIn(b"Comment updated.", edited.data)
            with socialbench.app.app_context():
                db = socialbench.get_db()
                record = db.execute(
                    "SELECT created_at, collected_at, business_name, comment_text, likes FROM social_media_data WHERE id=1"
                ).fetchone()
                self.assertEqual(tuple(record[:2]), tuple(first))
                self.assertEqual(tuple(record[2:]), ("Lepark Thai", "Updated customer comment", 4))
            self.assertIn(b"Record deleted.", owner.post(
                "/competitor-benchmarking/1/delete", data={"csrf_token": token}, follow_redirects=True,
            ).data)
            with socialbench.app.app_context():
                db = socialbench.get_db()
                self.assertEqual(db.execute("SELECT COUNT(*) FROM social_media_data").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sentiment_analysis").fetchone()[0], 0)

    def test_saved_records_paginate_across_collection_sources(self):
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.executemany(
                """INSERT INTO social_media_data
                   (user_id, platform, business_name, competitor_name, source_type,
                    record_type, comment_text, collected_at)
                   VALUES (1, 'facebook', ?, ?, ?, 'comment', ?, '2026-11-15')""",
                [
                    (socialbench.MAIN_BUSINESS, socialbench.MAIN_BUSINESS, source, f"Comment {i}")
                    for i, source in enumerate(["manual", "csv_import", "apify"] * 5)
                ],
            )
            db.commit()
        client = self.logged_in_client()
        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "paged.csv"):
            first_page = client.get("/data-collection?platform=facebook&from_date=2026-11-15&to_date=2026-11-15")
            second_page = client.get("/data-collection?platform=facebook&page=2")
            third_page = client.get("/data-collection?platform=facebook&page=300")
        self.assertEqual(first_page.data.count(b'class="collection-comment-row"'), 10)
        self.assertEqual(second_page.data.count(b'class="collection-comment-row"'), 5)
        self.assertEqual(third_page.data.count(b'class="collection-comment-row"'), 5)
        self.assertIn(b"Page 2 of 2", second_page.data)
        self.assertIn(b"CSV import", first_page.data)
        first_table = first_page.data.split(b'workspace-record-table">', 1)[1].split(b"</table>", 1)[0]
        second_table = second_page.data.split(b'workspace-record-table">', 1)[1].split(b"</table>", 1)[0]
        self.assertIn(b"Comment 14", first_table)
        self.assertNotIn(b"Comment 14", second_table)

    def test_csv_import_preview_and_save(self):
        client = self.logged_in_client()
        content = make_dataset_csv([[
            "facebook", "Suwarin Jinda Cafe", "cafe", "testcafe",
            "https://www.facebook.com/testcafe/posts/post-1",
            "CSV import check", "", "", "", "2026-10-01T10:00:00Z",
            "comment", "",
        ]])
        master_path = Path(self.temp_root.name) / f"{self._testMethodName}.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path):
            with socialbench.app.app_context():
                existing_count = socialbench.get_db().execute(
                    "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1"
                ).fetchone()[0]
            preview = client.post(
                "/data-collection/import-preview",
                data={"data_file": (io.BytesIO(content), "sample.csv")},
                content_type="multipart/form-data",
            )
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json["valid_count"], 1)
            self.assertEqual(preview.json["error_count"], 0)
            self.assertEqual(preview.json["total_rows"], 1)
            self.assertEqual(preview.json["invalid_count"], 0)
            self.assertEqual(preview.json["columns"][0], "platform")
            self.assertEqual(preview.json["preview_rows"][0]["comment_text"], "CSV import check")
            self.assertEqual(preview.json["unsupported_columns"], [])

            with socialbench.app.app_context():
                self.assertEqual(
                    socialbench.get_db().execute(
                        "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1"
                    ).fetchone()[0],
                    existing_count,
                    "Preview must never insert into SQLite.",
                )

            imported = client.post(
                "/data-collection",
                data={
                    "action": "import_file",
                    "data_file": (io.BytesIO(content), "sample.csv"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertEqual(imported.status_code, 200)
            dashboard = client.get("/dashboard?range=all")
            self.assertEqual(dashboard.status_code, 200)
            self.assertRegex(
                dashboard.get_data(as_text=True),
                r"Total posts collected</span>\s*<strong>0</strong>",
            )
            self.assertRegex(
                dashboard.get_data(as_text=True),
                r"Total comments</span>\s*<strong>1</strong>",
            )
            collection_page = client.get("/data-collection?range=all")
            self.assertEqual(collection_page.status_code, 200)
            self.assertIn(b"CSV import check", collection_page.data)
            with master_path.open(encoding="utf-8-sig", newline="") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 1)

        with socialbench.app.app_context():
            rows = socialbench.get_db().execute(
                """SELECT sm.platform, sm.record_type, sm.comment_text,
                          sm.likes, sm.shares, sm.source_type, sm.post_caption,
                          sm.collected_at, sa.sentiment, sp.model_name
                   FROM social_media_data AS sm
                   LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
                   LEFT JOIN sentiment_predictions AS sp ON sp.social_media_data_id = sm.id
                   WHERE sm.user_id = 1 ORDER BY sm.id"""
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                [(row["platform"], row["record_type"], row["comment_text"]) for row in rows],
                [("facebook", "comment", "CSV import check")],
            )
            self.assertIsNone(rows[0]["likes"])
            self.assertIsNone(rows[0]["shares"])
            self.assertIsNone(rows[0]["post_caption"])
            self.assertTrue(rows[0]["collected_at"].startswith("2026-10-01T10:00:00"))
            self.assertIn(rows[0]["sentiment"], socialbench.SENTIMENT_LABELS)
            self.assertEqual(rows[0]["model_name"], "existing_ml")

    def test_collection_routes_reject_cross_business_writes_and_oversize_uploads(self):
        client = self.logged_in_client()
        main_id = self.add_comment(1, "Main business scope check")
        client.get("/data-collection")
        with client.session_transaction() as session:
            token = session["collection_history_csrf_token"]
        manual = {"action": "save_manual", "csrf_token": token, "kind": "comment",
                  "platform": "facebook", "text": "Isolated competitor scope check"}
        rival = "Lepark Thai Street Food"
        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "role-routes.csv"):
            wrong_main = client.post("/data-collection", data={**manual, "business_name": rival})
            self.assertIn(b"Data Collection only accepts records for Suwarin Jinda Cafe", wrong_main.data)
            wrong_competitor = client.post("/competitor-benchmarking", data={**manual, "business_name": socialbench.MAIN_BUSINESS})
            self.assertIn(b"Choose a registered competitor", wrong_competitor.data)
            saved = client.post("/competitor-benchmarking", data={**manual, "business_name": rival}, follow_redirects=True)
            self.assertIn(b"Comment saved.", saved.data)

        with socialbench.app.app_context():
            competitor_id = socialbench.get_db().execute(
                "SELECT id FROM social_media_data WHERE business_name = 'Lepark Thai'"
            ).fetchone()[0]
        for endpoint, record_id in (("/data-collection", competitor_id), ("/competitor-benchmarking", main_id)):
            denied_edit = client.get(f"{endpoint}/{record_id}/edit", follow_redirects=True)
            denied_delete = client.post(f"{endpoint}/{record_id}/delete", data={"csrf_token": token}, follow_redirects=True)
            self.assertIn(b"This record could not be found.", denied_edit.data)
            self.assertIn(b"This record could not be found.", denied_delete.data)

        oversized = client.post("/data-collection/import-preview", data={
            "data_file": (io.BytesIO(b"x" * (socialbench.MAX_IMPORT_BYTES + 1)), "large.csv"),
        })
        self.assertEqual(oversized.status_code, 400)
        self.assertIn("5 MB", oversized.json["error"])
        combined = client.post("/data-collection/import-preview", data={
            "dataset_group": "combined", "data_file": (io.BytesIO(b"unused"), "combined.csv"),
        })
        self.assertEqual(combined.status_code, 400)
        self.assertEqual(client.get(f"/data-collection?business={rival}").data.count(b'class="collection-comment-row"'), 1)
        with socialbench.app.app_context():
            self.assertEqual(socialbench.get_db().execute("SELECT COUNT(*) FROM social_media_data").fetchone()[0], 2)

    def test_main_collection_edit_delete_and_coverage_use_saved_records(self):
        client = self.logged_in_client()
        main_id = self.add_comment(1, "Main business review")
        self.save_prediction(main_id, 1, "existing_ml", "positive")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'positive')",
                       (main_id,))
            db.commit()
        self.assertIn(b'data-sa-count="positive">1<', client.get("/sentiment-analysis").data)
        client.get("/data-collection")
        with client.session_transaction() as session:
            token = session["collection_history_csrf_token"]
        edit = f"/data-collection/{main_id}/edit"
        self.assertIn(b"Edit Social Media Record", client.get(edit).data)

        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "main-edit.csv"):
            edited = client.post(edit, data={
                "action": "save_manual", "csrf_token": token, "kind": "comment",
                "platform": "instagram", "text": "Edited main business review",
                "likes": "12", "shares": "0", "comment_published_at": "2026-11-15",
            }, follow_redirects=True)
            self.assertIn(b"Comment updated.", edited.data)
            self.assertIn(b"data-values='[0, 1, 0]'", edited.data)
            self.assertRegex(edited.get_data(as_text=True), r"Total Likes</dt>\s*<dd>12</dd>")
            self.assertRegex(edited.get_data(as_text=True), r"Total Shares</dt>\s*<dd>0</dd>")
            self.assertRegex(edited.get_data(as_text=True), r"Total Views</dt>\s*<dd>—</dd>")
            self.assertIn(b"Missing publication date</dt><dd>0</dd>", edited.data)
            self.assertIn(b"Edited main business review", client.get(
                "/data-collection?platform=instagram&published_from=2026-11-15&published_to=2026-11-15"
            ).data)
            sentiment = client.get("/sentiment-analysis?platform=instagram&start=2026-11-15&end=2026-11-15")
            self.assertIn(b'data-sa-count="positive">0<', sentiment.data)
            self.assertIn(b'data-sa-count="neutral">1<', sentiment.data)
            self.assertIn(b"Edited main business review", sentiment.data)
            deleted = client.post(f"/data-collection/{main_id}/delete", data={"csrf_token": token}, follow_redirects=True)
        self.assertIn(b"Record deleted.", deleted.data)
        self.assertIn(b"No social media records yet.", deleted.data)
        self.assertIn(b"Understand your customer feedback", client.get("/sentiment-analysis").data)
        with socialbench.app.app_context():
            db = socialbench.get_db()
            self.assertEqual(db.execute("SELECT count(*) FROM sentiment_analysis").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_cleaned_dataset_files_import_separately_without_inventing_dates(self):
        client = self.logged_in_client()
        collected_at = "2026-12-01T10:00:00Z"
        main_rows = [
            [
                "facebook", "Suwarin Jinda Cafe", "Main Business", "suwarin",
                "", "A real post caption", "12", "", "", collected_at,
                "post", "", "", "post-001", "", "2026-11-30T08:00:00Z",
            ],
            [
                "facebook", "Suwarin Jinda Cafe", "Main Business", "suwarin",
                "", "An actual customer comment", "", "", "", collected_at,
                "comment", "", "", "post-001", "", "2026-11-30T08:00:00Z",
            ],
        ]
        main_content = make_dataset_csv(main_rows)
        competitor_content = make_dataset_csv([
            [
                "instagram", "SIAM", "Competitor", "siam",
                "https://www.instagram.com/p/siam-post/", "SIAM post caption",
                "7", "2", "90", collected_at, "post", "", "", "siam-001", "",
                "2026-11-28T09:00:00Z",
            ],
            [
                "tiktok", "Lepark Thai", "Competitor", "lepark",
                "https://www.tiktok.com/@lepark/video/1234567890", "Lepark post caption",
                "5", "1", "80", collected_at, "post", "", "", "lepark-001", "",
                "2026-11-29T09:00:00Z",
            ],
        ])
        master_path = Path(self.temp_root.name) / f"{self._testMethodName}.csv"

        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), \
             patch.object(socialbench, "has_prediction_model", return_value=False):
            preview = client.post(
                "/data-collection/import-preview",
                data={
                    "dataset_group": "main",
                    "data_file": (io.BytesIO(main_content), "SocialBench_AI_Main_Business_Cleaned.csv"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json["total_rows"], 2)
            self.assertEqual(preview.json["valid_count"], 2)

            imported_main = client.post(
                "/data-collection",
                data={
                    "action": "import_file",
                    "dataset_group": "main",
                    "data_file": (io.BytesIO(main_content), "SocialBench_AI_Main_Business_Cleaned.csv"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertEqual(imported_main.status_code, 200)
            self.assertIn("Imported 1 post and 1 comment", imported_main.get_data(as_text=True))

            duplicated_main = client.post(
                "/data-collection",
                data={
                    "action": "import_file",
                    "dataset_group": "main",
                    "data_file": (io.BytesIO(main_content), "SocialBench_AI_Main_Business_Cleaned.csv"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertEqual(duplicated_main.status_code, 200)
            self.assertIn("No new records imported", duplicated_main.get_data(as_text=True))

            imported_competitors = client.post(
                "/competitor-benchmarking",
                data={
                    "action": "import_file",
                    "dataset_group": "competitors",
                    "data_file": (io.BytesIO(competitor_content), "SocialBench_AI_Competitors_Cleaned.csv"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertEqual(imported_competitors.status_code, 200)
            self.assertIn("Imported 2 posts and 0 comments", imported_competitors.get_data(as_text=True))

        with socialbench.app.app_context():
            records = socialbench.get_db().execute(
                """SELECT business_name, record_type, external_id, post_id,
                          post_url, published_at, comment_text, likes
                   FROM social_media_data WHERE user_id = 1 ORDER BY id"""
            ).fetchall()
            self.assertEqual(len(records), 4)
            main_post = next(row for row in records if row["business_name"] == "Suwarin Jinda Cafe" and row["record_type"] == "post")
            main_comment = next(row for row in records if row["business_name"] == "Suwarin Jinda Cafe" and row["record_type"] == "comment")
            self.assertEqual(main_post["post_id"], "post-001")
            self.assertEqual(main_post["external_id"], "post-001")
            self.assertIsNone(main_post["post_url"])
            self.assertEqual(main_post["published_at"], "2026-11-30T08:00:00+00:00")
            self.assertIsNone(main_comment["external_id"])
            self.assertEqual(main_comment["post_id"], "post-001")
            self.assertIsNone(main_comment["published_at"])
            self.assertEqual(main_comment["comment_text"], "An actual customer comment")
            self.assertEqual([row["business_name"] for row in records[-2:]], ["SIAM", "Lepark Thai"])

        bad_scope = client.post(
            "/data-collection/import-preview",
            data={
                "dataset_group": "main",
                "data_file": (io.BytesIO(competitor_content), "wrong-scope.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(bad_scope.json["valid_count"], 0)
        self.assertTrue(any("main business file" in issue for issue in bad_scope.json["errors"]))

    def test_preview_reports_missing_and_unsupported_columns_and_validates_rows(self):
        client = self.logged_in_client()

        missing = client.post(
            "/data-collection/import-preview",
            data={"data_file": (io.BytesIO(b"platform,extra_note\nfacebook,hello\n"), "missing.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json["total_rows"], 1)
        self.assertEqual(missing.json["valid_count"], 0)
        self.assertIn("business_name", missing.json["missing_columns"])
        self.assertIn("source_type", missing.json["missing_columns"])
        self.assertIn("extra_note", missing.json["unsupported_columns"])

        mixed_content = make_dataset_csv([
            ["facebook", "Suwarin Jinda Cafe", "cafe", "testcafe",
             "https://www.facebook.com/testcafe/posts/valid", "Valid comment",
             "", "", "", "2026-10-01T10:00:00Z", "comment", ""],
            ["unknown", "Suwarin Jinda Cafe", "cafe", "testcafe",
             "https://www.facebook.com/testcafe/posts/invalid", "Invalid platform",
             "", "", "", "2026-10-01T10:00:00Z", "comment", ""],
        ])
        preview = client.post(
            "/data-collection/import-preview",
            data={"data_file": (io.BytesIO(mixed_content), "mixed.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json["total_rows"], 2)
        self.assertEqual(preview.json["valid_count"], 1)
        self.assertEqual(preview.json["invalid_count"], 1)
        self.assertEqual(preview.json["unsupported_columns"], [])
        with socialbench.app.app_context():
            self.assertEqual(
                socialbench.get_db().execute(
                    "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1"
                ).fetchone()[0],
                0,
            )

        master_path = Path(self.temp_root.name) / f"{self._testMethodName}-master.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), patch.object(
            socialbench, "_analyse_comment_ids", return_value=(0, None)
        ):
            imported = client.post(
                "/data-collection",
                data={
                    "action": "import_file",
                    "data_file": (io.BytesIO(mixed_content), "mixed.csv"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
        self.assertFalse(preview.json["can_import"])
        self.assertIn("Row 3", imported.get_data(as_text=True))
        self.assertIn("platform must be Facebook, Instagram, or TikTok", imported.get_data(as_text=True))
        with socialbench.app.app_context():
            self.assertEqual(socialbench.get_db().execute(
                "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1"
            ).fetchone()[0], 0)
        self.assertFalse(master_path.exists())

        empty = client.post(
            "/data-collection/import-preview",
            data={"data_file": (io.BytesIO(b""), "empty.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(empty.status_code, 400)
        self.assertIn("empty or has no header", empty.json["error"])

        header_only = client.post(
            "/data-collection/import-preview",
            data={
                "data_file": (
                    io.BytesIO((",".join(CSV_COLUMNS) + "\n").encode("utf-8")),
                    "header-only.csv",
                )
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(header_only.status_code, 200)
        self.assertIn("no data records", header_only.json["error"])

        unsupported_json = client.post(
            "/data-collection/import-preview",
            data={"data_file": (io.BytesIO(b"{not json"), "bad.json")},
            content_type="multipart/form-data",
        )
        self.assertEqual(unsupported_json.status_code, 400)
        self.assertIn("Only CSV files are supported", unsupported_json.json["error"])

        extra_values_csv = make_dataset_csv([[
            "facebook", "Suwarin Jinda Cafe", "cafe", "testcafe",
            "https://www.facebook.com/testcafe/posts/extra", "Too many fields",
            "", "", "", "2026-10-01T10:00:00Z", "comment", "",
            "", "", "", "",
        ]]).rstrip(b"\r\n") + b",unheaded value\n"
        extra_values = client.post(
            "/data-collection/import-preview",
            data={
                "data_file": (
                    io.BytesIO(extra_values_csv),
                    "extra-values.csv",
                )
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(extra_values.status_code, 200)
        self.assertEqual(extra_values.json["valid_count"], 0)
        self.assertEqual(extra_values.json["invalid_count"], 1)
        self.assertIn("Extra values", extra_values.json["columns"])
        self.assertIn("values extend beyond the header", extra_values.json["errors"][0])

    def test_cleaned_upload_rejects_invalid_optional_values_before_writing(self):
        client = self.logged_in_client()
        content = make_dataset_csv([
            ["facebook", socialbench.MAIN_BUSINESS, "", "", "", "A real post",
             "10", "", "", "", "post", "", "", "post-1", "", "2026-11-01"],
            ["facebook", socialbench.MAIN_BUSINESS, "", "", "", "A real comment",
             "", "", "", "", "comment", "", "", "post-1", "2026-11-09", "not a date"],
        ])
        def upload(path, follow_redirects=False):
            return client.post(path, data={
                "action": "import_file",
                "dataset_group": "main",
                "data_file": (io.BytesIO(content), "main.csv"),
            }, follow_redirects=follow_redirects)

        result = upload("/data-collection/import-preview").json
        self.assertEqual((result["total_rows"], result["valid_count"]), (2, 1))
        self.assertFalse(result["can_import"])
        self.assertIn("Row 3: post_published_at", result["errors"][0])
        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "invalid.csv"):
            response = upload("/data-collection", follow_redirects=True)
        self.assertIn("post_published_at", response.get_data(as_text=True))
        with socialbench.app.app_context():
            self.assertEqual(socialbench.get_db().execute(
                "SELECT COUNT(*) FROM social_media_data"
            ).fetchone()[0], 0)

    def test_combined_workbook_includes_both_upload_groups_only_for_signed_in_user(self):
        url = "/data-collection/master.xlsx"
        self.assertEqual(socialbench.app.test_client().get(url).status_code, 302)
        client = self.logged_in_client()
        self.add_comment(2, "Another account's comment")

        def download():
            response = client.get(url + "?platform=instagram&user_id=2")
            self.assertEqual(response.status_code, 200)
            self.assertIn("socialbench_master.xlsx", response.headers["Content-Disposition"])
            self.assertTrue(response.cache_control.no_store)
            with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                workbook = ET.fromstring(archive.read("xl/workbook.xml"))
                names = [node.get("name") for node in workbook.findall(".//{*}sheet")]
                self.assertEqual(names, ["Main Business", "Competitors"])
                return [ET.fromstring(archive.read(f"xl/worksheets/sheet{i}.xml")) for i in (1, 2)]

        for sheet in download():
            self.assertEqual(len(sheet.findall(".//{*}row")), 1)

        post = ["facebook", socialbench.MAIN_BUSINESS, "Cafe", "", "", "=1+1",
                "0", "", "", "", "post", "", "", "00012345678901234567", "", "2026-11-09"]
        comment = ["tiktok", "Other Cafe", "Cafe", "", "", "Great service",
                   "", "", "", "", "comment", "positive", "c1", "p2", "2026-11-10", ""]
        master_path = Path(self.temp_root.name) / "workbook.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), patch.object(
            socialbench, "has_prediction_model", return_value=False
        ):
            for endpoint, row in (("/data-collection", post), ("/competitor-benchmarking", comment),
                                  ("/data-collection", post)):
                result = client.post(endpoint, data={
                    "action": "import_file", "data_file": (io.BytesIO(make_dataset_csv([row])), "upload.csv"),
                }, follow_redirects=True)
                self.assertIn(f'href="{url}"', result.get_data(as_text=True))

        main, competitors = download()
        for sheet in (main, competitors):
            self.assertEqual(len(sheet.findall(".//{*}row")), 2)
            self.assertIsNone(sheet.find(".//{*}f"))
        main_values = list(main.itertext())
        self.assertIn("=1+1", main_values)
        self.assertIn("00012345678901234567", main_values)
        self.assertIn("0", main_values)
        self.assertIn("Great service", list(competitors.itertext()))
        self.assertIn("Other Cafe", list(competitors.itertext()))

    def test_comment_metrics_and_publication_dates_survive_repeat_uploads(self):
        client = self.logged_in_client()
        rows = [
            ["facebook", socialbench.MAIN_BUSINESS, "", "", "", "Same feedback",
             "5", "", "", "2026-12-09", "comment", "positive", "", "post-1",
             "2026-11-01", "2026-10-30"],
            ["facebook", socialbench.MAIN_BUSINESS, "", "", "", "Same feedback",
             "2", "", "", "", "comment", "positive", "", "post-1",
             "2026-11-02", "2026-10-30"],
        ]
        content = make_dataset_csv(rows)
        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "dated.csv"):
            for _ in range(2):
                response = client.post("/data-collection", data={
                    "action": "import_file",
                    "dataset_group": "main",
                    "data_file": (io.BytesIO(content), "main.csv"),
                })
                self.assertEqual(response.status_code, 302)
        with socialbench.app.app_context():
            saved = socialbench.get_db().execute(
                """SELECT likes, published_at, post_published_at, collected_at, external_id
                   FROM social_media_data ORDER BY published_at"""
            ).fetchall()
            self.assertEqual(tuple(saved[0]), (5, "2026-11-01", "2026-10-30", "2026-12-09", None))
            self.assertEqual(tuple(saved[1][:3]), (2, "2026-11-02", "2026-10-30"))
            self.assertIsNone(saved[1]["external_id"])
            self.assertLess(abs((datetime.now(timezone.utc) - datetime.fromisoformat(saved[1]["collected_at"])).total_seconds()), 180)
        query = "?range=custom&start=2026-11-02&end=2026-11-02"
        dashboard = client.get("/dashboard" + query).get_data(as_text=True)
        self.assertRegex(dashboard, r"Total comments</span>\s*<strong>1</strong>")
        self.assertIn('"date": "2026-11-02"', dashboard)
        self.assertIn('data-sot-total="1"', dashboard)
        report = client.get("/reports/export-csv" + query).get_data(as_text=True)
        self.assertIn(socialbench.MAIN_BUSINESS, report)

    def test_duplicate_only_import_is_not_reported_as_success(self):
        client = self.logged_in_client()
        content = make_dataset_csv([[
            "facebook", "Suwarin Jinda Cafe", "cafe", "testcafe",
            "https://www.facebook.com/testcafe/posts/duplicate",
            "Already saved", "", "", "", "2026-10-01T10:00:00Z",
            "comment", "",
        ]])
        master_path = Path(self.temp_root.name) / f"{self._testMethodName}.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), patch.object(
            socialbench, "_analyse_comment_ids", return_value=(0, None)
        ):
            for _ in range(2):
                response = client.post(
                    "/data-collection",
                    data={
                        "action": "import_file",
                        "data_file": (io.BytesIO(content), "same.csv"),
                    },
                    content_type="multipart/form-data",
                    follow_redirects=True,
                )
            body = response.get_data(as_text=True)

        self.assertIn("No new records imported", body)
        self.assertIn("Matched 1 existing record", body)
        self.assertNotIn("Imported 0 posts and 0 comments", body)
        self.assertNotIn("csv-feedback-success", body)
        with socialbench.app.app_context():
            self.assertEqual(
                socialbench.get_db().execute(
                    "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1"
                ).fetchone()[0],
                1,
            )
        with master_path.open(encoding="utf-8-sig", newline="") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 1)

    def test_reimport_deduplicates_post_and_comment_and_keeps_known_metrics(self):
        client = self.logged_in_client()
        post_url = "https://www.facebook.com/testcafe/posts/post-123"
        collected_at = "2026-10-01T10:00:00Z"
        post_row = [
            "facebook", "Suwarin Jinda Cafe", "cafe", "testcafe", post_url,
            "The cafe post was excellent", "5", "2", "20", collected_at,
            "post", "",
        ]
        comment_row = [
            "facebook", "Suwarin Jinda Cafe", "cafe", "testcafe", post_url,
            "The coffee was excellent", "", "", "", collected_at,
            "comment", "",
        ]
        blank_metrics_post_row = [*post_row[:5], post_row[5], "", "", "", *post_row[9:]]
        renamed_account_post_row = [*post_row]
        renamed_account_post_row[3] = "different_handle"
        renamed_account_comment_row = [*comment_row]
        renamed_account_comment_row[3] = "different_handle"
        content = make_dataset_csv([post_row, comment_row])
        blank_metrics = make_dataset_csv([blank_metrics_post_row, comment_row])
        renamed_account = make_dataset_csv([
            renamed_account_post_row, renamed_account_comment_row,
        ])
        master_path = Path(self.temp_root.name) / f"{self._testMethodName}.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), patch.object(
            socialbench, "_analyse_comment_ids", return_value=(0, None)
        ):
            for payload in (content, blank_metrics, renamed_account):
                response = client.post(
                    "/data-collection",
                    data={
                        "action": "import_file",
                        "data_file": (io.BytesIO(payload), "engagement.csv"),
                    },
                    content_type="multipart/form-data",
                    follow_redirects=True,
                )
                self.assertEqual(response.status_code, 200)

        with socialbench.app.app_context():
            records = socialbench.get_db().execute(
                """SELECT record_type, post_id, external_id, post_caption,
                          likes, shares, views, comment_count, comment_text
                   FROM social_media_data WHERE user_id = 1 ORDER BY record_type"""
            ).fetchall()
            self.assertEqual(len(records), 2)
            post = next(row for row in records if row["record_type"] == "post")
            comment = next(row for row in records if row["record_type"] == "comment")
            self.assertIsNone(post["post_id"])
            self.assertEqual(
                (post["likes"], post["shares"], post["views"], post["comment_count"]),
                (5, 2, 20, None),
            )
            self.assertEqual(post["post_caption"], "The cafe post was excellent")
            self.assertIsNone(comment["external_id"])
            self.assertEqual(comment["comment_text"], "The coffee was excellent")
            self.assertIsNone(comment["post_caption"])
            self.assertEqual(
                socialbench.get_db().execute(
                    "SELECT COUNT(*) FROM collection_runs WHERE user_id = 1 AND source_type = 'csv_import'"
                ).fetchone()[0],
                3,
            )
        with master_path.open(encoding="utf-8-sig", newline="") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 2)

    def test_post_captions_and_comments_get_separate_sentiment_and_dashboard_counts(self):
        client = self.logged_in_client()
        post_url = "https://www.instagram.com/p/example-post/"
        collected_at = "2026-12-01T10:00:00Z"
        content = make_dataset_csv([
            [
                "instagram", "Suwarin Jinda Cafe", "cafe", "testcafe", post_url,
                "A real post caption about a lovely meal", "12", "2", "340",
                collected_at, "post", "positive",
            ],
            [
                "instagram", "Suwarin Jinda Cafe", "cafe", "testcafe", post_url,
                "The actual customer comment", "", "", "", collected_at,
                "comment", "",
            ],
        ])
        master_path = Path(self.temp_root.name) / f"{self._testMethodName}.csv"
        predicted_batches = []

        class RecordingModel:
            def predict(self, texts):
                predicted_batches.append(list(texts))
                return ["neutral"] * len(texts)

        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), patch.object(
            socialbench, "load_active_model", return_value=(RecordingModel(), "test-local-model")
        ) as load_model:
            imported = client.post(
                "/data-collection",
                data={
                    "action": "import_file",
                    "data_file": (io.BytesIO(content), "latest.csv"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertEqual(imported.status_code, 200)

        self.assertEqual(predicted_batches, [["The actual customer comment"]])
        load_model.assert_called_once()
        with socialbench.app.app_context():
            records = socialbench.get_db().execute(
                """SELECT sm.record_type, sm.post_caption, sm.comment_text,
                          sa.sentiment, sp.model_name
                   FROM social_media_data AS sm
                   LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
                   LEFT JOIN sentiment_predictions AS sp ON sp.social_media_data_id = sm.id
                   WHERE sm.user_id = 1 ORDER BY sm.record_type"""
            ).fetchall()
            self.assertEqual(len(records), 2)
            post = next(row for row in records if row["record_type"] == "post")
            comment = next(row for row in records if row["record_type"] == "comment")
            self.assertEqual(post["post_caption"], "A real post caption about a lovely meal")
            self.assertIsNone(post["comment_text"])
            self.assertEqual(post["sentiment"], "positive")
            self.assertIsNone(post["model_name"])
            self.assertEqual(comment["comment_text"], "The actual customer comment")
            self.assertEqual(comment["sentiment"], "neutral")
            self.assertEqual(comment["model_name"], "existing_ml")

        dashboard = client.get("/dashboard?range=all")
        self.assertEqual(dashboard.status_code, 200)
        dashboard_text = dashboard.get_data(as_text=True)
        self.assertRegex(
            dashboard_text,
            r"Total posts collected</span>\s*<strong>1</strong>",
        )
        self.assertRegex(
            dashboard_text,
            r"Total comments</span>\s*<strong>1</strong>",
        )
        self.assertRegex(
            dashboard_text,
            r'id="sentiment-total-count">1</strong>',
        )
        positive_only = client.get(
            "/dashboard?range=all&platform=instagram&business=Suwarin+Jinda+Cafe&sentiment=positive"
        )
        self.assertEqual(positive_only.status_code, 200)
        self.assertRegex(
            positive_only.get_data(as_text=True),
            r"Total posts collected</span>\s*<strong>1</strong>",
        )
        self.assertRegex(
            positive_only.get_data(as_text=True),
            r"Total comments</span>\s*<strong>0</strong>",
        )
        self.assertNotIn(b'id="sentiment-total-count"', positive_only.data)
        benchmark = client.get(
            "/competitor-benchmarking?start=2026-12-01&end=2026-12-02&platform=instagram&business=Suwarin+Jinda+Cafe"
        )
        self.assertEqual(benchmark.status_code, 200)

    def test_dashboard_collection_and_benchmark_use_the_requested_business_scopes(self):
        client = self.logged_in_client()
        collected_at = "2026-12-01T10:00:00Z"
        business_records = []
        entries = [
            ("suwarin jinda cafe", "Main Business", "facebook", "suwarin"),
            ("SIAM", "Competitor", "instagram", "siam"),
            ("Lepark Thai", "Competitor", "tiktok", "lepark"),
            ("Other Cafe", "Competitor", "facebook", "other"),
        ]
        for business, business_type, platform, account in entries:
            post_url = f"https://www.{platform}.com/{account}/posts/scope-check"
            if platform == "instagram":
                post_url = f"https://www.instagram.com/p/{account}-scope-check/"
            elif platform == "tiktok":
                post_url = f"https://www.tiktok.com/@{account}/video/1234567890"
            business_records.extend([
                [platform, business, business_type, account, post_url,
                 "A positive business post", "10", "2", "100", collected_at,
                 "post", "positive"],
                [platform, business, business_type, account, post_url,
                 "A negative customer comment", "", "", "", collected_at,
                 "comment", "negative"],
            ])
        master_path = Path(self.temp_root.name) / f"{self._testMethodName}.csv"

        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path):
            for endpoint, records, count in (
                ("/data-collection", business_records[:2], 1),
                ("/competitor-benchmarking", business_records[2:], 3),
            ):
                imported = client.post(endpoint, data={
                    "action": "import_file",
                    "data_file": (io.BytesIO(make_dataset_csv(records)), "business-scope.csv"),
                }, follow_redirects=True)
                self.assertIn(f"Imported {count} {'post' if count == 1 else 'posts'} and {count} {'comment' if count == 1 else 'comments'}", imported.get_data(as_text=True))

            dashboard = client.get("/dashboard?range=all&business=SIAM")
            self.assertEqual(dashboard.status_code, 200)
            dashboard_text = dashboard.get_data(as_text=True)
            self.assertRegex(dashboard_text, r"Total posts collected</span>\s*<strong>1</strong>")
            self.assertRegex(dashboard_text, r"Total comments</span>\s*<strong>1</strong>")
            self.assertIn(b"Suwarin Jinda Cafe", dashboard.data)
            self.assertIn(b"SIAM", dashboard.data)
            self.assertIn(b"Lepark Thai", dashboard.data)
            self.assertIn(b"Other Cafe", dashboard.data)
            self.assertNotIn(b"competitorEngagementChart", dashboard.data)

            all_records = client.get("/data-collection")
            self.assertEqual(all_records.data.count(b'class="collection-comment-row"'), 2)
            collection = client.get("/data-collection?business=Suwarin+Jinda+Cafe")
            self.assertEqual(collection.status_code, 200)
            self.assertIn(b"Suwarin Jinda Cafe", collection.data)
            collection_text = collection.get_data(as_text=True)
            collection_rows = [
                fragment.split("</tr>", 1)[0]
                for fragment in collection_text.split('<tr class="collection-comment-row"')[1:]
            ]
            self.assertEqual(len(collection_rows), 2)
            for row_html in collection_rows:
                self.assertIn("Suwarin Jinda Cafe", row_html)
                self.assertNotIn("SIAM", row_html)
                self.assertNotIn("Lepark Thai", row_html)
                self.assertNotIn("Other Cafe", row_html)

            for export_url in ("/data-collection/export", "/data-collection/master.csv"):
                exported = client.get(export_url)
                self.assertEqual(exported.status_code, 200)
                exported_rows = list(csv.DictReader(io.StringIO(
                    exported.get_data(as_text=True).lstrip("\ufeff")
                )))
                self.assertEqual(len(exported_rows), 2)
                self.assertEqual(
                    {row["business_name"] for row in exported_rows},
                    {"Suwarin Jinda Cafe"},
                )

            with socialbench.app.app_context():
                db = socialbench.get_db()
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1 AND business_name = ?",
                        (socialbench.MAIN_BUSINESS,),
                    ).fetchone()[0],
                    2,
                )

            benchmark = client.get("/competitor-benchmarking")
            self.assertEqual(benchmark.status_code, 200)
            benchmark_text = benchmark.get_data(as_text=True)
            for business in ("Suwarin Jinda Cafe", "SIAM", "Lepark Thai"):
                self.assertIn(business.encode(), benchmark.data)
            self.assertIn(b"Other Cafe", benchmark.data)
            self.assertIn(b"Business Performance Comparison", benchmark.data)
            self.assertEqual(benchmark.data.count(b'class="competitor-data-row"'), 4)
            self.assertIn(b"Main Business", benchmark.data)
            self.assertIn(b"100.0%", benchmark.data)
            self.assertNotIn(b"Recommendations for Suwarin Jinda Cafe", benchmark.data)
            self.assertRegex(benchmark_text, r"Total Posts</p>\s*<strong>4</strong>")
            self.assertRegex(benchmark_text, r"Total Comments</p>\s*<strong>4</strong>")

            self.assertEqual(benchmark.data.count(b'class="collection-comment-row"'), 6)
            filtered = client.get("/competitor-benchmarking?business=SIAM&record_business=Other+Cafe&record_platform=facebook")
            self.assertEqual(filtered.data.count(b'class="competitor-data-row"'), 2)
            self.assertEqual(filtered.data.count(b'class="collection-comment-row"'), 2)
            wrong_business = client.get("/data-collection?business=Other+Cafe")
            self.assertEqual(wrong_business.data.count(b'class="collection-comment-row"'), 2)
            self.assertNotIn(b"Other Cafe", wrong_business.data)

            with socialbench.app.app_context():
                self.assertEqual(
                    socialbench.get_db().execute(
                        "SELECT COUNT(*) FROM social_media_data WHERE user_id = 1"
                    ).fetchone()[0],
                    8,
                )

    def test_dashboard_filters_scope_competitor_shares_and_collection_sources(self):
        with socialbench.app.app_context():
            db = socialbench.get_db()
            for business, platform, source, day, label in [
                (socialbench.MAIN_BUSINESS, "facebook", "manual", "2026-11-10", "positive"),
                ("Lepark Thai", "facebook", "csv_import", "2026-11-10", "neutral"),
                ("Lepark Thai Street Food", "facebook", "apify", "2026-11-10", "negative"),
                ("Lepark Thai", "instagram", "manual", "2026-11-10", "positive"),
                ("SIAM", "facebook", "manual", "2026-11-12", "positive"),
            ]:
                record_id = db.execute(
                    """INSERT INTO social_media_data
                       (user_id, platform, business_name, competitor_name, source_type,
                        record_type, comment_text, published_at, collected_at)
                       VALUES (1, ?, ?, ?, ?, 'comment', 'A test observation', ?, ?)""",
                    (platform, business, business, source, day, day),
                ).lastrowid
                db.execute(
                    "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
                    (record_id, label),
                )
            db.commit()

        client = self.logged_in_client()
        date_scope = "range=custom&start=2026-11-10&end=2026-11-10&platform=facebook"
        response = client.get("/dashboard?" + date_scope).get_data(as_text=True)
        self.assertRegex(response, r"Total comments</span>\s*<strong>3</strong>")
        self.assertRegex(response, r"Total competitors</span>\s*<strong>1</strong>")
        chart_data = response.split('id="competitorComparisonChart"', 1)[1].split("</canvas>", 1)[0]
        self.assertIn('"label": "Lepark Thai Street Food"', chart_data)
        self.assertIn('"negative": 50.0', chart_data)
        self.assertNotIn('"label": "SIAM"', chart_data)
        coverage = response.split('id="overview-coverage-title"', 1)[1].split("</section>", 1)[0]
        self.assertIn("0 posts · 3 comments", coverage)
        self.assertIn("Total competitors", coverage)
        for label in ("Sources", "Automatic collection", "CSV import", "Manual entry"):
            self.assertNotIn(label, coverage)

        negative = client.get("/dashboard?" + date_scope + "&sentiment=negative").get_data(as_text=True)
        self.assertRegex(negative, r"Total comments</span>\s*<strong>1</strong>")
        self.assertIn('"negative": 100.0', negative)
        self.assertNotIn("Highest negative share", negative)

        main = client.get("/dashboard?" + date_scope + "&business=Suwarin+Jinda+Cafe").get_data(as_text=True)
        self.assertRegex(main, r"Total competitors</span>\s*<strong>0</strong>")
        self.assertNotIn('id="competitorComparisonChart"', main)

    def test_chart_samples_share_saved_records_between_dashboard_sentiment_and_reports(self):
        main, rival = socialbench.MAIN_BUSINESS, "Lepark Thai"
        with socialbench.app.app_context():
            db = socialbench.get_db()
            for name, offset, shares in ((main, 0, 1), (rival, 10, 0)):
                for index in range(10):
                    db.execute(
                        """INSERT INTO social_media_data (user_id, business_name, competitor_name, platform,
                               record_type, post_caption, published_at, likes, shares)
                           VALUES (1, ?, ?, 'facebook', 'post', ?, '2026-09-07', ?, ?)""",
                        (name, name, f"Post {index}", index + offset, shares),
                    )
            for index in range(25):
                record = db.execute(
                    """INSERT INTO social_media_data (user_id, business_name, competitor_name, platform,
                           record_type, comment_text, published_at, likes)
                       VALUES (1, ?, ?, 'facebook', 'comment', ?, ?, 2)""",
                    (main, main, "Good" if index < 24 else "A longer comment with unknown publication time",
                     "2026-09-06T21:30:00+00:00" if index < 24 else "2026-09-07"),
                ).lastrowid
                db.execute("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'positive')", (record,))
            db.execute("""INSERT INTO social_media_data (user_id, business_name, competitor_name, platform,
                              record_type, post_caption, collected_at, likes)
                          VALUES (1, ?, ?, 'instagram', 'post', 'Undated', '2026-09-07', 99)""", (main, main))
            db.commit()

        client = self.logged_in_client()
        dashboard = client.get("/dashboard?range=custom&start=2026-09-06&end=2026-09-07").get_data(as_text=True)
        chart = re.search(r'id="engagementCalendar"[^>]*data-values=\'([^\']+)\'', dashboard).group(1)
        self.assertEqual(json.loads(chart), [
            {"date": "2026-09-07", "posts": 20, "interactions": 200, "likes": 190,
             "shares": 10, "comments": None, "coverage": {"interactions": 20, "likes": 20, "shares": 20}},
        ])
        page = client.get("/sentiment-analysis?platform=facebook").get_data(as_text=True)
        bins = json.loads(re.search(r"data-bins='([^']+)'", page).group(1))
        self.assertEqual(sum(item["count"] for item in bins), 25)
        self.assertEqual(bins[0]["count"], 24)
        self.assertIn("24 of 25 analysed comments have a timestamp", page)
        self.assertIn("24 positive · 0 negative · 0 neutral", page)
        benchmark = client.get("/competitor-benchmarking?platform=facebook").get_data(as_text=True)
        self.assertIn("5.50 (10 posts)", benchmark)
        self.assertIn("14.50 (10 posts)", benchmark)
        self.assertIn("Median 5.5 · n=10", benchmark)
        self.assertIn("Median 14.5 · n=10", benchmark)
        unavailable = client.get("/competitor-benchmarking").get_data(as_text=True)
        self.assertNotIn("5.50 (10 posts)", unavailable)
        reports = client.get("/reports/print?report_type=benchmark&platform=facebook&competitor=Lepark+Thai")
        self.assertIn(b"Engagement gap on matching platforms", reports.data)
        collection = client.get("/data-collection").get_data(as_text=True)
        self.assertIn('"comments": 25, "posts": 10', collection)

    def test_benchmarking_distinguishes_missing_metrics_from_recorded_zero(self):
        self.add_comment(1, "A comment with no engagement metrics")
        with socialbench.app.app_context():
            socialbench.get_db().execute(
                """INSERT INTO social_media_data (
                       user_id, platform, competitor_name, business_name,
                       record_type, post_url, collected_at
                   ) VALUES (1, 'facebook', ?, ?, 'post',
                             'https://www.facebook.com/suwarin/posts/metric-check', ?)""",
                (
                    socialbench.MAIN_BUSINESS,
                    socialbench.MAIN_BUSINESS,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            socialbench.get_db().commit()
        client = self.logged_in_client()

        missing_metrics = client.get("/competitor-benchmarking")
        self.assertEqual(missing_metrics.status_code, 200)
        self.assertNotIn(b'<option value="interactions">', missing_metrics.data)
        self.assertIn(b"Facebook", missing_metrics.data)
        self.assertIn("—".encode(), missing_metrics.data)
        self.assertIn(b'id="bm-chart-business"', missing_metrics.data)

        with socialbench.app.app_context():
            socialbench.get_db().execute(
                "UPDATE social_media_data SET likes = 0, shares = 0 WHERE user_id = 1 AND record_type = 'post'"
            )
            socialbench.get_db().commit()

        recorded_zero = client.get("/competitor-benchmarking")
        self.assertEqual(recorded_zero.status_code, 200)
        self.assertIn(b'<option value="interactions">', recorded_zero.data)
        self.assertRegex(recorded_zero.get_data(as_text=True), r"Total Interactions</p>\s*<strong>0</strong>")
        self.assertIn(b"0.0</td>", recorded_zero.data)

    def test_dashboard_period_insights_and_drilldowns_share_publication_scope(self):
        main = socialbench.MAIN_BUSINESS
        with socialbench.app.app_context():
            db = socialbench.get_db()
            for day, platform, label, message in (
                ("2024-02-28", "facebook", "positive", "Friendly staff"),
                ("2024-02-29", "facebook", "negative", "Slow service"),
                ("2024-02-29", "facebook", "negative", "Staff were slow"),
                ("2024-02-29", "tiktok", "positive", "Tasty food"),
                (None, "facebook", "negative", "An undated service complaint"),
            ):
                record_id = db.execute(
                    """INSERT INTO social_media_data
                       (user_id, platform, business_name, competitor_name, record_type, comment_text, published_at, collected_at)
                       VALUES (1, ?, ?, ?, 'comment', ?, ?, '2024-03-02T10:15:00Z')""",
                    (platform, main, main, message, day),
                ).lastrowid
                db.execute("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
                           (record_id, label))
            db.commit()

        client = self.logged_in_client()
        query = "range=custom&start=2024-02-29&end=2024-02-29&platform=facebook&period=week"
        dashboard = client.get("/dashboard?" + query).get_data(as_text=True)
        self.assertRegex(dashboard, r"Total comments</span>\s*<strong>2</strong>")
        for text in ("+100.0% vs prior period", "-100.0 pp vs prior period", "2024-02-28 to 2024-02-28",
                     "2024-03-02T10:15:00Z", "2 comments · 0 positive · 2 negative", "AI-Powered Insights"):
            self.assertIn(text, dashboard)
        self.assertNotIn("Recommendations for Suwarin Jinda Cafe", dashboard)
        self.assertNotIn("insufficient recurring negative feedback", dashboard)
        self.assertNotIn("Recent collections", dashboard)
        self.assertNotIn('id="platformSentimentChart"', dashboard)
        self.assertIn(b'id="platformSentimentChart"', client.get("/dashboard?range=all").data)
        self.assertIn(b"Choose valid custom dates", client.get("/dashboard?range=custom&start=2026-02-29&end=2026-03-01").data)
        self.assertIn(b"Choose valid custom dates", client.get("/dashboard?range=custom&start=2024-03-01&end=2024-02-29").data)
        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "dashboard-tests.csv"):
            drilldown = client.get("/data-collection?kind=comment&platform=facebook&published_from=2024-02-29&published_to=2024-02-29&sentiment=negative")
        self.assertEqual(drilldown.data.count(b'class="collection-comment-row"'), 2)
        analysis = client.get("/sentiment-analysis?business=&platform=facebook&start=2024-02-29&end=2024-02-29&sentiment=negative")
        self.assertIn(b"<strong>All businesses</strong>", analysis.data)
        self.assertIn(b'value="negative" selected', analysis.data)

    def test_dashboard_sentiment_chart_ranges_compare_dated_analysed_comments(self):
        class DashboardClock(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = cls(2026, 12, 10, 9, tzinfo=timezone.utc)
                return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

        records = [
            ("2026-12-10T23:40:00+08:00", "comment", "positive", "facebook"),
            ("2026-12-10", "comment", "positive", "facebook"),
            ("2026-12-10", "comment", "neutral", "facebook"),
            ("2026-12-09", "comment", "negative", "facebook"),
            ("2026-12-05", "comment", "positive", "facebook"),
            ("2026-12-03", "comment", "negative", "facebook"),
            ("2026-11-20", "comment", "neutral", "facebook"),
            ("2026-07-01", "comment", "negative", "facebook"),
            ("2026-01-10", "comment", "positive", "facebook"),
            ("2025-02-10", "comment", "neutral", "facebook"),
            ("2026-12-10", "comment", None, "facebook"),
            ("2026-12-10", "post", "negative", "facebook"),
            ("2026-12-10", "comment", "negative", "instagram"),
            (None, "comment", "negative", "facebook"),
            ("2026-11-31", "comment", "negative", "facebook"),
        ]
        with socialbench.app.app_context():
            db = socialbench.get_db()
            for day, kind, label, platform in records:
                record_id = db.execute(
                    """INSERT INTO social_media_data (
                           user_id, platform, business_name, competitor_name, record_type, published_at, collected_at,
                           comment_text, post_caption
                       ) VALUES (1, ?, ?, ?, ?, ?, '2026-12-10', ?, ?)""",
                    (platform, socialbench.MAIN_BUSINESS, socialbench.MAIN_BUSINESS, kind, day,
                     "Comment content" if kind == "comment" else None, "Post caption" if kind == "post" else None),
                ).lastrowid
                if label:
                    db.execute("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
                               (record_id, label))
            db.commit()

        client = self.logged_in_client()
        route = "/dashboard?range=all&platform=facebook&tz=Asia%2FKuala_Lumpur"
        with patch.object(socialbench, "datetime", DashboardClock):
            for key, total, start in (
                ("1d", 3, "2026-12-10"), ("7d", 5, "2026-12-04"), ("1m", 7, "2026-11-11"),
                ("6m", 8, "2026-06-14"), ("1y", 9, "2025-12-11"),
            ):
                with self.subTest(chart_range=key):
                    html = client.get(f"{route}&sentiment_range={key}").get_data(as_text=True)
                    self.assertIn(f'data-sot-total="{total}"', html)
                    self.assertIn(f'data-start="{start}" data-end="2026-12-10"', html)
                    self.assertRegex(html, r"Total comments</span>\s*<strong>13</strong>")
                    dates = json.loads(re.search(r"data-points='([^']+)'", html).group(1))
                    self.assertEqual(dates[-1], {"date": "2026-12-10", "positive": 2, "negative": 0, "neutral": 1})
                    self.assertNotIn("2026-11-31", {row["date"] for row in dates})
                    if key in ("1d", "7d"):
                        self.assertIn("+200.0%" if key == "1d" else "+400.0%", html)

            default = client.get(route).get_data(as_text=True)
            self.assertIn('data-sot-total="7"', default)
            base = route + "&sentiment_range=custom"
            positive = client.get(base + "&sentiment=positive&sentiment_start=2026-12-09&sentiment_end=2026-12-10")
            self.assertIn(b'data-sot-total="2"', positive.data)
            self.assertIn(b"No analysed comments in the previous equivalent period", positive.data)
            self.assertNotIn(b'"date": "2026-12-09"', positive.data)
            empty = client.get(base + "&sentiment_start=2026-12-11&sentiment_end=2026-12-11")
            self.assertIn(b'data-sot-total="0"', empty.data)
            self.assertIn(b"-100.0%", empty.data)
            self.assertIn(b"No analysed comments with publication dates in this period", empty.data)
            self.assertNotIn(b'id="sentimentTrendChart"', empty.data)
            invalid = client.get(base + "&sentiment_start=2026-12-10&sentiment_end=2026-12-09")
            self.assertIn(b"Choose valid publication dates", invalid.data)
            self.assertNotIn(b"data-sot-total", invalid.data)

    def test_dashboard_external_insights_are_opt_in_aggregate_and_cached(self):
        self.add_comment(1, "An individual comment excluded from provider requests")
        client = self.logged_in_client()
        route = "/dashboard?range=all&platform=facebook"
        with patch.dict(socialbench.os.environ, {"SOCIALBENCH_INSIGHTS_URL": "", "SOCIALBENCH_INSIGHTS_KEY": ""}), patch.object(
            socialbench, "_dashboard_insights_provider"
        ) as provider:
            self.assertIn(b"Local insights are available", client.get(route).data)
            self.assertNotIn(b"Provider summary", client.post(route).data)
            provider.assert_not_called()

        with patch.dict(socialbench.os.environ, {"SOCIALBENCH_INSIGHTS_URL": "https://insights.example.test/report"}), patch.object(
            socialbench, "_dashboard_insights_provider", side_effect=[TimeoutError(), "Provider response fixture"]
        ) as provider:
            self.assertIn(b"Generate insights", client.get(route).data)
            provider.assert_not_called()
            self.assertEqual(client.post(route, data={"insights_token": "invalid"}).status_code, 400)
            with client.session_transaction() as session:
                token = session["dashboard_insights_token"]
            failed = client.post(route, data={"insights_token": token})
            self.assertIn(b"The configured insights service could not respond", failed.data)
            self.assertNotIn(b"Provider summary", failed.data)
            for _ in range(2):
                self.assertIn(b"Provider response fixture", client.post(route, data={"insights_token": token}).data)
            self.assertEqual(provider.call_count, 2)
            evidence = provider.call_args.args[2]
            self.assertEqual(evidence["comments"], 1)
            self.assertEqual(evidence["filters"]["platform"], "facebook")
            self.assertNotIn("An individual comment excluded", str(evidence))

    def test_collection_updates_filtered_sentiment_benchmark_and_both_report_exports(self):
        client = self.logged_in_client()
        main = socialbench.MAIN_BUSINESS
        rows = [
            ["tiktok", main, "Cafe", "", "", "Saved caption", "12", "3", "200", "", "post",
             "positive", "", "p1", "", "2026-11-09"],
            ["tiktok", main, "Cafe", "", "", "Great", "", "", "", "", "comment",
             "positive", "c1", "p1", "2026-11-10", "2026-11-09"],
            ["tiktok", main, "Cafe", "", "", "Pending", "", "", "", "", "comment",
             "", "c2", "p1", "2026-11-11", "2026-11-09"],
            ["tiktok", "Other Cafe", "Cafe", "", "", "Slow", "0", "", "", "", "comment",
             "negative", "c3", "p2", "2026-11-10", ""],
        ]
        master_path = Path(self.temp_root.name) / "synchronized.csv"
        with patch.object(socialbench, "MASTER_DATASET_PATH", master_path), patch.object(
            socialbench, "_analyse_comment_ids", return_value=(0, None)
        ):
            collection = client.post("/data-collection", data={
                "action": "import_file", "dataset_group": "main",
                "data_file": (io.BytesIO(make_dataset_csv(rows[:3])), "synchronized.csv"),
            }, follow_redirects=True)
            rival = client.post("/competitor-benchmarking", data={
                "action": "import_file", "dataset_group": "competitors", "upload_business": "Other Cafe",
                "data_file": (io.BytesIO(make_dataset_csv(rows[3:])), "competitor.csv"),
            }, follow_redirects=True)
        self.assertIn(b"Imported 1 post and 2 comments", collection.data)
        self.assertIn(b"Imported 0 posts and 1 comment", rival.data)
        ordered_sections = (b'id="dataset-upload"', b'id="manual-collection"',
                            b'id="collection-overview-title"', b'id="saved-records"')
        positions = [collection.data.index(section) for section in ordered_sections]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn(b"CSV import history", collection.data)

        sentiment = client.get("/sentiment-analysis", query_string={
            "platform": "tiktok", "business": main,
        })
        self.assertIn(b'data-sa-count="pending">1</strong> pending', sentiment.data)
        self.assertIn(b'"percentages": {"negative": 0.0, "neutral": 0.0, "positive": 100.0}', sentiment.data)
        competitor = client.get("/sentiment-analysis?business=Other+Cafe&platform=tiktok&start=2026-11-10")
        self.assertIn(b"<strong>Other Cafe</strong>", competitor.data)
        self.assertIn(b'"date": "2026-11-10", "negative": 1', competitor.data)
        dashboard = client.get("/dashboard?range=custom&start=2026-11-10&end=2026-11-11&platform=tiktok&sentiment=unanalysed")
        self.assertRegex(dashboard.get_data(as_text=True), r"Total comments</span>\s*<strong>1</strong>")
        calendar = client.get(
            "/dashboard?range=all&period=month&platform=tiktok"
            "&sentiment_range=custom&sentiment_start=2026-11-01&sentiment_end=2026-11-30"
        )
        chart = re.search(rb'id="engagementCalendar"[^>]*data-values=\'([^\']+)\'', calendar.data).group(1)
        self.assertEqual([row["date"] for row in json.loads(chart)], ["2026-11-09"])
        self.assertIn(b'"date": "2026-11-10"', calendar.data)
        self.assertIn(b'data-engagement="15"', calendar.data)

        benchmark = client.get("/competitor-benchmarking?platform=tiktok&start=2026-11-09&end=2026-11-10")
        self.assertIn(b'"platformKeys": ["tiktok"]', benchmark.data)
        self.assertRegex(benchmark.get_data(as_text=True), r"Total Comments</p>\s*<strong>2</strong>")
        self.assertIn(b'name="record_published_from" value="2026-11-09"', benchmark.data)
        self.assertIn(b'name="record_published_to" value="2026-11-10"', benchmark.data)
        self.assertEqual(benchmark.data.count(b'class="collection-comment-row"'), 1)
        self.assertRegex(benchmark.get_data(as_text=True), r"Total Interactions</p>\s*<strong>15</strong>")
        benchmark_data = json.loads(re.search(
            r'<script type="application/json" id="benchmark-chart-data">(.*?)</script>',
            benchmark.get_data(as_text=True), re.DOTALL,
        ).group(1))
        benchmark_businesses = {row["name"]: row for row in benchmark_data["businesses"]}
        self.assertEqual(benchmark_businesses[main]["sentiment"]["counts"], {
            "positive": 1, "negative": 0, "neutral": 0,
        })
        self.assertEqual(benchmark_businesses[main]["measured_posts"], 1)
        self.assertEqual(benchmark_businesses[main]["average"], 15)
        self.assertIsNone(benchmark_businesses["Other Cafe"]["average"])
        self.assertEqual(benchmark_businesses["Other Cafe"]["values"]["likes"], 0)
        self.assertIsNone(benchmark_businesses["Other Cafe"]["values"]["shares"])
        reversed_scope = client.get("/competitor-benchmarking?start=2026-11-11&end=2026-11-09")
        self.assertIn(b"Choose valid publication dates", reversed_scope.data)
        self.assertNotIn(b'id="bm-chart-business"', reversed_scope.data)
        self.assertNotIn(b'class="collection-comment-row"', reversed_scope.data)
        self.assertIn(b"Main Business Performance Report", client.get("/reports").data)
        self.assertIn(b"Competitor Benchmarking Report", client.get("/reports?report_type=benchmark").data)
        path = "/reports/export-csv?platform=tiktok&range=custom&start=2026-11-09&end=2026-11-10"
        for mode, expected in (("main", {main}), ("benchmark", {main, "Other Cafe"})):
            response = client.get(f"{path}&report_type={mode}&competitor=Other+Cafe")
            exported = list(csv.DictReader(io.StringIO(response.get_data(as_text=True).lstrip("\ufeff"))))
            self.assertEqual({row["Business Name"] for row in exported}, expected)
            main_row = next(row for row in exported if row["Business Name"] == main)
            self.assertEqual([main_row[key] for key in ("Posts", "Comments", "Total Interactions", "Positive")], ["1", "1", "15", "2"])

    def test_dashboard_and_reports_preserve_missing_metrics_and_website_data(self):
        self.add_comment(1, "A comment without metrics")
        client = self.logged_in_client()

        missing = client.get("/dashboard?range=all&platform=facebook")
        self.assertEqual(missing.status_code, 200)
        self.assertIn(b"Platform Performance", missing.data)
        self.assertIn(b'"likes_available": false', missing.data)
        self.assertIn(b"This metric is not recorded in the matching data.", missing.data)
        self.assertIn(b'data-values=\'[', missing.data)

        with socialbench.app.app_context():
            db = socialbench.get_db()
            post = db.execute(
                """INSERT INTO social_media_data (
                       user_id, platform, competitor_name, business_name,
                       source_type, record_type, post_url, collected_at
                   ) VALUES (1, 'facebook', ?, ?, 'csv_import', 'post',
                             'https://www.facebook.com/suwarin/posts/zero-check', ?)""",
                (
                    socialbench.MAIN_BUSINESS,
                    socialbench.MAIN_BUSINESS,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            post_id = post.lastrowid
            db.execute(
                "UPDATE social_media_data SET likes = 0 WHERE id = ?",
                (post_id,),
            )
            website = db.execute(
                """INSERT INTO social_media_data (
                       user_id, platform, competitor_name, business_name,
                       source_type, record_type, post_caption, likes, views, collected_at
                   ) VALUES (1, 'website', 'Test Bakery', 'Test Bakery',
                             'web_scraper', 'post', 'Website excerpt', 3, 0, ?)""",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
            )
            db.execute(
                "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'neutral')",
                (website.lastrowid,),
            )
            db.commit()

        recorded_zero = client.get("/dashboard?range=all&platform=facebook")
        self.assertEqual(recorded_zero.status_code, 200)
        self.assertIn(b'"likes_available": true', recorded_zero.data)
        self.assertIn(b"<strong>0</strong>", recorded_zero.data)

        website_report = client.get("/reports/print?platform=website")
        self.assertEqual(website_report.status_code, 200)
        self.assertIn(b"Website", website_report.data)
        self.assertIn(b"3", website_report.data)
        self.assertIn(b"1 analysed text item", website_report.data)
        self.assertIn(b"Likes were recorded for 1", website_report.data)
        website_captions = client.get("/sentiment-analysis?kind=post&platform=website&business=Test+Bakery")
        self.assertIn(b'<option value="Test Bakery" selected>', website_captions.data)
        self.assertIn(b'data-sa-count="neutral">1<', website_captions.data)
        self.assertIn(b"1 analysed caption<", website_captions.data)

    def test_dashboard_counts_post_snapshots_and_linked_comments_once(self):
        main = socialbench.MAIN_BUSINESS
        first_url = "https://www.facebook.com/cafe/posts/100"
        with socialbench.app.app_context():
            db = socialbench.get_db()
            posts = [
                ("First post", "100", first_url, 10, 2, 4),
                ("Incomplete snapshot", None, first_url + "?utm_source=csv", 999, None, None),
                ("Second post", "200", None, 4, 0, None),
            ]
            db.executemany(
                """INSERT INTO social_media_data (user_id, platform, business_name, competitor_name,
                       record_type, published_at, post_caption, post_id, post_url, likes, shares, comment_count)
                   VALUES (1, 'facebook', ?, ?, 'post', '2026-09-07', ?, ?, ?, ?, ?, ?)""",
                [(main, main, *post) for post in posts],
            )
            db.executemany(
                """INSERT INTO social_media_data (user_id, platform, business_name, competitor_name,
                       record_type, published_at, comment_text, post_id)
                   VALUES (1, 'facebook', ?, ?, 'comment', '2026-09-08', ?, ?)""",
                [(main, main, f"Review {index}", post_id) for index, post_id in enumerate(("100", "100", "200", None))],
            )
            db.commit()

        html = self.logged_in_client().get("/dashboard?range=all").get_data(as_text=True)
        self.assertRegex(html, r"Total posts collected</span>\s*<strong>2</strong>")
        self.assertRegex(html, r"Total comments</span>\s*<strong>4</strong>")
        self.assertRegex(html, r"Total interactions</span>\s*<strong>22</strong>")
        chart = re.search(r'id="engagementCalendar"[^>]*data-values=\'([^\']+)\'', html).group(1)
        self.assertEqual(json.loads(chart), [
            {"date": "2026-09-07", "posts": 2, "interactions": 21, "likes": 14,
             "shares": 2, "comments": 5, "coverage": {"interactions": 2, "likes": 2, "shares": 2, "comments": 2}},
        ])
        self.assertIn('data-engagement="16"', html)
        self.assertNotIn("Incomplete snapshot", html)

    def test_engagement_calendar_keeps_recorded_zero_and_unavailable_days_distinct(self):
        main = socialbench.MAIN_BUSINESS
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.executemany(
                """INSERT INTO social_media_data (user_id, platform, business_name, competitor_name,
                       record_type, published_at, collected_at, likes, shares, comment_count, views)
                   VALUES (1, ?, ?, ?, 'post', ?, '2026-10-10', ?, ?, ?, ?)""",
                [
                    ("facebook", main, main, "2026-09-07T23:50:00-07:00", 0, 0, 0, 100),
                    ("facebook", main, main, "2026-09-09", None, None, None, 250),
                    ("facebook", main, main, None, 5, 6, 3, 300),
                    ("instagram", main, main, "2026-09-07", 8, 2, 3, 500),
                    ("facebook", "Lepark Thai", "Lepark Thai", "2026-09-07", 10, 3, 4, 500),
                ],
            )
            db.commit()

        client = self.logged_in_client()
        scope = {"range": "custom", "start": "2026-09-07", "end": "2026-09-09", "business": main, "platform": "facebook"}
        html = client.get("/dashboard", query_string=scope).get_data(as_text=True)
        chart = re.search(r'id="engagementCalendar"[^>]*data-values=\'([^\']+)\'', html).group(1)
        self.assertEqual(json.loads(chart), [
            {"date": "2026-09-07", "posts": 1, "interactions": 0, "likes": 0, "shares": 0, "comments": 0,
             "coverage": {"interactions": 1, "likes": 1, "shares": 1, "comments": 1}},
            {"date": "2026-09-09", "posts": 1, "interactions": None, "likes": None, "shares": None,
             "comments": None, "coverage": {}},
        ])
        empty = client.get("/dashboard", query_string={**scope, "start": "2026-09-08", "end": "2026-09-08"})
        self.assertIn(b"No posts with publication dates match these filters.", empty.data)
        self.assertNotIn(b'id="engagementCalendar"', empty.data)

    def test_sentiment_filters_share_the_same_counts_and_use_publication_dates(self):
        main = socialbench.MAIN_BUSINESS
        fixtures = [
            (main, "facebook", "2024-03-03T23:55:00+08:00", "positive", "Makanan sedap"),
            (main, "facebook", "2024-03-04", "neutral", "Menu updated"),
            (main, "facebook", None, "negative", "Makanan tak sedap"),
            (main, "facebook", "2024-03-04", None, "Still pending"),
            ("Lepark Thai", "instagram", "2024-03-04", "negative", "Service lambat"),
        ]
        with socialbench.app.app_context():
            db = socialbench.get_db()
            for business, platform, published, label, text in fixtures:
                record_id = db.execute(
                    """INSERT INTO social_media_data
                       (user_id, platform, business_name, competitor_name, record_type,
                        published_at, collected_at, comment_text)
                       VALUES (1, ?, ?, ?, 'comment', ?, '2025-12-15', ?)""",
                    (platform, business, business, published, text),
                ).lastrowid
                if label:
                    db.execute("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
                               (record_id, label))
            db.commit()
        client = self.logged_in_client()

        def chart(data, attribute):
            return json.loads(re.search(fr"{attribute}='([^']+)'", data).group(1))

        view = client.get("/sentiment-analysis").get_data(as_text=True)
        summary = chart(view, "data-summary")
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["counts"], {"positive": 1, "neutral": 1, "negative": 2})
        self.assertEqual(summary["percentages"], {"positive": 25, "neutral": 25, "negative": 50})
        self.assertIn("1 analysed item has no publication date", view)
        self.assertIn('data-sa-count="pending">1<', view)
        self.assertEqual(view.count('class="sa-kpi sa-surface'), 4)
        self.assertIn("TikTok <span>No analysed data</span>", view)
        self.assertEqual([row["total"] for row in chart(view, "data-platforms")], [3, 1, 0])
        self.assertEqual([row["date"] for row in chart(view, "data-points")], ["2024-03-03", "2024-03-04"])
        weekly = client.get("/sentiment-analysis?period=week").get_data(as_text=True)
        self.assertEqual([row["date"] for row in chart(weekly, "data-points")], ["2024-02-26", "2024-03-04"])
        monthly = client.get("/sentiment-analysis?period=month").get_data(as_text=True)
        self.assertEqual(chart(monthly, "data-points"), [
            {"date": "2024-03-01", "positive": 1, "neutral": 1, "negative": 1}
        ])
        scoped = client.get("/sentiment-analysis", query_string={
            "business": "Lepark Thai Street Food", "platform": "instagram",
            "start": "2024-03-04", "end": "2024-03-04", "sentiment": "negative", "status": "analysed",
        }).get_data(as_text=True)
        self.assertEqual(chart(scoped, "data-summary")["counts"], {"positive": 0, "neutral": 0, "negative": 1})
        self.assertEqual([row["total"] for row in chart(scoped, "data-platforms")], [1])
        self.assertIn("Business Sentiment Comparison", scoped)
        self.assertIn("Too few negative comments", scoped)
        self.assertNotIn("Makanan tak sedap", scoped)
        pending = client.get("/sentiment-analysis?status=pending&start=2024-03-04&end=2024-03-04")
        self.assertIn(b'data-sa-count="pending">1<', pending.data)
        self.assertIn(b'data-sa-count="neutral">0<', pending.data)
        self.assertIn(b"Still pending", pending.data)
        self.assertNotIn(b"data-summary=", pending.data)
        invalid = client.get("/sentiment-analysis?start=2024-03-04&end=2024-02-30")
        self.assertIn(b"Choose valid publication dates", invalid.data)
        self.assertNotIn(b'data-sa-count="total"', invalid.data)
        self.assertNotIn(b"Makanan sedap", invalid.data)
        reversed_dates = client.get("/sentiment-analysis?start=2024-03-04&end=2024-03-03")
        self.assertIn(b'name="start" value="2024-03-04"', reversed_dates.data)
        self.assertIn(b'name="end" value="2024-03-03"', reversed_dates.data)
        selected_feedback = client.get("/sentiment-analysis?feedback_platform=facebook&feedback_sentiment=negative")
        self.assertEqual(selected_feedback.data.count(b"data-feedback-id="), 1)
        self.assertIn(b"Makanan tak sedap", selected_feedback.data)
        self.assertNotIn(b"Service lambat", selected_feedback.data)
        self.assertIn(b'data-sa-count="total">4<', selected_feedback.data)
        other_account = self.logged_in_client(2).get("/sentiment-analysis")
        self.assertIn(b"Understand your customer feedback", other_account.data)
        self.assertNotIn(b"Makanan sedap", other_account.data)
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute("UPDATE social_media_data SET published_at = '2023-01-10' WHERE comment_text = 'Makanan sedap'")
            db.commit()
        wide_view = client.get("/sentiment-analysis").get_data(as_text=True)
        self.assertIn('data-period="month"', wide_view)
        self.assertEqual(chart(wide_view, "data-points")[0]["date"], "2023-01-01")
        daily_view = client.get("/sentiment-analysis?period=day").get_data(as_text=True)
        self.assertEqual(chart(daily_view, "data-points")[0]["date"], "2023-01-10")

    def test_sentiment_feedback_paginates_searches_and_links_to_supporting_comments(self):
        ids = [self.add_comment(1, f"Food quality marker {number}") for number in range(12)]
        private = self.add_comment(1, "Food experience. " * 12 + "End marker @privateuser privacy@example.test")
        self.save_prediction(private, 1, "existing_ml", "positive")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.executemany("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'positive')",
                           [(record_id,) for record_id in [*ids, private]])
            db.commit()
        client = self.logged_in_client()
        first = client.get("/sentiment-analysis")
        self.assertEqual(first.data.count(b"data-feedback-id="), 10)
        self.assertIn(b"View full comment", first.data)
        self.assertIn(b"End marker [handle hidden] [email hidden]", first.data)
        self.assertNotIn(b"privacy@example.test", first.data)
        self.assertIn(b"80.0%", first.data)
        second = client.get("/sentiment-analysis?page=2")
        self.assertEqual(second.data.count(b"data-feedback-id="), 3)
        search = client.get("/sentiment-analysis", query_string={"q": "MARKER 4", "theme": "Food quality"})
        self.assertEqual(search.data.count(b"data-feedback-id="), 1)
        self.assertIn(b"Food quality marker 4", search.data)
        self.assertIn(b"13 comments", search.data)
        self.assertIn(b"View supporting comments", first.data)
        drill = client.get("/sentiment-analysis?feedback_sentiment=negative")
        self.assertIn(b'data-sa-count="positive">13<', drill.data)
        self.assertIn(b"No comments match this view", drill.data)

    def test_sentiment_analysis_button_only_processes_pending_items_in_the_view(self):
        first = self.add_comment(1, "Makanan sedap sangat")
        second = self.add_comment(1, "Service lambat sangat")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute("UPDATE social_media_data SET platform = 'instagram' WHERE id = ?", (second,))
            db.commit()
        client = self.logged_in_client()
        client.get("/sentiment-analysis?platform=facebook&status=pending")
        with client.session_transaction() as user_session:
            token = user_session["sentiment_action_token"]
        path = "/sentiment-analysis/analyze"
        self.assertEqual(client.post(path, data={"platform": "facebook"}).status_code, 400)
        with patch.object(socialbench, "_analyse_comment_ids") as analysis:
            invalid = client.post(path, data={"csrf_token": token, "start": "2026-10-03", "end": "2026-10-01"},
                                  follow_redirects=True)
            self.assertIn(b"Choose valid publication dates", invalid.data)
            analysis.assert_not_called()
        with patch.object(socialbench, "MASTER_DATASET_PATH", Path(self.temp_root.name) / "sentiment-action.csv"):
            result = client.post(path, data={"csrf_token": token, "platform": "facebook", "status": "pending"},
                                 follow_redirects=True)
        self.assertIn(b"Sentiment analysis completed for 1 text item", result.data)
        with socialbench.app.app_context():
            db = socialbench.get_db()
            record = db.execute("SELECT social_media_data_id, sentiment FROM sentiment_analysis").fetchone()
            self.assertEqual(tuple(record), (first, "positive"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sentiment_analysis").fetchone()[0], 1)
        self.assertIn(b'data-sa-count="pending">1<', client.get("/sentiment-analysis?platform=instagram").data)

    def test_sentiment_provider_is_opt_in_uses_aggregates_and_reuses_a_response(self):
        ids = [self.add_comment(1, "Food comment with private text " + str(index)) for index in range(10)]
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.executemany("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'positive')",
                           [(record_id,) for record_id in ids])
            db.commit()
        client = self.logged_in_client()
        route = "/sentiment-analysis"
        with patch.dict(socialbench.os.environ, {"SOCIALBENCH_INSIGHTS_URL": "https://example.test/insights"}), patch.object(
            socialbench, "_dashboard_insights_provider", return_value="Provider summary."
        ) as provider:
            self.assertIn(b"Generate insights", client.get(route).data)
            provider.assert_not_called()
            self.assertEqual(client.post(route, data={"csrf_token": "wrong"}).status_code, 400)
            with client.session_transaction() as user_session:
                token = user_session["sentiment_action_token"]
            self.assertEqual(client.post(route + "?start=invalid", data={"csrf_token": token}).status_code, 400)
            with patch.object(socialbench, "_dashboard_insights_provider", side_effect=OSError("Unavailable")):
                failure = client.post(route, data={"csrf_token": token})
                self.assertIn(b"The insights service could not respond.", failure.data)
                self.assertIn(b"Of 10 analysed comments", failure.data)
            for _ in range(2):
                self.assertIn(b"Provider summary.", client.post(route, data={"csrf_token": token}).data)
            provider.assert_called_once()
            evidence = provider.call_args.args[2]
            self.assertNotIn("private text", json.dumps(evidence))
            self.assertEqual(evidence["summary"]["total"], 10)
            self.assertEqual(evidence["themes"][0]["count"], 10)
            self.assertNotIn("ids", evidence["themes"][0])

    def test_report_pdf_and_print_share_the_filtered_scope(self):
        client = self.logged_in_client()
        main = socialbench.MAIN_BUSINESS
        rows = [
            (1, main, "facebook", "2026-11-11", "positive", 3),
            (1, "Lepark Thai", "facebook", "2026-11-11", "negative", 0),
            (1, "Unselected competitor", "facebook", "2026-11-11", "neutral", 20),
            (1, main, "instagram", "2026-11-11", "neutral", 40),
            (1, main, "facebook", None, "neutral", 30),
            (2, main, "facebook", "2026-11-11", "positive", 80),
        ]
        with socialbench.app.app_context():
            db = socialbench.get_db()
            for user, business, platform, published, label, likes in rows:
                record_id = db.execute(
                    """INSERT INTO social_media_data
                       (user_id, competitor_name, business_name, platform, record_type,
                        published_at, collected_at, comment_text, likes)
                       VALUES (?, ?, ?, ?, 'comment', ?, '2026-11-11', 'private comment text', ?)""",
                    (user, business, business, platform, published, likes),
                ).lastrowid
                db.execute("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
                           (record_id, label))
            db.commit()

        filters = {"platform": "facebook", "range": "custom", "start": "2026-11-11", "end": "2026-11-11"}
        summary = client.get("/reports", query_string=filters)
        self.assertEqual(summary.status_code, 200)
        self.assertNotIn(b'id="report-summary"', summary.data)
        self.assertNotIn(b'aria-label="Report actions"', summary.data)
        with client.session_transaction() as user_session:
            token = user_session["report_generation_token"]
        summary = client.post("/reports", data={**filters, "csrf_token": token}, follow_redirects=True)
        self.assertIn(b'id="report-summary"', summary.data)
        self.assertIn(b"Report generated", summary.data)
        self.assertIn(b"<dt>Generated on</dt>", summary.data)
        self.assertIn(b"<dt>Records included</dt><dd>1</dd>", summary.data)
        self.assertNotIn(b'class="report-paper"', summary.data)
        self.assertNotIn(b"image/svg+xml;base64", summary.data)
        main_print = client.get("/reports/print", query_string=filters)
        self.assertEqual(main_print.status_code, 200)
        for expected in (b"Main Business Performance Report", b"1 analysed text item", b"image/svg+xml;base64"):
            self.assertIn(expected, main_print.data)
        for excluded in (b"Lepark Thai", b"workspace-sidebar", b"private comment text"):
            self.assertNotIn(excluded, main_print.data)
        benchmark = {**filters, "report_type": "benchmark", "competitor": "Lepark Thai Street Food"}
        benchmark_summary = client.post("/reports", data={**benchmark, "csrf_token": token}, follow_redirects=True)
        self.assertIn(b"<dt>Records included</dt><dd>2</dd>", benchmark_summary.data)
        self.assertIn(b"Suwarin Jinda Cafe, Lepark Thai Street Food", benchmark_summary.data)
        self.assertNotIn(b"Report generated", client.get("/reports?generated=1").data)
        self.assertNotIn(b'class="report-paper"', benchmark_summary.data)
        preview = client.get("/reports/print", query_string=benchmark)
        self.assertIn(b"Lepark Thai Street Food", preview.data)
        self.assertNotIn(b"Unselected competitor", preview.data)
        self.assertIn(b"2 analysed text items", preview.data)
        self.assertIn(b"Engagement by business", preview.data)
        self.assertNotIn(b"Engagement by business and platform", preview.data)
        self.assertNotIn(b"Coverage by business and platform", preview.data)
        across_platforms = client.get("/reports/print", query_string={**benchmark, "platform": ""})
        self.assertIn(b"Engagement by business and platform", across_platforms.data)
        self.assertIn(b"Coverage by business and platform", across_platforms.data)

        pdf = client.get("/reports/export-pdf", query_string=benchmark)
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertIn("SocialBenchAI_Competitor_Benchmarking_Report_", pdf.headers["Content-Disposition"])
        self.assertIn("no-store", pdf.headers["Cache-Control"])
        self.assertTrue(pdf.data.startswith(b"%PDF-"))
        self.assertIn(b"/MediaBox [ 0 0 595.2756 841.8898 ]", pdf.data)
        self.assertGreaterEqual(len(re.findall(rb"/Type /Page\b", pdf.data)), 2)
        csv_report = client.get("/reports/export-csv", query_string=benchmark)
        self.assertIn(b"Lepark Thai,Facebook,0,1,0", csv_report.data)
        self.assertNotIn(b"Unselected competitor", csv_report.data)
        for route in ("/reports/print", "/reports/export-pdf"):
            self.assertEqual(socialbench.app.test_client().get(route).status_code, 302)
            self.assertEqual(client.get(route, query_string={**filters, "end": "2026-11-10"}).status_code, 400)
            self.assertEqual(client.get(route, query_string={"platform": "tiktok"}).status_code, 422)

    def test_report_generation_respects_selected_sections(self):
        self.add_comment(1, "Suwarin test comment")
        client = self.logged_in_client()
        client.get("/reports")
        with client.session_transaction() as user_session:
            token = user_session["report_generation_token"]
        self.assertEqual(client.post("/reports", data={"report_type": "main"}).status_code, 400)
        report = client.post("/reports", data={
            "csrf_token": token, "report_type": "main", "sections_mode": "custom", "section": "coverage",
        }, follow_redirects=True)
        self.assertEqual(report.status_code, 200)
        self.assertTrue(report.request.path == "/reports")
        self.assertIn(b"Report generated", report.data)
        self.assertIn(b"<dt>Records included</dt><dd>1</dd>", report.data)
        self.assertNotIn(b'class="report-paper"', report.data)
        self.assertNotIn(b"Data Collection and Activity", report.data)
        self.assertNotIn(b"image/svg+xml;base64", report.data)
        self.assertIn(b"Save as PDF", report.data)
        preview = client.get("/reports/print", query_string=report.request.args)
        self.assertIn(b"Back to Reports", preview.data)
        self.assertIn(b"Data Collection and Activity", preview.data)
        self.assertNotIn(b'id="document-sentiment"', preview.data)
        self.assertNotIn(b"image/svg+xml;base64", preview.data)
        invalid = client.post("/reports", data={
            "csrf_token": token, "report_type": "benchmark", "competitor_mode": "selected",
        })
        self.assertEqual(invalid.status_code, 400)
        self.assertIn(b"Select at least one registered competitor", invalid.data)
        self.assertNotIn(b'id="report-summary"', invalid.data)
        reversed_dates = client.post("/reports", data={
            "csrf_token": token, "range": "custom", "start": "2026-11-12", "end": "2026-11-11",
        })
        self.assertEqual(reversed_dates.status_code, 400)
        self.assertIn(b'value="2026-11-12"', reversed_dates.data)
        self.assertIn(b'value="2026-11-11"', reversed_dates.data)
        empty = client.post("/reports", data={"csrf_token": token, "platform": "tiktok"})
        self.assertIn(b"No saved records match these settings", empty.data)
        self.assertNotIn(b'aria-label="Report actions"', empty.data)

    def test_report_links_keep_the_generation_date_and_relative_scope(self):
        class ReportClock(datetime):
            current = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

        record_id = self.add_comment(1, "A dated comment")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute("UPDATE social_media_data SET published_at = '2026-11-11' WHERE id = ?", (record_id,))
            db.commit()
        client = self.logged_in_client()
        client.get("/reports")
        with client.session_transaction() as user_session:
            token = user_session["report_generation_token"]

        with patch.object(socialbench, "datetime", ReportClock):
            summary = client.post("/reports", data={"csrf_token": token, "range": "today"}, follow_redirects=True)
            self.assertIn(b"Report generated", summary.data)
            params = summary.request.args
            ReportClock.current += timedelta(days=1)
            restored = client.get("/reports", query_string=params)
            self.assertIn(b"<dt>Records included</dt><dd>1</dd>", restored.data)
            self.assertIn(b'datetime="2026-11-11"', restored.data)
            preview = client.get("/reports/print", query_string=params)
            self.assertEqual(preview.status_code, 200)
            self.assertIn(b'generated=' + params["generated"].encode(), preview.data)
            pdf = client.get("/reports/export-pdf", query_string=params)
            self.assertIn("2026-11-11.pdf", pdf.headers["Content-Disposition"])
            mismatched = params.copy()
            mismatched["platform"] = "tiktok"
            self.assertNotIn(b'id="report-summary"', client.get("/reports", query_string=mismatched).data)

    def test_report_ai_generation_is_opt_in_aggregate_and_cached(self):
        ids = [self.add_comment(1, f"Confidential comment {index}") for index in range(10)]
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.executemany("INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'neutral')",
                           [(record_id,) for record_id in ids])
            db.commit()
        client = self.logged_in_client()
        with patch.dict(socialbench.os.environ, {"SOCIALBENCH_INSIGHTS_URL": "https://example.test/insights"}), patch.object(
            socialbench, "_dashboard_insights_provider", return_value="Evidence-based summary."
        ) as provider:
            self.assertIn(b"Include AI insights", client.get("/reports").data)
            provider.assert_not_called()
            with client.session_transaction() as user_session:
                token = user_session["report_generation_token"]
            data = {"csrf_token": token, "report_type": "main", "ai": "1"}
            for _ in range(2):
                result = client.post("/reports", data=data, follow_redirects=True)
                self.assertIn(b"Report generated", result.data)
                self.assertNotIn(b"Evidence-based summary.", result.data)
            self.assertIn(b"Evidence-based summary.", client.get("/reports/print?ai=1").data)
            provider.assert_called_once()
            self.assertNotIn("Confidential comment", json.dumps(provider.call_args.args[2]))


if __name__ == "__main__":
    unittest.main()
