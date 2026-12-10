"""Account deletion tests using isolated SQLite and Master CSV files."""

import csv
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app as socialbench


class AccountDeletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_database = socialbench.DATABASE
        cls.original_master_csv = socialbench.MASTER_DATASET_PATH
        cls.temp_root = tempfile.TemporaryDirectory(prefix="socialbench-delete-tests-")
        socialbench.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        socialbench.DATABASE = cls.original_database
        socialbench.MASTER_DATASET_PATH = cls.original_master_csv
        cls.temp_root.cleanup()

    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp(
            prefix=f"{self._testMethodName}-", dir=self.temp_root.name
        ))
        socialbench.DATABASE = self.test_dir / "accounts.sqlite3"
        socialbench.MASTER_DATASET_PATH = self.test_dir / "master.csv"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        with socialbench.app.app_context():
            socialbench.init_db()
            db = socialbench.get_db()
            first = db.execute(
                "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                ("First User", "first-delete@example.test", socialbench.generate_password_hash("FirstPass1!"), now),
            )
            second = db.execute(
                "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                ("Second User", "second-delete@example.test", socialbench.generate_password_hash("SecondPass1!"), now),
            )
            self.first_user_id = first.lastrowid
            self.second_user_id = second.lastrowid

            self.record_ids = {}
            for user_id, platform in (
                (self.first_user_id, "facebook"),
                (self.second_user_id, "instagram"),
            ):
                run = db.execute(
                    """INSERT INTO collection_runs (
                           user_id, platform, business_name, source_type, started_at
                       ) VALUES (?, ?, ?, ?, ?)""",
                    (user_id, platform, "Test Business", "official_api", now),
                )
                record = db.execute(
                    """INSERT INTO social_media_data (
                           user_id, platform, competitor_name, business_name,
                           source_type, record_type, comment_text, collected_at,
                           collection_run_id
                       ) VALUES (?, ?, ?, ?, 'manual', 'comment', ?, ?, ?)""",
                    (user_id, platform, "Test Business", "Test Business", f"Private feedback for {user_id}", now, run.lastrowid),
                )
                record_id = record.lastrowid
                self.record_ids[user_id] = record_id
                db.execute(
                    "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, 'neutral')",
                    (record_id,),
                )
                db.execute(
                    """INSERT INTO sentiment_predictions (
                           social_media_data_id, user_id, model_name, sentiment,
                           confidence, explanation, analyzed_at
                       ) VALUES (?, ?, 'existing_ml', 'neutral', 0.8, ?, ?)""",
                    (record_id, user_id, "Private explanation", now),
                )
                db.execute(
                    "INSERT INTO login_activity (user_id, logged_in_at, device, browser) VALUES (?, ?, ?, ?)",
                    (user_id, now, "test device", "test browser"),
                )
                db.execute("INSERT INTO user_settings (user_id) VALUES (?)", (user_id,))
                db.execute(
                    "INSERT INTO password_resets (user_id, token_hash, expires_at) VALUES (?, ?, ?)",
                    (user_id, f"test-reset-token-{user_id}", now),
                )

            db.commit()
            _, refresh_error = socialbench.refresh_master_dataset(db)
            self.assertIsNone(refresh_error)

        self.client = socialbench.app.test_client()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def profile_session_and_token(self, user_id=None):
        user_id = user_id or self.first_user_id
        with self.client.session_transaction() as user_session:
            user_session["user_id"] = user_id
            user_session["user_name"] = "First User"
            user_session["user_email"] = "first-delete@example.test"
        response = self.client.get("/profile")
        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as user_session:
            token = user_session.get("delete_account_csrf_token")
        self.assertTrue(token)
        return response, token

    def read_master_rows(self):
        with socialbench.MASTER_DATASET_PATH.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def count_for_user(self, table, user_id):
        with socialbench.app.app_context():
            if table == "users":
                return socialbench.get_db().execute(
                    "SELECT COUNT(*) FROM users WHERE id = ?", (user_id,)
                ).fetchone()[0]
            if table == "sentiment_analysis":
                return socialbench.get_db().execute(
                    """SELECT COUNT(*) FROM sentiment_analysis AS sa
                       JOIN social_media_data AS sm
                         ON sm.id = sa.social_media_data_id
                       WHERE sm.user_id = ?""",
                    (user_id,),
                ).fetchone()[0]
            return socialbench.get_db().execute(
                f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (user_id,)
            ).fetchone()[0]

    def test_profile_account_data_keeps_the_delete_confirmation(self):
        response, _ = self.profile_session_and_token()
        html = response.get_data(as_text=True)

        self.assertIn("Account data", html)
        self.assertIn("Delete Account", html)
        self.assertIn('id="deleteAccountDialog"', html)
        self.assertIn('type="button" class="profile-delete-trigger"', html)
        self.assertIn("Confirm your current password", html)
        self.assertIn("dialog.showModal()", html)
        self.assertIn('action="/delete-account"', html)

    def test_csrf_and_wrong_password_do_not_delete_account(self):
        _, token = self.profile_session_and_token()
        no_csrf = self.client.post(
            "/delete-account",
            data={"current_password": "FirstPass1!"},
        )
        self.assertEqual(no_csrf.status_code, 302)
        self.assertEqual(self.count_for_user("users", self.first_user_id), 1)

        invalid_csrf = self.client.post(
            "/delete-account",
            data={"csrf_token": "非ASCII token", "current_password": "FirstPass1!"},
        )
        self.assertEqual(invalid_csrf.status_code, 302)
        self.assertEqual(self.count_for_user("users", self.first_user_id), 1)

        wrong_password = self.client.post(
            "/delete-account",
            data={"csrf_token": token, "current_password": "wrong password"},
            follow_redirects=True,
        )
        self.assertEqual(wrong_password.status_code, 200)
        self.assertIn(b"current password is incorrect", wrong_password.data)
        self.assertEqual(self.count_for_user("users", self.first_user_id), 1)
        self.assertEqual(self.count_for_user("social_media_data", self.first_user_id), 1)
        self.assertEqual(len(self.read_master_rows()), 2)

    def test_delete_cascades_only_current_user_and_syncs_csv_and_session(self):
        _, token = self.profile_session_and_token()
        response = self.client.post(
            "/delete-account",
            data={
                "csrf_token": token,
                "current_password": "FirstPass1!",
                # The endpoint must ignore a forged target ID.
                "user_id": self.second_user_id,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/login"))
        confirmation = self.client.get(response.headers["Location"])
        self.assertIn(b"Your account and associated data have been permanently deleted.", confirmation.data)

        with self.client.session_transaction() as user_session:
            self.assertNotIn("user_id", user_session)
            self.assertNotIn("user_name", user_session)
            self.assertNotIn("user_email", user_session)
            self.assertNotIn("delete_account_csrf_token", user_session)

        authenticated_page = self.client.get("/profile")
        self.assertEqual(authenticated_page.status_code, 302)
        self.assertTrue(authenticated_page.headers["Location"].endswith("/login"))

        with socialbench.app.app_context():
            db = socialbench.get_db()
            self.assertIsNone(db.execute(
                "SELECT id FROM users WHERE id = ?", (self.first_user_id,)
            ).fetchone())
            self.assertIsNotNone(db.execute(
                "SELECT id FROM users WHERE id = ?", (self.second_user_id,)
            ).fetchone())
            for table in (
                "password_resets", "collection_runs", "social_media_data",
                "sentiment_analysis", "sentiment_predictions", "login_activity",
                "user_settings",
            ):
                if table == "sentiment_analysis":
                    query = """SELECT COUNT(*) FROM sentiment_analysis AS sa
                               JOIN social_media_data AS sm
                                 ON sm.id = sa.social_media_data_id
                               WHERE sm.user_id = ?"""
                else:
                    query = f"SELECT COUNT(*) FROM {table} WHERE user_id = ?"
                self.assertEqual(db.execute(query, (self.first_user_id,)).fetchone()[0], 0, table)
                self.assertEqual(db.execute(query, (self.second_user_id,)).fetchone()[0], 1, table)

        rows = self.read_master_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["user_id"], str(self.second_user_id))
        self.assertEqual(rows[0]["record_id"], str(self.record_ids[self.second_user_id]))

    def test_csv_failure_rolls_back_account_deletion(self):
        _, token = self.profile_session_and_token()
        original_csv = self.read_master_rows()
        with patch.object(
            socialbench,
            "_write_master_csv_atomically",
            side_effect=OSError("test-only CSV write failure"),
        ):
            response = self.client.post(
                "/delete-account",
                data={"csrf_token": token, "current_password": "FirstPass1!"},
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Account deletion could not be completed", response.data)
        self.assertEqual(self.count_for_user("users", self.first_user_id), 1)
        self.assertEqual(self.count_for_user("social_media_data", self.first_user_id), 1)
        self.assertEqual(self.read_master_rows(), original_csv)
        with self.client.session_transaction() as user_session:
            self.assertEqual(user_session.get("user_id"), self.first_user_id)

    def test_delete_route_requires_login(self):
        response = self.client.post(
            "/delete-account",
            data={"csrf_token": "anything", "current_password": "FirstPass1!"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/login"))
        self.assertEqual(self.count_for_user("users", self.first_user_id), 1)
