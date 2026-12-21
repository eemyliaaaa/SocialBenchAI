"""Strategy calculations and account isolation on temporary data."""
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import app as api
from strategy_lab import analyze


class StrategyTests(unittest.TestCase):
    def test_equal_windows_and_opportunity_threshold(self):
        def row(day, business, sentiment, text="slow service"):
            return dict(published_at=day, business_name=business, sentiment=sentiment, text=text, platform="facebook")
        rows = [row("2026-12-20", "SIAM", "negative") for _ in range(3)]
        rows += [row("2026-12-20", api.MAIN_BUSINESS, "negative"),
                 row("2026-12-14", api.MAIN_BUSINESS, "positive"),
                 row("2026-12-13", api.MAIN_BUSINESS, "positive"),
                 row("2026-12-06", api.MAIN_BUSINESS, "negative")]
        result = analyze(rows, api.MAIN_BUSINESS, api.SENTIMENT_THEME_PATTERNS, api._matching_feedback_themes, date(2026, 12, 20))
        self.assertEqual(result["change"], 50)
        self.assertEqual(len(result["current"]), 2)
        self.assertEqual(len(result["before"]), 1)
        self.assertEqual(len(result["opportunities"]), 2)
        self.assertTrue(all(len(o["evidence"]) == 3 for o in result["opportunities"]))
        self.assertEqual(len(result["tasks"]), 2)

    def test_routes_csrf_and_private_task_state(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(api, "DATABASE", root / "test.db"))
        self.enterContext(patch.object(api, "MASTER_DATASET_PATH", root / "master.csv"))
        self.enterContext(patch.dict(api.app.config, TESTING=True, SECRET_KEY="strategy-test"))
        with api.app.app_context():
            api.init_db()
            db = api.get_db()
            for uid in (1, 2):
                db.execute("INSERT INTO users(id,name,email,password_hash,created_at) VALUES (?,?,?,?,?)", (uid, "Test", f"{uid}@example.test", "unused", "2026-01-01"))
            for uid, business, text in ((1, api.MAIN_BUSINESS, "slow service contact me@example.test"), (2, "SIAM", "private other workspace service")):
                cursor = db.execute("""INSERT INTO social_media_data(user_id,platform,competitor_name,business_name,comment_text,published_at)
                    VALUES (?, 'facebook', ?, ?, ?, ?)""", (uid, business, business, text, date.today().isoformat()))
                db.execute("INSERT INTO sentiment_analysis(social_media_data_id,sentiment) VALUES (?, 'negative')", (cursor.lastrowid,))
            db.commit()
        client = api.app.test_client()
        self.assertEqual(client.get("/strategy-lab").status_code, 302)
        with client.session_transaction() as state:
            state["user_id"] = 1
        page = client.get("/strategy-lab")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"No recurring competitor signals", page.data)
        self.assertIn(b"[email hidden]", page.data)
        self.assertNotIn(b"me@example.test", page.data)
        self.assertNotIn(b"private other workspace", page.data)
        self.assertEqual(client.post("/strategy-lab", data={"theme": "Food quality", "status": "Completed"}).status_code, 400)
        with client.session_transaction() as state:
            token = state["strategy_csrf"]
        self.assertEqual(client.post("/strategy-lab", data={"csrf_token": token, "theme": "Food quality", "status": "Completed"}).status_code, 302)
        self.assertIn(b'class="sl-completed"', client.get("/strategy-lab").data)
        with client.session_transaction() as state:
            state["user_id"] = 2
        self.assertNotIn(b'class="sl-completed"', client.get("/strategy-lab").data)
        self.assertEqual(client.get("/strategy-lab?end=0001-01-01").status_code, 400)


if __name__ == "__main__":
    unittest.main()
