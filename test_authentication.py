"""Exercise the authentication forms and recovery lifecycle on isolated SQLite data."""

import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import app as socialbench


class AuthenticationTests(unittest.TestCase):
    email = "workspace@example.test"
    password = "TestPassword123!"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="socialbench-auth-")))
        self.enterContext(patch.object(socialbench, "DATABASE", root / "auth.db"))
        self.enterContext(patch.object(socialbench, "MASTER_DATASET_PATH", root / "master.csv"))
        self.enterContext(patch.dict(socialbench.app.config, {"TESTING": True, "SECRET_KEY": "test-only-session-key"}))
        with socialbench.app.app_context():
            socialbench.init_db()
        self.client = socialbench.app.test_client()

    def register(self, **overrides):
        return self.client.post("/register", data={
            "name": "Workspace Owner", "email": self.email, "password": self.password, **overrides,
        })

    def test_mode_links_and_server_validation(self):
        signin = self.client.get("/login")
        self.assertIn(b'id="signinForm"', signin.data)
        self.assertIn(b'href="/login?mode=signup"', signin.data)
        self.assertNotIn(b'id="signupForm"', signin.data)
        signup = self.client.get("/login?mode=signup")
        self.assertIn(b'id="signupForm"', signup.data)
        self.assertIn(b'name="confirm_password"', signup.data)

        for fields, message in (
            ({"name": "X"}, b"Enter a name between 2 and 100 characters."),
            ({"email": "bad-email"}, b"Please enter a valid email address."),
            ({"password": "short"}, b"Your password must contain at least 8 characters."),
            ({"confirm_password": "OtherPassword456!"}, b"The passwords do not match."),
        ):
            with self.subTest(fields=fields):
                response = self.register(**fields)
                self.assertEqual(response.location, "/login?mode=signup")
                signup = self.client.get(response.location)
                self.assertIn(message, signup.data)
                self.assertIn(b'id="signupForm"', signup.data)
                self.assertNotIn(self.password.encode(), signup.data)
        self.assertEqual(self.register(confirm_password=self.password).location, "/dashboard")
        with self.client.session_transaction() as session:
            self.assertEqual(session["user_email"], self.email)
        self.client.post("/logout")
        self.assertEqual(self.register().location, "/login?mode=signup")
        self.assertIn(b"An account with this email already exists.", self.client.get("/login?mode=signup").data)

    def test_sign_in_preserves_error_and_remember_me_behavior(self):
        self.register()
        self.client.post("/logout")
        invalid = self.client.post("/login", data={"email": self.email, "password": "bad-password"})
        self.assertEqual(invalid.status_code, 401)
        self.assertIn(b"Incorrect email or password.", invalid.data)
        self.assertIn(self.email.encode(), invalid.data)
        self.assertNotIn(b"bad-password", invalid.data)
        for remember in (False, True):
            with self.subTest(remember=remember):
                data = {"email": self.email, "password": self.password}
                if remember:
                    data["remember"] = "on"
                self.assertEqual(self.client.post("/login", data=data).location, "/dashboard")
                with self.client.session_transaction() as session:
                    self.assertIs(session.permanent, remember)
                self.client.post("/logout")

    def test_recovery_form_and_single_use_reset(self):
        self.register()
        self.client.post("/logout")
        self.assertIn(b"Please enter a valid email address.", self.client.post(
            "/forgot-password", data={"email": "invalid"}).data)
        with patch.object(socialbench, "DEBUG", True):
            unknown = self.client.post("/forgot-password", data={"email": "unknown@example.test"}, follow_redirects=True)
            self.assertIn(b"If an account exists", unknown.data)
            self.assertNotIn(b"Open password reset", unknown.data)
            recovery = self.client.post("/forgot-password", data={"email": self.email}, follow_redirects=True)
        self.assertIn(b"Open password reset", recovery.data)
        link = re.search(rb'href="([^"]+/reset-password/[^"/]+)"', recovery.data)
        self.assertIsNotNone(link)
        reset = urlsplit(link.group(1).decode()).path
        self.assertIn(b'id="resetPasswordForm"', self.client.get(reset).data)
        mismatch = self.client.post(reset, data={"password": "NewPassword456!", "confirm_password": "OtherPassword456!"})
        self.assertEqual(mismatch.status_code, 400)
        self.assertIn(b"The passwords do not match.", mismatch.data)
        changed = self.client.post(reset, data={"password": "NewPassword456!", "confirm_password": "NewPassword456!"})
        self.assertEqual(changed.location, "/login")
        self.assertIn(b"Password updated successfully.", self.client.get(changed.location).data)
        used = self.client.get(reset)
        self.assertEqual(used.status_code, 400)
        self.assertIn(b"Request New Reset Link", used.data)
        self.assertEqual(self.client.post("/login", data={"email": self.email, "password": self.password}).status_code, 401)
        self.assertEqual(self.client.post("/login", data={"email": self.email, "password": "NewPassword456!"}).location, "/dashboard")

    def test_production_recovery_dispatch_and_expired_link(self):
        self.register()
        self.client.post("/logout")
        with patch.object(socialbench, "DEBUG", False), patch.dict(os.environ, {
            "PUBLIC_BASE_URL": "https://socialbench.example.test",
        }), patch.object(socialbench, "send_password_reset_email") as send:
            response = self.client.post("/forgot-password", data={"email": self.email}, follow_redirects=True)
        self.assertIn(b"If an account exists", response.data)
        self.assertNotIn(b"Open password reset", response.data)
        send.assert_called_once()
        recipient, url = send.call_args.args
        self.assertEqual(recipient, self.email)
        self.assertEqual(urlsplit(url).netloc, "socialbench.example.test")
        with socialbench.app.app_context():
            db = socialbench.get_db()
            db.execute("UPDATE password_resets SET expires_at = ?", ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),))
            db.commit()
        expired = self.client.get(urlsplit(url).path)
        self.assertEqual(expired.status_code, 400)
        self.assertIn(b"This password reset link has expired.", expired.data)
