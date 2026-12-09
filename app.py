import os
import re
import math
import sqlite3
import secrets
import hashlib
import json
import csv
import io
import tempfile
import smtplib
import ssl
from email.message import EmailMessage

from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    g,
    abort,
    Response,
    jsonify,
)
from werkzeug.security import (
    generate_password_hash,
    check_password_hash,
)
from dotenv import load_dotenv

# Load project-root settings before importing local modules that may inspect
# environment-backed configuration. Existing process variables take precedence.
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

from sentiment_models import (
    has_prediction_model,
    load_active_model,
    load_evaluation_metrics,
    normalize_sentiment_batch,
)


# ==========================================
# 1. APPLICATION CONFIGURATION
# ==========================================

DATABASE = Path(os.environ.get("SOCIALBENCH_DATABASE") or BASE_DIR / "socialbench.db")

app = Flask(__name__)

DEBUG = os.environ.get("FLASK_DEBUG", "false").lower() in {
    "1", "true", "yes", "on"
}

secret_key = os.environ.get("SECRET_KEY")
if not secret_key:
    if not DEBUG:
        raise RuntimeError(
            "SECRET_KEY must be set when FLASK_DEBUG is disabled. "
            "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    # A throwaway key is acceptable for local development only. Sessions
    # expire when the development server restarts.
    secret_key = secrets.token_hex(32)

app.config["SECRET_KEY"] = secret_key

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = (
    os.environ.get("COOKIE_SECURE", "false" if DEBUG else "true").lower()
    in {"1", "true", "yes", "on"}
)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

DEFAULT_USER_PREFERENCES = {
    "language": "en",
    "date_format": "DD/MM/YYYY",
    "time_format": "24-hour",
    "dashboard_date_range": "all",
    "theme_mode": "light",
    "theme_color": "pastel",
    "notify_data_collection": 1,
    "notify_sentiment": 1,
    "notify_reports": 1,
    "notify_system": 1,
    "default_platform": "",
    "default_business": "",
    "report_export_format": "csv",
}

# ==========================================
# 2. DATABASE CONNECTION
# ==========================================

def _social_post_key(url):
    """Compare copied links while ignoring tracking parameters and fragments."""
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if host in {"www.facebook.com", "m.facebook.com", "web.facebook.com"}:
            host = "facebook.com"
        else:
            host = host.removeprefix("www.")
        tracking = {"fbclid", "mibextid", "igsh", "igshid", "_r", "_t"}
        query = urlencode(sorted(
            (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key.lower() not in tracking and not key.lower().startswith("utm_")
        ))
        return host + parsed.path.rstrip("/") + ("?" + query if query else "")
    except ValueError:
        return url


def get_db():
    """Open one SQLite connection per application request."""

    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.create_function("social_post_key", 1, _social_post_key, deterministic=True)
        g.db.execute("PRAGMA foreign_keys = ON")

    return g.db


@app.teardown_appcontext
def close_db(error=None):
    """Close the database connection after each request."""

    db = g.pop("db", None)

    if db is not None:
        db.close()



def init_db():
    """Create tables and safely migrate the social media data schema."""

    db = get_db()

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS password_resets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            used INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS collection_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            business_name TEXT NOT NULL DEFAULT '',
            account_name TEXT,
            account_url TEXT,
            post_url TEXT,
            source_type TEXT NOT NULL,
            collection_limit INTEGER,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            posts_collected INTEGER NOT NULL DEFAULT 0,
            comments_collected INTEGER NOT NULL DEFAULT 0,
            records_returned INTEGER,
            successful_records INTEGER NOT NULL DEFAULT 0,
            failed_records INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'completed', 'partial', 'failed', 'unavailable')),
            error_summary TEXT,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS social_media_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            competitor_name TEXT NOT NULL,
            business_name TEXT,
            business_type TEXT,
            account_name TEXT,
            account_url TEXT,
            post_url TEXT,
            source_type TEXT NOT NULL DEFAULT 'manual',
            record_type TEXT NOT NULL DEFAULT 'comment'
                CHECK (record_type IN ('post', 'comment')),
            external_id TEXT,
            post_id TEXT,
            post_type TEXT,
            post_caption TEXT,
            published_at TEXT,
            post_published_at TEXT,
            comment_text TEXT,
            likes INTEGER CHECK (likes IS NULL OR likes >= 0),
            shares INTEGER CHECK (shares IS NULL OR shares >= 0),
            views INTEGER CHECK (views IS NULL OR views >= 0),
            comment_count INTEGER CHECK (comment_count IS NULL OR comment_count >= 0),
            collected_at TEXT,
            created_at TEXT,
            collection_run_id INTEGER,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE,
            FOREIGN KEY (collection_run_id)
                REFERENCES collection_runs(id)
                ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS sentiment_analysis (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            social_media_data_id INTEGER NOT NULL UNIQUE,
            sentiment TEXT NOT NULL
                CHECK (sentiment IN ('positive', 'negative', 'neutral')),
            FOREIGN KEY (social_media_data_id)
                REFERENCES social_media_data(id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS sentiment_predictions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            social_media_data_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            model_name TEXT NOT NULL
                CHECK (model_name = 'existing_ml'),
            sentiment TEXT NOT NULL
                CHECK (sentiment IN ('positive', 'negative', 'neutral')),
            confidence REAL CHECK (
                confidence IS NULL OR (confidence >= 0 AND confidence <= 1)
            ),
            explanation TEXT,
            analyzed_at TEXT NOT NULL,
            UNIQUE (social_media_data_id, model_name),
            FOREIGN KEY (social_media_data_id)
                REFERENCES social_media_data(id)
                ON DELETE CASCADE,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        );
        """
    )
    # Safely add new columns to an existing database.
    existing_columns = {
        row["name"]
        for row in db.execute(
            "PRAGMA table_info(social_media_data)"
        ).fetchall()
    }

    collection_run_columns = {
        row["name"]
        for row in db.execute(
            "PRAGMA table_info(collection_runs)"
        ).fetchall()
    }
    if "records_returned" not in collection_run_columns:
        db.execute("ALTER TABLE collection_runs ADD COLUMN records_returned INTEGER")
    if "file_name" not in collection_run_columns:
        db.execute("ALTER TABLE collection_runs ADD COLUMN file_name TEXT")
    if "duplicate_records" not in collection_run_columns:
        db.execute("ALTER TABLE collection_runs ADD COLUMN duplicate_records INTEGER")
    new_columns = {
        "business_name": "TEXT",
        "business_type": "TEXT",
        "account_name": "TEXT",
        "account_url": "TEXT",
        "post_url": "TEXT",
        "source_type": "TEXT NOT NULL DEFAULT 'manual'",
        "record_type": "TEXT NOT NULL DEFAULT 'comment'",
        "external_id": "TEXT",
        "post_id": "TEXT",
        "post_type": "TEXT",
        "post_caption": "TEXT",
        "published_at": "TEXT",
        "post_published_at": "TEXT",
        "created_at": "TEXT",
        "comment_count": "INTEGER",
        "collection_run_id": (
            "INTEGER REFERENCES collection_runs(id) ON DELETE SET NULL"
        ),
    }

    for column_name, column_definition in new_columns.items():
        if column_name not in existing_columns:
            db.execute(
                f"ALTER TABLE social_media_data "
                f"ADD COLUMN {column_name} {column_definition}"
            )

    # Preserve existing records by copying their old competitor names.
    db.execute(
        """
        UPDATE social_media_data
        SET business_name = competitor_name
        WHERE business_name IS NULL
           OR TRIM(business_name) = ''
        """
    )

    # Populate the additive post reference for pre-existing records where the
    # information is already present. This does not change or remove old data.
    db.execute(
        """UPDATE social_media_data
           SET post_id = external_id
           WHERE record_type = 'post' AND post_id IS NULL
             AND external_id IS NOT NULL AND TRIM(external_id) <> ''"""
    )
    db.execute(
        """UPDATE social_media_data AS comment
           SET post_id = (
               SELECT post.external_id
               FROM social_media_data AS post
               WHERE post.user_id = comment.user_id
                 AND post.platform = comment.platform
                 AND post.business_name = comment.business_name
                 AND post.record_type = 'post'
                 AND LOWER(RTRIM(COALESCE(post.post_url, ''), '/'))
                     = LOWER(RTRIM(COALESCE(comment.post_url, ''), '/'))
                 AND post.external_id IS NOT NULL
               ORDER BY post.id DESC LIMIT 1
           )
           WHERE comment.record_type = 'comment' AND comment.post_id IS NULL
             AND comment.post_url IS NOT NULL"""
    )

    # Keep the old field populated for compatibility with existing pages.
    db.execute(
        """
        UPDATE social_media_data
        SET competitor_name = business_name
        WHERE competitor_name IS NULL
           OR TRIM(competitor_name) = ''
        """
    )

    # Add avatar colour to existing users table
    user_columns = {
        row["name"]
        for row in db.execute("PRAGMA table_info(users)").fetchall()
    }

    if "avatar_color" not in user_columns:
        db.execute("""
            ALTER TABLE users
            ADD COLUMN avatar_color TEXT NOT NULL DEFAULT '#7A263A'
        """)

    # Store recent login activity
    db.execute("""
        CREATE TABLE IF NOT EXISTS login_activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            logged_in_at TEXT NOT NULL,
            device TEXT,
            browser TEXT,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)

    # User preferences are separate from account/profile data and are keyed
    # by user_id so each authenticated account has its own settings.
    db.execute("""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            language TEXT NOT NULL DEFAULT 'en',
            date_format TEXT NOT NULL DEFAULT 'DD/MM/YYYY',
            time_format TEXT NOT NULL DEFAULT '24-hour',
            dashboard_date_range TEXT NOT NULL DEFAULT 'all',
            theme_mode TEXT NOT NULL DEFAULT 'light',
            theme_color TEXT NOT NULL DEFAULT 'pastel',
            notify_data_collection INTEGER NOT NULL DEFAULT 1
                CHECK (notify_data_collection IN (0, 1)),
            notify_sentiment INTEGER NOT NULL DEFAULT 1
                CHECK (notify_sentiment IN (0, 1)),
            notify_reports INTEGER NOT NULL DEFAULT 1
                CHECK (notify_reports IN (0, 1)),
            notify_system INTEGER NOT NULL DEFAULT 1
                CHECK (notify_system IN (0, 1)),
            default_platform TEXT NOT NULL DEFAULT '',
            default_business TEXT NOT NULL DEFAULT '',
            report_export_format TEXT NOT NULL DEFAULT 'csv',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)

    # Legacy schemas require engagement or collection dates. Allow NULL for
    # unknown values while preserving record IDs and sentiment relationships.
    metric_columns = {
        row["name"]: row
        for row in db.execute(
            "PRAGMA table_info(social_media_data)"
        ).fetchall()
    }
    rebuild_social_table = any(
        metric_columns[name]["notnull"]
        for name in ("likes", "shares", "views", "collected_at")
    )
    db.commit()
    if rebuild_social_table:
        index_sql = [
            row["sql"]
            for row in db.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = 'social_media_data' "
                "AND sql IS NOT NULL"
            ).fetchall()
        ]
        db.execute("PRAGMA foreign_keys = OFF")
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE social_media_data_rebuild (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    competitor_name TEXT NOT NULL,
                    business_name TEXT,
                    business_type TEXT,
                    account_name TEXT,
                    account_url TEXT,
                    post_url TEXT,
                    source_type TEXT NOT NULL DEFAULT 'manual',
                    record_type TEXT NOT NULL DEFAULT 'comment'
                        CHECK (record_type IN ('post', 'comment')),
                    external_id TEXT,
                    post_id TEXT,
                    post_type TEXT,
                    post_caption TEXT,
                    published_at TEXT,
                    post_published_at TEXT,
                    comment_text TEXT,
                    likes INTEGER CHECK (likes IS NULL OR likes >= 0),
                    shares INTEGER CHECK (shares IS NULL OR shares >= 0),
                    views INTEGER CHECK (views IS NULL OR views >= 0),
                    comment_count INTEGER CHECK (
                        comment_count IS NULL OR comment_count >= 0
                    ),
                    collected_at TEXT,
                    created_at TEXT,
                    collection_run_id INTEGER,
                    FOREIGN KEY (user_id)
                        REFERENCES users(id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (collection_run_id)
                        REFERENCES collection_runs(id)
                        ON DELETE SET NULL
                )
            """)
            copy_columns = (
                "id, user_id, platform, competitor_name, business_name, "
                "business_type, account_name, account_url, post_url, "
                "source_type, record_type, external_id, post_id, post_type, post_caption, "
                "published_at, post_published_at, comment_text, likes, shares, views, "
                "comment_count, collected_at, created_at, collection_run_id"
            )
            available_columns = {
                row["name"]
                for row in db.execute(
                    "PRAGMA table_info(social_media_data)"
                ).fetchall()
            }
            destination_columns = [
                name.strip() for name in copy_columns.split(",")
                if name.strip() in available_columns
            ]
            column_list = ", ".join(destination_columns)
            db.execute(
                f"INSERT INTO social_media_data_rebuild ({column_list}) "
                f"SELECT {column_list} FROM social_media_data"
            )
            db.execute("DROP TABLE social_media_data")
            db.execute(
                "ALTER TABLE social_media_data_rebuild "
                "RENAME TO social_media_data"
            )
            for statement in index_sql:
                db.execute(statement)
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise
        finally:
            db.execute("PRAGMA foreign_keys = ON")

    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_collection_runs_user_date
        ON collection_runs(user_id, started_at DESC)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_social_data_user_post
        ON social_media_data(user_id, platform, post_url)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_social_data_user_collected
        ON social_media_data(user_id, collected_at DESC, id DESC)
    """)
    # Comment IDs can repeat across posts, so include their parent post in the
    # uniqueness scope. The legacy index was stricter and prevented storing
    # such valid comments; replacing the index does not alter any records.
    db.execute("DROP INDEX IF EXISTS idx_social_external_record")
    db.execute("""
        CREATE UNIQUE INDEX idx_social_external_record
        ON social_media_data(user_id, platform, record_type, post_id, external_id)
        WHERE external_id IS NOT NULL AND TRIM(external_id) <> ''
    """)

    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_sentiment_predictions_user_model
        ON sentiment_predictions(user_id, model_name, analyzed_at DESC)
    """)

    # Preserve the legacy baseline results and make them available to the
    # model comparison view. Confidence remains NULL for historical rows.
    db.execute("""
        INSERT OR IGNORE INTO sentiment_predictions (
            social_media_data_id, user_id, model_name, sentiment,
            confidence, explanation, analyzed_at
        )
        SELECT sm.id, sm.user_id, 'existing_ml', LOWER(TRIM(sa.sentiment)),
               NULL, NULL, CURRENT_TIMESTAMP
        FROM sentiment_analysis AS sa
        INNER JOIN social_media_data AS sm
            ON sm.id = sa.social_media_data_id
        WHERE sm.record_type = 'comment'
          AND sm.source_type <> 'csv_import'
          AND LOWER(TRIM(sa.sentiment)) IN ('positive', 'negative', 'neutral')
    """)

    db.commit()


# The database file is local and gitignored. Initialize its schema when the
# application is imported so WSGI servers receive the same setup as `python app.py`.
with app.app_context():
    init_db()


SENTIMENT_LABELS = {"positive", "negative", "neutral"}
SENTIMENT_TEXT_SQL = (
    "CASE WHEN sm.record_type = 'post' "
    "THEN COALESCE(NULLIF(TRIM(sm.post_caption), ''), sm.comment_text) "
    "ELSE sm.comment_text END"
)
SENTIMENT_CONTENT_MATCH_SQL = """
    (
        (sm.record_type = 'comment' AND TRIM(COALESCE(sm.comment_text, '')) <> '')
        OR (sm.record_type = 'post' AND
            TRIM(COALESCE(NULLIF(sm.post_caption, ''), sm.comment_text, '')) <> '')
    )
"""

def _upsert_sentiment_prediction(
    db, *, social_media_data_id, user_id, model_name, sentiment,
    confidence=None, explanation=None, analyzed_at=None,
):
    """Save a prediction only for eligible text belonging to this user."""

    sentiment = str(sentiment or "").strip().lower()
    if model_name != "existing_ml":
        raise ValueError("Unsupported sentiment model.")
    if sentiment not in SENTIMENT_LABELS:
        raise ValueError("Unsupported sentiment label.")
    if confidence is not None:
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("Confidence must be a number between 0 and 1.")
        confidence = float(confidence)
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError("Confidence must be a number between 0 and 1.")

    analyzed_at = analyzed_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    cursor = db.execute(
        f"""
        INSERT INTO sentiment_predictions (
            social_media_data_id, user_id, model_name, sentiment,
            confidence, explanation, analyzed_at
        )
        SELECT sm.id, sm.user_id, ?, ?, ?, ?, ?
        FROM social_media_data AS sm
        WHERE sm.id = ? AND sm.user_id = ? AND {SENTIMENT_CONTENT_MATCH_SQL}
        ON CONFLICT(social_media_data_id, model_name) DO UPDATE SET
            sentiment = excluded.sentiment,
            confidence = excluded.confidence,
            explanation = excluded.explanation,
            analyzed_at = excluded.analyzed_at
        """,
        (
            model_name, sentiment, confidence, explanation, analyzed_at,
            social_media_data_id, user_id,
        ),
    )
    return cursor.rowcount > 0


def get_user_preferences(user_id):
    """Return saved preferences merged with the application defaults."""

    preferences = DEFAULT_USER_PREFERENCES.copy()
    if user_id is None:
        return preferences

    row = get_db().execute(
        "SELECT * FROM user_settings WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if row:
        preferences.update({
            key: row[key]
            for key in DEFAULT_USER_PREFERENCES
        })
    if preferences["theme_color"] in {"maroon", "olive", "cream"}:
        preferences["theme_color"] = "pastel"
    if preferences["theme_mode"] not in {"light", "dark"}:
        preferences["theme_mode"] = "light"
    return preferences


@app.context_processor
def inject_user_preferences():
    """Make the signed-in user's display settings available on app pages."""

    user_id = session.get("user_id")
    latest_records = []
    if user_id is not None:
        latest_records = get_db().execute(
            """SELECT platform, record_type, collected_at FROM social_media_data
               WHERE user_id = ? ORDER BY id DESC LIMIT 3""",
            (user_id,),
        ).fetchall()
    return {
        "user_preferences": get_user_preferences(user_id),
        "workspace_activity": latest_records,
        "workspace_platform_labels": PLATFORM_LABELS,
    }


SOCIAL_PLATFORMS = {"facebook", "instagram", "tiktok"}
DATA_PLATFORMS = SOCIAL_PLATFORMS
SOCIAL_PLATFORM_ORDER = ("facebook", "instagram", "tiktok")
PLATFORM_LABELS = {"facebook": "Facebook", "instagram": "Instagram", "tiktok": "TikTok"}
MAIN_BUSINESS = "Suwarin Jinda Cafe"
BENCHMARK_BUSINESSES = (MAIN_BUSINESS, "SIAM", "Lepark Thai")
LEPARK_DISPLAY_NAME = "Lepark Thai Street Food"
MANUAL_BUSINESSES = {MAIN_BUSINESS: "Main Business", "Lepark Thai": "Competitor"}
BUSINESS_NAME_ALIASES = {
    **{name.casefold(): name for name in BENCHMARK_BUSINESSES},
    LEPARK_DISPLAY_NAME.casefold(): "Lepark Thai",
}
SOCIAL_BUSINESS_SQL = """CASE LOWER(TRIM(COALESCE(NULLIF(TRIM(sm.business_name), ''), sm.competitor_name)))
    WHEN 'suwarin jinda cafe' THEN 'Suwarin Jinda Cafe'
    WHEN 'lepark thai' THEN 'Lepark Thai'
    WHEN 'lepark thai street food' THEN 'Lepark Thai'
    WHEN 'siam' THEN 'SIAM'
    ELSE TRIM(COALESCE(NULLIF(TRIM(sm.business_name), ''), sm.competitor_name))
END"""
SOCIAL_PLATFORM_SQL = "LOWER(TRIM(sm.platform)) IN ('facebook', 'instagram', 'tiktok')"


def _workspace_businesses(db, user_id):
    """Use existing businesses and the user's saved competitor names."""
    names = {name.casefold(): name for name in MANUAL_BUSINESSES}
    for row in db.execute(
        f"""SELECT {SOCIAL_BUSINESS_SQL} FROM social_media_data AS sm
            WHERE sm.user_id = ? AND {SOCIAL_PLATFORM_SQL} ORDER BY sm.id""",
        (user_id,),
    ):
        if row[0]:
            names.setdefault(row[0].casefold(), row[0])
    return list(names.values())


@app.template_filter("business_label")
def business_label(value):
    return LEPARK_DISPLAY_NAME if _canonical_business_name(value) == "Lepark Thai" else value
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MASTER_DATASET_PATH = Path(os.environ.get("SOCIALBENCH_MASTER_CSV") or DATABASE.with_name("socialbench_master.csv"))
LEGACY_MASTER_DATASET_COLUMNS = (
    "record_id", "user_id", "platform", "business_name", "competitor_name",
    "account_name", "post_url", "post_caption", "comment_text",
    "published_at", "likes", "shares", "views", "comment_count",
    "sentiment", "collection_method", "collected_at",
)
MASTER_DATASET_COLUMNS = (
    "record_id", "user_id", "platform", "business_name", "competitor_name",
    "account_name", "account_url", "record_type", "post_id", "comment_id",
    "external_id", "post_type", "post_url", "post_caption", "comment_text",
    "post_date", "comment_date", "published_at", "likes_count", "shares_count",
    "views_count", "comments_count", "comment_likes", "likes", "shares",
    "views", "comment_count", "sentiment", "collection_method", "collected_at",
)
def _master_csv_rows_from_db(db, record_ids=None, user_id=None):
    if record_ids is not None:
        record_ids = list(dict.fromkeys(int(value) for value in record_ids if value))
        if not record_ids:
            return []
        rows = []
        for start in range(0, len(record_ids), 400):
            chunk = record_ids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            user_clause = " AND sm.user_id = ?" if user_id is not None else ""
            params = [*chunk, user_id] if user_id is not None else chunk
            rows.extend(db.execute(
                f"""SELECT sm.id AS record_id, sm.user_id, sm.platform,
                           COALESCE(NULLIF(TRIM(sm.business_name), ''),
                                    sm.competitor_name) AS business_name,
                           COALESCE(NULLIF(TRIM(sm.competitor_name), ''),
                                    sm.business_name) AS competitor_name,
                           sm.account_name, sm.account_url, sm.record_type,
                           COALESCE(sm.post_id, CASE WHEN sm.record_type = 'post' THEN sm.external_id END) AS post_id,
                           CASE WHEN sm.record_type = 'comment' THEN sm.external_id END AS comment_id,
                           sm.external_id, sm.post_type, sm.post_url, sm.post_caption,
                           sm.comment_text,
                           CASE WHEN sm.record_type = 'post' THEN sm.published_at ELSE sm.post_published_at END AS post_date,
                           CASE WHEN sm.record_type = 'comment' THEN sm.published_at END AS comment_date,
                           sm.published_at,
                           CASE WHEN sm.record_type = 'post' THEN sm.likes END AS likes_count,
                           CASE WHEN sm.record_type = 'post' THEN sm.shares END AS shares_count,
                           CASE WHEN sm.record_type = 'post' THEN sm.views END AS views_count,
                           CASE WHEN sm.record_type = 'post' THEN sm.comment_count END AS comments_count,
                           CASE WHEN sm.record_type = 'comment' THEN sm.likes END AS comment_likes,
                           sm.likes, sm.shares, sm.views, sm.comment_count, sa.sentiment,
                           sm.source_type AS collection_method, sm.collected_at
                    FROM social_media_data AS sm
                    LEFT JOIN sentiment_analysis AS sa
                      ON sa.social_media_data_id = sm.id
                    WHERE sm.id IN ({placeholders}){user_clause}
                    ORDER BY sm.id""",
                params,
            ).fetchall())
        return rows

    user_clause = "WHERE sm.user_id = ?" if user_id is not None else ""
    params = (user_id,) if user_id is not None else ()
    return db.execute(
        f"""SELECT sm.id AS record_id, sm.user_id, sm.platform,
                  COALESCE(NULLIF(TRIM(sm.business_name), ''),
                           sm.competitor_name) AS business_name,
                  COALESCE(NULLIF(TRIM(sm.competitor_name), ''),
                           sm.business_name) AS competitor_name,
                  sm.account_name, sm.account_url, sm.record_type,
                  COALESCE(sm.post_id, CASE WHEN sm.record_type = 'post' THEN sm.external_id END) AS post_id,
                  CASE WHEN sm.record_type = 'comment' THEN sm.external_id END AS comment_id,
                  sm.external_id, sm.post_type, sm.post_url, sm.post_caption,
                  sm.comment_text,
                  CASE WHEN sm.record_type = 'post' THEN sm.published_at ELSE sm.post_published_at END AS post_date,
                  CASE WHEN sm.record_type = 'comment' THEN sm.published_at END AS comment_date,
                  sm.published_at,
                  CASE WHEN sm.record_type = 'post' THEN sm.likes END AS likes_count,
                  CASE WHEN sm.record_type = 'post' THEN sm.shares END AS shares_count,
                  CASE WHEN sm.record_type = 'post' THEN sm.views END AS views_count,
                  CASE WHEN sm.record_type = 'post' THEN sm.comment_count END AS comments_count,
                  CASE WHEN sm.record_type = 'comment' THEN sm.likes END AS comment_likes,
                  sm.likes, sm.shares, sm.views, sm.comment_count, sa.sentiment,
                  sm.source_type AS collection_method, sm.collected_at
           FROM social_media_data AS sm
           LEFT JOIN sentiment_analysis AS sa
             ON sa.social_media_data_id = sm.id
           {user_clause}
           ORDER BY sm.id""",
        params,
    ).fetchall()


def _serialize_master_row(row):
    return {
        column: "" if row[column] is None else str(row[column])
        for column in MASTER_DATASET_COLUMNS
    }


def _read_master_csv_rows():
    if not MASTER_DATASET_PATH.exists():
        return []
    with MASTER_DATASET_PATH.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = tuple(reader.fieldnames or ())
        is_legacy_header = header == LEGACY_MASTER_DATASET_COLUMNS
        if header != MASTER_DATASET_COLUMNS and not is_legacy_header:
            raise ValueError("The master CSV header is invalid; refresh it from SQLite.")
        rows = []
        seen_ids = set()
        for row in reader:
            if None in row:
                raise ValueError("The master CSV contains malformed rows; refresh it from SQLite.")
            record_id = str(row.get("record_id") or "").strip()
            if not record_id or record_id in seen_ids:
                raise ValueError("The master CSV contains a missing or duplicate record_id.")
            seen_ids.add(record_id)
            rows.append({
                column: row.get(column) or ""
                for column in MASTER_DATASET_COLUMNS
            })
        return rows


def _write_master_csv_atomically(rows):
    MASTER_DATASET_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="",
            dir=MASTER_DATASET_PATH.parent,
            prefix=".socialbench_master_", suffix=".tmp", delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            writer = csv.DictWriter(
                handle, fieldnames=MASTER_DATASET_COLUMNS, extrasaction="ignore"
            )
            writer.writeheader()
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, MASTER_DATASET_PATH)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


def ensure_master_csv():
    """Create the single master CSV header when no dataset exists yet."""

    if not MASTER_DATASET_PATH.exists():
        try:
            MASTER_DATASET_PATH.parent.mkdir(parents=True, exist_ok=True)
            with MASTER_DATASET_PATH.open(
                "x", encoding="utf-8-sig", newline=""
            ) as handle:
                csv.DictWriter(handle, fieldnames=MASTER_DATASET_COLUMNS).writeheader()
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            pass
        except OSError:
            app.logger.exception("The master CSV could not be initialized")
            raise
    return MASTER_DATASET_PATH


def append_master_records(db, record_ids):
    """Upsert selected SQLite rows into the shared CSV without losing prior rows."""

    record_ids = list(dict.fromkeys(int(value) for value in record_ids if value))
    if not record_ids:
        ensure_master_csv()
        return True, None

    temporary_started = False
    try:
        ensure_master_csv()
        db.execute("BEGIN IMMEDIATE")
        temporary_started = True
        current_rows = _read_master_csv_rows()
        rows_by_id = {row["record_id"]: row for row in current_rows}
        for record in _master_csv_rows_from_db(db, record_ids):
            serialized = _serialize_master_row(record)
            rows_by_id[serialized["record_id"]] = serialized
        _write_master_csv_atomically(list(rows_by_id.values()))
        db.commit()
        return True, None
    except (OSError, sqlite3.Error, ValueError) as error:
        if temporary_started:
            db.rollback()
        app.logger.exception("Master CSV append/upsert failed")
        return False, str(error)


def refresh_master_dataset(db):
    """Atomically rebuild the shared CSV projection from the SQLite source of truth."""

    temporary_started = False
    try:
        ensure_master_csv()
        db.execute("BEGIN IMMEDIATE")
        temporary_started = True
        rows = [
            _serialize_master_row(row)
            for row in _master_csv_rows_from_db(db)
        ]
        _write_master_csv_atomically(rows)
        db.commit()
        return len(rows), None
    except (OSError, sqlite3.Error, ValueError) as error:
        if temporary_started:
            db.rollback()
        app.logger.exception("Master CSV refresh failed")
        return 0, str(error)


def _parse_optional_metric(value, label, row_label="Record"):
    raw = "" if value is None else str(value).strip()
    if raw.lower() in {"", "null", "none", "na", "n/a", "nan"}:
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{row_label}: {label} must be a whole number or blank.") from error
    if number < 0:
        raise ValueError(f"{row_label}: {label} cannot be negative.")
    if number > 9223372036854775807:
        raise ValueError(f"{row_label}: {label} exceeds SQLite's integer limit.")
    return number


def _canonical_business_name(value):
    """Keep historical and current names for the same business together."""

    name = _clean_import_text(value)
    return BUSINESS_NAME_ALIASES.get(name.casefold(), name)


def _parse_optional_datetime(value, label, row_label="Record"):
    raw = _clean_import_text(value)
    if not raw:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            return datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
        if not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw):
            raise ValueError("Unexpected datetime format")
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        return datetime.fromisoformat(normalized).isoformat()
    except ValueError as error:
        raise ValueError(
            f"{row_label}: {label} must be an ISO 8601 date or datetime."
        ) from error


def _validate_import_social_url(platform, value, label, row_label):
    """Validate a public link locally without fetching social media content."""

    hosts = {
        "facebook": {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com", "fb.watch"},
        "instagram": {"instagram.com", "www.instagram.com"},
        "tiktok": {"tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"},
    }
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as error:
        raise ValueError(f"{row_label}: {label} must be a valid HTTPS social-media URL.") from error
    if (
        parsed.scheme.lower() != "https"
        or host not in hosts.get(platform, set())
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        raise ValueError(
            f"{row_label}: {label} must use HTTPS and match the selected social-media platform."
        )


def _clean_import_text(value):
    text = "" if value is None else str(value).strip()
    return "" if text.casefold() in {"", "null", "none", "na", "n/a", "nan"} else text


def _normalise_import_record(raw, row_label, source_type):
    if not isinstance(raw, dict):
        raise ValueError(f"{row_label}: each record must be a CSV row.")

    values = {
        str(key).strip().lower().replace(" ", "_"): value
        for key, value in raw.items()
        if key is not None
    }
    platform = _clean_import_text(values.get("platform")).lower()
    if platform not in DATA_PLATFORMS:
        raise ValueError(f"{row_label}: platform must be Facebook, Instagram, or TikTok.")

    business_name = _canonical_business_name(values.get("business_name"))
    if not business_name or len(business_name) > 150:
        raise ValueError(f"{row_label}: business_name is required and limited to 150 characters.")

    record_type = _clean_import_text(values.get("source_type")).lower()
    if record_type not in {"post", "comment"}:
        raise ValueError(f"{row_label}: source_type must be 'post' or 'comment'.")

    source_text = (values.get("comment_text") or "").strip()
    if len(source_text) > 5000:
        raise ValueError(f"{row_label}: comment_text cannot exceed 5,000 characters.")

    post_url = _clean_import_text(values.get("post_url"))
    url_limit = 1000
    if len(post_url) > url_limit:
        raise ValueError(f"{row_label}: post_url cannot exceed {url_limit:,} characters.")
    if post_url:
        _validate_import_social_url(platform, post_url, "post_url", row_label)
    post_external_id = _clean_import_text(values.get("post_id")) or None
    comment_external_id = _clean_import_text(values.get("comment_id")) or None
    for label, identifier in (("post_id", post_external_id), ("comment_id", comment_external_id)):
        if identifier and len(identifier) > 512:
            raise ValueError(f"{row_label}: {label} cannot exceed 512 characters.")

    if record_type == "comment" and not (source_text or comment_external_id):
        raise ValueError(f"{row_label}: a comment row needs comment_text or comment_id.")

    if record_type == "post" and not any((post_url, post_external_id, source_text)):
        raise ValueError(
            f"{row_label}: a post needs a post_url, post_id, or non-empty caption."
        )

    account_name = _clean_import_text(values.get("account_name"))
    if len(account_name) > 150:
        raise ValueError(f"{row_label}: account_name cannot exceed 150 characters.")

    business_type = _clean_import_text(values.get("business_type"))
    if len(business_type) > 100:
        raise ValueError(f"{row_label}: business_type cannot exceed 100 characters.")

    sentiment = _clean_import_text(values.get("sentiment")).lower()
    if sentiment and sentiment not in SENTIMENT_LABELS:
        raise ValueError(
            f"{row_label}: sentiment must be positive, negative, neutral, or blank."
        )
    if sentiment and not source_text:
        raise ValueError(f"{row_label}: sentiment requires non-empty comment_text.")
    collected_at = _parse_optional_datetime(
        values.get("collected_at"), "collected_at", row_label
    )
    post_date = _parse_optional_datetime(
        values.get("post_published_at"), "post_published_at", row_label
    )
    comment_date = _parse_optional_datetime(
        values.get("comment_published_at"), "comment_published_at", row_label
    )
    legacy_date = _parse_optional_datetime(values.get("published_at"), "published_at", row_label)
    row_published_at = (comment_date if record_type == "comment" else post_date) or legacy_date

    return {
        "platform": platform,
        "business_name": business_name,
        "business_type": business_type or None,
        "account_name": account_name or None,
        "account_url": None,
        "post_url": post_url or None,
        "post_external_id": post_external_id,
        "external_id": comment_external_id if record_type == "comment" else post_external_id,
        "post_type": None,
        "record_type": record_type,
        "post_caption": (source_text or None) if record_type == "post" else None,
        "published_at": row_published_at,
        "post_published_at": post_date,
        "comment_text": (source_text or None) if record_type == "comment" else None,
        "likes": _parse_optional_metric(values.get("likes"), "likes", row_label),
        "shares": _parse_optional_metric(values.get("shares"), "shares", row_label),
        "views": _parse_optional_metric(values.get("views"), "views", row_label),
        "comment_count": None,
        "collected_at": collected_at,
        "sentiment": sentiment or None,
        "source_type": source_type,
        "row_label": row_label,
    }


CSV_DATASET_COLUMNS = (
    "platform", "business_name", "business_type", "account_name", "post_url",
    "comment_text", "likes", "shares", "views", "collected_at",
    "source_type", "sentiment", "comment_id", "post_id",
    "comment_published_at", "post_published_at",
)
IMPORT_SUPPORTED_COLUMNS = set(CSV_DATASET_COLUMNS) | {"published_at"}


def _inspect_import_file(content, extension, dataset_group, expected_business=""):
    """Validate once for both preview and import, with original row numbers."""
    if extension != ".csv":
        raise ValueError("Only CSV files are supported.")
    if len(content) > MAX_IMPORT_BYTES:
        raise ValueError("The import file must be 5 MB or smaller.")
    if dataset_group not in {"main", "competitors"}:
        raise ValueError("Choose either the main business or competitor dataset.")

    try:
        decoded = content.decode("utf-8-sig")
        reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
        header = next(reader, None)
        if not header or not any(value.strip() for value in header):
            raise ValueError("The CSV file is empty or has no header row.")
        columns = [value.strip() for value in header]
        normalized = [value.lower().replace(" ", "_") for value in columns]
        missing = sorted(set(CSV_DATASET_COLUMNS) - set(normalized))
        unsupported = [
            label or f"Column {index}"
            for index, (label, name) in enumerate(zip(columns, normalized), start=1)
            if name not in IMPORT_SUPPORTED_COLUMNS
        ]
        header_error = None
        if len(set(normalized)) != len(normalized):
            header_error = "The CSV header contains duplicate column names."
        elif missing:
            header_error = "Missing required columns: " + ", ".join(missing) + "."
        elif unsupported:
            header_error = "Unsupported columns: " + ", ".join(unsupported) + "."

        total_rows = 0
        records, errors, preview = [], [], []
        has_extra_values = False
        while True:
            line = reader.line_num + 1
            values = next(reader, None)
            if values is None:
                break
            if not any(value.strip() for value in values):
                continue
            total_rows += 1
            row_label = f"Row {line}"
            if len(preview) < 10:
                row = {column: value[:500] for column, value in zip(columns, values)}
                if len(values) > len(columns):
                    row["Extra values"] = ", ".join(values[len(columns):])[:500]
                preview.append(row)
            if len(values) > len(columns):
                has_extra_values = True
                errors.append(f"{row_label}: values extend beyond the header columns.")
                continue
            if header_error:
                continue
            try:
                record = _normalise_import_record(
                    dict(zip(normalized, values)), row_label, "csv_import"
                )
                if dataset_group == "main" and record["business_name"] != MAIN_BUSINESS:
                    raise ValueError(
                        f"{row_label}: business_name in the main business file must be {MAIN_BUSINESS}."
                    )
                if dataset_group == "competitors" and record["business_name"] == MAIN_BUSINESS:
                    raise ValueError(
                        f"{row_label}: use Data Collection to import records for {MAIN_BUSINESS}."
                    )
                if expected_business and record["business_name"].casefold() != expected_business.casefold():
                    raise ValueError(f"{row_label}: business_name must match {business_label(expected_business)}.")
                records.append(record)
            except ValueError as error:
                errors.append(str(error))
    except UnicodeDecodeError as error:
        raise ValueError("Save the CSV as UTF-8 and try again.") from error
    except csv.Error as error:
        raise ValueError(f"CSV format error near line {reader.line_num}. Check quotation marks and field lengths.") from error

    if not total_rows and not header_error:
        header_error = "The file contains no data records."
    if header_error:
        errors = [header_error]
    return records, {
        "format": "CSV",
        "columns": columns + (["Extra values"] if has_extra_values else []),
        "total_rows": total_rows,
        "preview_rows": preview,
        "missing_columns": missing,
        "unsupported_columns": unsupported,
        "error": header_error,
        "valid_count": len(records),
        "invalid_count": total_rows - len(records),
        "error_count": len(errors),
        "errors": errors,
        "can_import": bool(records and not errors),
    }


def _find_post_record(db, user_id, platform, business_name, post_url,
                      external_id, post_caption, exclude_id=0, published_at=None):
    row = db.execute(
        f"""
        SELECT sm.id FROM social_media_data AS sm
        WHERE sm.user_id = ? AND LOWER(TRIM(sm.platform)) = ?
          AND LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)
          AND sm.record_type = 'post' AND sm.id <> ?
          AND (
              (? IS NOT NULL AND (sm.external_id = ? OR sm.post_id = ?))
              OR (? IS NOT NULL AND social_post_key(sm.post_url) = ?)
              OR (? IS NULL AND ? IS NULL AND sm.post_url IS NULL
                  AND sm.external_id IS NULL AND sm.post_id IS NULL
                  AND sm.post_caption = ? AND sm.published_at IS ?)
          )
        ORDER BY COALESCE(sm.external_id = ?, 0) DESC, sm.id LIMIT 1
        """,
        (
            user_id, platform, business_name, exclude_id,
            external_id, external_id, external_id, post_url, _social_post_key(post_url),
            post_url, external_id, post_caption, published_at, external_id,
        ),
    ).fetchone()
    return row["id"] if row else None


def _save_post_record(db, *, user_id, run_id, platform, business_name,
                      post, source_type, business_type=None, account_url=None):
    external_id = str(post.get("external_id") or post.get("post_external_id") or "").strip() or None
    post_id = str(post.get("post_id") or external_id or "").strip() or None
    post_url = str(post.get("post_url") or "").strip() or None
    account_name = str(post.get("account_name") or "").strip() or None
    post_caption = post.get("post_caption") or post.get("caption")
    sentiment = post.get("sentiment")
    existing_id = _find_post_record(
        db, user_id, platform, business_name, post_url, external_id,
        post_caption, published_at=post.get("published_at"),
    )
    if existing_id:
        existing = db.execute(
            "SELECT post_caption FROM social_media_data WHERE id = ? AND user_id = ?",
            (existing_id, user_id),
        ).fetchone()
        text_changed = bool(
            post_caption and existing and existing["post_caption"] != post_caption
        )
        db.execute(
            f"""UPDATE social_media_data SET
                   post_caption = COALESCE(?, post_caption),
                   published_at = COALESCE(?, published_at),
                   post_id = COALESCE(?, post_id),
                   post_type = COALESCE(?, post_type),
                   likes = COALESCE(?, likes),
                   shares = COALESCE(?, shares),
                   views = COALESCE(?, views),
                   comment_count = COALESCE(?, comment_count),
                   collected_at = COALESCE(collected_at, ?)
               WHERE id = ? AND user_id = ?""",
            (
                post_caption, post.get("published_at"), post_id,
                post.get("post_type"), post.get("likes"), post.get("shares"),
                post.get("views"), post.get("comment_count"),
                post.get("collected_at"), existing_id, user_id,
            ),
        )
        if text_changed:
            db.execute(
                "DELETE FROM sentiment_analysis WHERE social_media_data_id = ?",
                (existing_id,),
            )
            db.execute(
                "DELETE FROM sentiment_predictions WHERE social_media_data_id = ?",
                (existing_id,),
            )
        if sentiment in SENTIMENT_LABELS:
            db.execute(
                """INSERT INTO sentiment_analysis (social_media_data_id, sentiment)
                   VALUES (?, ?) ON CONFLICT(social_media_data_id)
                   DO UPDATE SET sentiment = excluded.sentiment""",
                (existing_id, sentiment),
            )
            if source_type != "csv_import":
                _upsert_sentiment_prediction(
                    db, social_media_data_id=existing_id, user_id=user_id,
                    model_name="existing_ml", sentiment=sentiment,
                )
        return existing_id, False

    cursor = db.execute(
        """INSERT INTO social_media_data (
               user_id, platform, competitor_name, business_name, business_type,
               account_name, account_url, post_url, source_type, record_type,
               external_id, post_id, post_type, post_caption, published_at,
               comment_text, likes, shares, views, comment_count, collected_at,
               created_at, collection_run_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'post', ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)""",
        (
            user_id, platform, business_name, business_name, business_type,
            account_name, account_url or post.get("account_url"),
            post_url, source_type, external_id, post_id, post.get("post_type"),
            post_caption,
            post.get("published_at"), post.get("likes"), post.get("shares"),
            post.get("views"), post.get("comment_count"),
            post.get("collected_at"), post.get("created_at"), run_id,
        ),
    )
    if sentiment in SENTIMENT_LABELS:
        db.execute(
            "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
            (cursor.lastrowid, sentiment),
        )
        if source_type != "csv_import":
            _upsert_sentiment_prediction(
                db, social_media_data_id=cursor.lastrowid, user_id=user_id,
                model_name="existing_ml", sentiment=sentiment,
            )
    return cursor.lastrowid, True


def _find_comment_record(db, user_id, platform, post_url, comment_text,
                         external_id, business_name, post_id=None,
                         published_at=None, exclude_id=0, match_calendar_date=False):
    post_link = _social_post_key(post_url)
    row = db.execute(
        f"""
        SELECT sm.id FROM social_media_data AS sm
        WHERE sm.user_id = ? AND LOWER(TRIM(sm.platform)) = ?
          AND LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)
          AND sm.record_type = 'comment' AND sm.id <> ?
          AND (
              (? IS NOT NULL AND sm.post_id = ?)
              OR (? IS NOT NULL AND social_post_key(sm.post_url) = ?)
              OR (? IS NULL AND ? IS NULL AND sm.post_id IS NULL AND sm.post_url IS NULL)
          )
          AND (
              (? IS NOT NULL AND sm.external_id = ?)
              OR (
                  sm.comment_text = ? AND (sm.external_id IS NULL OR ? IS NULL)
                  AND (sm.published_at IS ? OR (
                      ? AND (LENGTH(sm.published_at) = 10 OR LENGTH(?) = 10)
                      AND SUBSTR(sm.published_at, 1, 10) = SUBSTR(?, 1, 10)
                  ))
              )
          )
        ORDER BY COALESCE(sm.external_id = ?, 0) DESC, sm.external_id IS NULL DESC, sm.id LIMIT 1
        """,
        (
            user_id, platform, business_name, exclude_id,
            post_id, post_id, post_link, post_link, post_id, post_link,
            external_id, external_id, comment_text, external_id, published_at,
            int(match_calendar_date), published_at, published_at, external_id,
        ),
    ).fetchone()
    return row["id"] if row else None


def _save_comment_record(db, *, user_id, run_id, platform, business_name,
                         comment, post_url=None, source_type="manual",
                         business_type=None, account_name=None, account_url=None,
                         attach_metrics=False, post_id=None, post_type=None):
    text = str(comment.get("comment_text") or comment.get("text") or "").strip()
    external_id = str(comment.get("external_id") or "").strip() or None
    if not (text or external_id):
        return None, False
    text = text or None
    account_name = account_name or comment.get("account_name")
    existing_id = _find_comment_record(
        db, user_id, platform, post_url, text, external_id, business_name,
        post_id, comment.get("published_at"), match_calendar_date=True,
    )
    if existing_id:
        existing_text = db.execute(
            "SELECT comment_text FROM social_media_data WHERE id = ? AND user_id = ?",
            (existing_id, user_id),
        ).fetchone()
        text_changed = bool(text is not None and existing_text and existing_text["comment_text"] != text)
        metric_updates = (
            "likes = COALESCE(?, likes), shares = COALESCE(?, shares), "
            "views = COALESCE(?, views),"
            if attach_metrics else ""
        )
        metric_values = (
            comment.get("likes"), comment.get("shares"), comment.get("views")
        ) if attach_metrics else ()
        db.execute(
            f"""UPDATE social_media_data
               SET collected_at = COALESCE(collected_at, ?),
                   post_caption = COALESCE(?, post_caption),
                   post_id = COALESCE(?, post_id),
                   post_type = COALESCE(?, post_type),
                   post_url = COALESCE(?, post_url),
                   comment_text = COALESCE(?, comment_text),
                   published_at = COALESCE(?, published_at),
                   post_published_at = COALESCE(?, post_published_at),
                   external_id = COALESCE(external_id, ?),
                   {metric_updates and metric_updates.rstrip(',') or 'likes = likes'}
               WHERE id = ? AND user_id = ?""",
            (
                comment.get("collected_at"),
                comment.get("post_caption"),
                post_id, post_type, post_url, text, comment.get("published_at"),
                comment.get("post_published_at"), external_id, *metric_values, existing_id, user_id,
            ),
        )
        if text_changed:
            db.execute(
                "DELETE FROM sentiment_analysis WHERE social_media_data_id = ?",
                (existing_id,),
            )
            db.execute(
                "DELETE FROM sentiment_predictions WHERE social_media_data_id = ?",
                (existing_id,),
            )
        sentiment = comment.get("sentiment")
        if sentiment in {"positive", "negative", "neutral"}:
            db.execute(
                """INSERT INTO sentiment_analysis (social_media_data_id, sentiment)
                   VALUES (?, ?) ON CONFLICT(social_media_data_id)
                   DO UPDATE SET sentiment = excluded.sentiment""",
                (existing_id, sentiment),
            )
            if source_type != "csv_import":
                _upsert_sentiment_prediction(
                    db,
                    social_media_data_id=existing_id,
                    user_id=user_id,
                    model_name="existing_ml",
                    sentiment=sentiment,
                )
        return existing_id, False

    metrics = (
        comment.get("likes") if attach_metrics else None,
        comment.get("shares") if attach_metrics else None,
        comment.get("views") if attach_metrics else None,
    )
    cursor = db.execute(
        """INSERT INTO social_media_data (
               user_id, platform, competitor_name, business_name, business_type,
               account_name, account_url, post_url, source_type, record_type,
               external_id, post_id, post_type, post_caption, published_at, post_published_at,
               comment_text, likes, shares, views, comment_count, collected_at,
               created_at, collection_run_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'comment', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)""",
        (
            user_id, platform, business_name, business_name, business_type,
            account_name or comment.get("account_name"), account_url,
            post_url, source_type, external_id, post_id, post_type,
            comment.get("post_caption"),
            comment.get("published_at"), comment.get("post_published_at"), text, *metrics,
            comment.get("collected_at"), comment.get("created_at"), run_id,
        ),
    )
    record_id = cursor.lastrowid
    sentiment = comment.get("sentiment")
    if sentiment in {"positive", "negative", "neutral"}:
        db.execute(
            "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
            (record_id, sentiment),
        )
        if source_type != "csv_import":
            _upsert_sentiment_prediction(
                db,
                social_media_data_id=record_id,
                user_id=user_id,
                model_name="existing_ml",
                sentiment=sentiment,
            )
    return record_id, True


def _save_social_record(db, *, user_id, run_id, record, source_type):
    """Save a normalized post or comment using the common data store."""

    posts_added = comments_added = duplicates = 0
    comment_id = None
    record_ids = []
    db.execute("SAVEPOINT import_record")
    try:
        if record["record_type"] == "post":
            post_id, inserted = _save_post_record(
                db,
                user_id=user_id,
                run_id=run_id,
                platform=record["platform"],
                business_name=record["business_name"],
                business_type=record["business_type"],
                account_url=record["account_url"],
                source_type=source_type,
                post={
                    "external_id": record["post_external_id"],
                    "post_id": record["post_external_id"],
                    "post_type": record.get("post_type"),
                    "post_url": record["post_url"],
                    "account_name": record["account_name"],
                    "post_caption": record["post_caption"],
                    "published_at": record["published_at"],
                    "likes": record["likes"],
                    "shares": record["shares"],
                    "views": record["views"],
                    "comment_count": record["comment_count"],
                    "collected_at": record["collected_at"],
                    "created_at": record.get("created_at"),
                    "sentiment": record["sentiment"],
                },
            )
            if post_id:
                record_ids.append(post_id)
            posts_added += int(inserted)
            duplicates += int(not inserted)
        else:
            comment_id, inserted = _save_comment_record(
                db,
                user_id=user_id,
                run_id=run_id,
                platform=record["platform"],
                business_name=record["business_name"],
                business_type=record["business_type"],
                account_name=record["account_name"],
                account_url=record["account_url"],
                post_url=record["post_url"],
                source_type=source_type,
                attach_metrics=True,
                post_id=record["post_external_id"],
                post_type=record.get("post_type"),
                comment={
                    "external_id": record["external_id"],
                    "comment_text": record["comment_text"],
                    "published_at": record["published_at"],
                    "post_published_at": record["post_published_at"],
                    "collected_at": record["collected_at"],
                    "created_at": record.get("created_at"),
                    "likes": record["likes"],
                    "shares": record["shares"],
                    "views": record["views"],
                    "post_caption": record["post_caption"],
                    "sentiment": record["sentiment"],
                },
            )
            if comment_id:
                record_ids.append(comment_id)
            comments_added += int(inserted)
            duplicates += int(not inserted)

        db.execute("RELEASE SAVEPOINT import_record")
    except sqlite3.Error:
        db.execute("ROLLBACK TO SAVEPOINT import_record")
        db.execute("RELEASE SAVEPOINT import_record")
        raise

    return posts_added, comments_added, duplicates, record_ids, comment_id


def _analyse_comment_ids(db, user_id, record_ids=None):
    if not has_prediction_model(BASE_DIR):
        return 0, "The sentiment model file is missing; saved text remains pending analysis."
    parameters = [user_id]
    filter_clause = ""
    if record_ids is not None:
        record_ids = list(dict.fromkeys(int(value) for value in record_ids if value))
        if not record_ids:
            return 0, None
        placeholders = ", ".join("?" for _ in record_ids)
        filter_clause = f" AND sm.id IN ({placeholders})"
        parameters.extend(record_ids)
    try:
        rows = db.execute(
            f"""SELECT sm.id, {SENTIMENT_TEXT_SQL} AS comment_text
               FROM social_media_data AS sm
               LEFT JOIN sentiment_analysis AS sa
                 ON sa.social_media_data_id = sm.id
               WHERE sm.user_id = ?
                 AND (sa.id IS NULL OR LOWER(TRIM(COALESCE(sa.sentiment, '')))
                      NOT IN ('positive', 'negative', 'neutral'))
                 AND {SENTIMENT_CONTENT_MATCH_SQL}""" + filter_clause + " ORDER BY sm.id",
            parameters,
        ).fetchall()
        if not rows:
            return 0, None
        model, _model_name = load_active_model(BASE_DIR, logger=app.logger)
        # Keep the original comment untouched in SQLite. Normalize only the
        # in-memory text passed into the sentiment model.
        comment_texts = normalize_sentiment_batch(
            [row["comment_text"] for row in rows]
        )
        predictions = model.predict(comment_texts)
        probabilities = (
            model.predict_proba(comment_texts)
            if hasattr(model, "predict_proba") else None
        )
        model_classes = (
            [str(label).strip().lower() for label in model.classes_]
            if probabilities is not None and hasattr(model, "classes_") else []
        )
        analyzed = 0
        for index, (row, prediction) in enumerate(zip(rows, predictions)):
            sentiment = str(prediction).strip().lower()
            if sentiment not in {"positive", "negative", "neutral"}:
                continue
            confidence = None
            if probabilities is not None and sentiment in model_classes:
                confidence = float(
                    probabilities[index][model_classes.index(sentiment)]
                )
                if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                    confidence = None
            inserted = db.execute(
                f"""INSERT INTO sentiment_analysis (social_media_data_id, sentiment)
                    SELECT sm.id, ? FROM social_media_data AS sm
                    WHERE sm.id = ? AND sm.user_id = ? AND {SENTIMENT_CONTENT_MATCH_SQL}
                      AND {SENTIMENT_TEXT_SQL} = ?
                    ON CONFLICT(social_media_data_id) DO UPDATE SET sentiment = excluded.sentiment
                    WHERE LOWER(TRIM(COALESCE(sentiment_analysis.sentiment, '')))
                          NOT IN ('positive', 'negative', 'neutral')""",
                (sentiment, row["id"], user_id, row["comment_text"]),
            )
            if not inserted.rowcount:
                continue
            _upsert_sentiment_prediction(
                db,
                social_media_data_id=row["id"],
                user_id=user_id,
                model_name="existing_ml",
                sentiment=sentiment,
                confidence=confidence,
            )
            analyzed += 1
        db.commit()
        return analyzed, None
    except Exception:
        db.rollback()
        app.logger.exception("Automatic sentiment analysis failed")
        return 0, "Text was saved, but sentiment analysis failed."


def _create_collection_run(db, *, user_id, platform, business_name,
                           account_name, account_url, post_url, source_type,
                           collection_limit=None, file_name=None):
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cursor = db.execute(
        """INSERT INTO collection_runs (
               user_id, platform, business_name, account_name, account_url,
               post_url, source_type, collection_limit, started_at, file_name, status
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')""",
        (
            user_id, platform, business_name or "", account_name or None,
            account_url or None, post_url or None, source_type,
            collection_limit, started_at, file_name,
        ),
    )
    db.commit()
    return cursor.lastrowid, started_at


def _finish_collection_run(db, run_id, *, status, posts=0, comments=0,
                           successful=0, failed=0, error_summary=None,
                           platform=None, business_name=None,
                           records_returned=None, duplicates=None):
    db.execute(
        """UPDATE collection_runs
           SET status = ?, posts_collected = ?, comments_collected = ?,
               records_returned = COALESCE(?, records_returned),
               successful_records = ?, failed_records = ?, error_summary = ?,
               completed_at = ?, platform = COALESCE(?, platform),
               business_name = COALESCE(?, business_name), duplicate_records = ?
           WHERE id = ?""",
        (
            status, posts, comments, records_returned, successful, failed,
            (error_summary or "")[:3000] or None,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            platform, business_name, duplicates, run_id,
        ),
    )
    db.commit()


















def _import_collection_file(db, user_id, uploaded_file, dataset_group, expected_business=""):
    source_type = "csv_import"
    extension = ".csv"
    content = uploaded_file.read(MAX_IMPORT_BYTES + 1)
    run_id, started_at = _create_collection_run(
        db, user_id=user_id, platform="multiple", business_name="",
        account_name=None, account_url=None, post_url=None,
        source_type=source_type,
        file_name=uploaded_file.filename.replace("\\", "/").rsplit("/", 1)[-1][:255],
    )

    validation = {}
    try:
        records, validation = _inspect_import_file(content, extension, dataset_group, expected_business)
        errors = validation["errors"]
        if not validation["can_import"]:
            raise ValueError(" ".join(errors[:5]))
    except ValueError as error:
        _finish_collection_run(
            db, run_id, status="failed", failed=validation.get("total_rows", 0),
            error_summary=str(error), records_returned=validation.get("valid_count", 0), duplicates=0,
        )
        flash(str(error), "error")
        return

    platforms = sorted({record["platform"] for record in records})
    businesses = sorted({record["business_name"] for record in records}, key=str.casefold)
    run_platform = platforms[0] if len(platforms) == 1 else "multiple"
    run_business = businesses[0] if len(businesses) == 1 else "Multiple businesses"
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "UPDATE collection_runs SET platform = ?, business_name = ? WHERE id = ?",
        (run_platform, run_business, run_id),
    )

    posts_added = comments_added = duplicates = 0
    skipped = validation["invalid_count"]
    record_ids = []
    known_business_names = {name.casefold(): name for name in _workspace_businesses(db, user_id)}
    for record in records:
        name = record["business_name"]
        record["business_name"] = known_business_names.setdefault(name.casefold(), name)
        record["created_at"] = started_at
        record["collected_at"] = record["collected_at"] or started_at
        try:
            post_count, comment_count, duplicate_count, saved_ids, _comment_id = _save_social_record(
                db,
                user_id=user_id,
                run_id=run_id,
                record=record,
                source_type=source_type,
            )
        except sqlite3.Error:
            skipped += 1
            app.logger.exception("A social data import record could not be saved")
            errors.append(
                f"{record['row_label']}: database insertion failed; this record was skipped."
            )
            continue

        posts_added += post_count
        comments_added += comment_count
        duplicates += duplicate_count
        record_ids.extend(saved_ids)

    db.commit()
    _, analysis_warning = _analyse_comment_ids(db, user_id, record_ids)
    if analysis_warning:
        errors.append(analysis_warning)
    _, sync_error = refresh_master_dataset(db)
    if sync_error:
        app.logger.warning("The master CSV could not be synchronized after import.")
    imported_count = posts_added + comments_added
    if imported_count or duplicates:
        status = "partial" if errors else "completed"
    else:
        status = "failed"
    summary = "; ".join(errors[:8]) or None
    _finish_collection_run(
        db, run_id, status=status, posts=posts_added, comments=comments_added,
        successful=imported_count, failed=skipped, duplicates=duplicates,
        error_summary=summary, platform=run_platform, business_name=run_business,
        records_returned=len(records),
    )
    message = (f"Imported {posts_added} posts and {comments_added} comments"
               if imported_count else "No new records imported")
    message += f". The import skipped {duplicates} duplicate records and {skipped} invalid or unsaved rows."
    if errors:
        message += f" {len(errors)} row or processing issue(s): " + "; ".join(errors[:3])
        flash(message, "error" if not imported_count else "info")
    elif not imported_count:
        flash(message, "info" if duplicates else "error")
    else:
        flash(message, "success")














# ==========================================
# 3. HELPER FUNCTIONS
# ==========================================

def hash_reset_token(token):
    """Hash a password-reset token before storing it."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def send_password_reset_email(recipient, recovery_url):
    """Send a reset link using SMTP settings supplied by the environment."""

    host = os.environ.get("SMTP_HOST")
    sender = os.environ.get("SMTP_FROM")
    if not host or not sender:
        raise RuntimeError("SMTP_HOST and SMTP_FROM must be configured.")

    port = int(os.environ.get("SMTP_PORT", "587"))
    username = os.environ.get("SMTP_USERNAME")
    password = os.environ.get("SMTP_PASSWORD")
    use_ssl = os.environ.get("SMTP_USE_SSL", "false").lower() in {
        "1", "true", "yes", "on"
    }
    use_starttls = os.environ.get("SMTP_STARTTLS", "true").lower() in {
        "1", "true", "yes", "on"
    }

    message = EmailMessage()
    message["Subject"] = "Reset your SocialBench AI password"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        "We received a request to reset your SocialBench AI password.\n\n"
        f"Use this link within 30 minutes:\n{recovery_url}\n\n"
        "If you did not request this, you can ignore this email."
    )

    context = ssl.create_default_context()
    smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    if use_ssl:
        server_connection = smtp_class(
            host, port, timeout=15, context=context
        )
    else:
        server_connection = smtp_class(host, port, timeout=15)

    with server_connection as server:
        if not use_ssl and use_starttls:
            server.starttls(context=context)
        if username:
            server.login(username, password or "")
        server.send_message(message)


def valid_email(email):
    """Perform basic email format validation."""

    return bool(
        re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
    )


def login_required(view):
    """Protect routes that require authentication."""

    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            flash("Please sign in to continue.", "info")
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped_view


def render_login(status=200, mode=None, signin_email=""):
    """Render the login page while preserving the selected form."""

    signup_form = session.pop("_auth_signup_form", {})
    selected_mode = mode if mode in {"signin", "signup"} else request.args.get("mode", "signin")
    if selected_mode not in {"signin", "signup"}:
        selected_mode = "signin"

    return render_template(
        "login.html",
        mode=selected_mode,
        signin_email=signin_email,
        signup_name=signup_form.get("name", ""),
        signup_email=signup_form.get("email", ""),
    ), status


# ==========================================
# 4. HOME PAGE
# ==========================================

@app.route("/")
def home():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))

    return redirect(url_for("login"))


# ==========================================
# 5. SIGN IN
# ==========================================

@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        remember = request.form.get("remember") == "on"

        if not email or not password:
            flash("Please enter your email and password.", "error")
            return render_login(400, mode="signin", signin_email=email)

        if len(email) > 254 or not valid_email(email):
            flash("Please enter a valid email address.", "error")
            return render_login(400, mode="signin", signin_email=email)

        db = get_db()

        user = db.execute(
            """
            SELECT id, name, email, password_hash
            FROM users
            WHERE email = ?
            """,
            (email,),
        ).fetchone()

        if (
            user is None
            or not check_password_hash(
                user["password_hash"], password
            )
        ):
            flash("Incorrect email or password.", "error")
            return render_login(401, mode="signin", signin_email=email)

        # Start a new authenticated session.
        session.clear()
        session["user_id"] = user["id"]
        session["user_name"] = user["name"]
        session["user_email"] = user["email"]
        session.permanent = remember

        # Record successful login activity
        user_agent = request.user_agent

        device = user_agent.platform or "Unknown device"
        browser = user_agent.browser or "Unknown browser"

        db.execute(
            """
            INSERT INTO login_activity
                (user_id, logged_in_at, device, browser)
            VALUES (?, ?, ?, ?)
            """,
            (
                user["id"],
                datetime.now().astimezone().isoformat(timespec="seconds"),
                device,
                browser,
            ),
        )

        db.commit()

        flash("Welcome back!", "success")

        return redirect(url_for("dashboard"))

    return render_login()


# ==========================================
# 6. SIGN UP / REGISTRATION
# ==========================================

@app.route("/register", methods=["POST"])
def register():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))

    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if len(name) < 2 or len(name) > 100:
        session["_auth_signup_form"] = {"name": name, "email": email}
        flash(
            "Enter a name between 2 and 100 characters.",
            "error",
        )
        return redirect(url_for("login", mode="signup"))

    if len(email) > 254 or not valid_email(email):
        session["_auth_signup_form"] = {"name": name, "email": email}
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("login", mode="signup"))

    if len(password) < 8 or not password.strip():
        session["_auth_signup_form"] = {"name": name, "email": email}
        flash(
            "Your password must contain at least 8 characters.",
            "error",
        )
        return redirect(url_for("login", mode="signup"))

    db = get_db()

    try:
        cursor = db.execute(
            """
            INSERT INTO users (
                name,
                email,
                password_hash,
                created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                name,
                email,
                generate_password_hash(password),
                datetime.now(timezone.utc).isoformat(),
            ),
        )

        db.commit()

    except sqlite3.IntegrityError:
        session["_auth_signup_form"] = {"name": name, "email": email}
        flash(
            "An account with this email already exists.",
            "error",
        )
        return redirect(url_for("login", mode="signup"))

    # Sign in the user after successful registration.
    session.clear()
    session["user_id"] = cursor.lastrowid
    session["user_name"] = name
    session["user_email"] = email
    session.permanent = False

    flash("Your account has been created successfully.", "success")

    return redirect(url_for("dashboard"))



# ==========================================
# 7. DASHBOARD PAGES
# ==========================================

def _publication_scope(user_id, filters, *, include_website=False):
    """Build the shared scope for saved records and publication dates."""
    platform = filters["platform"]
    conditions = ["sm.user_id = ?", SOCIAL_PLATFORM_SQL]
    params = [user_id]
    if include_website and platform == "website":
        conditions[1] = "LOWER(TRIM(sm.platform)) = 'website'"
    for value, condition in (
        (platform, "LOWER(TRIM(sm.platform)) = ?"),
        (filters.get("start"), "SUBSTR(sm.published_at, 1, 10) >= ?"),
        (filters.get("end"), "SUBSTR(sm.published_at, 1, 10) <= ?"),
        (filters.get("business"), f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)"),
    ):
        if value:
            conditions.append(condition)
            params.append(value)
    return conditions, params


def _view_publication_filters():
    filters = {name: request.args.get(name, "").strip()
               for name in ("start", "end", "platform")}
    filters["platform"] = filters["platform"].lower()
    if filters["platform"] not in SOCIAL_PLATFORMS:
        filters["platform"] = ""
    error = None
    try:
        for name in ("start", "end"):
            if filters[name]:
                filters[name] = datetime.strptime(filters[name], "%Y-%m-%d").date().isoformat()
        if filters["start"] and filters["end"] and filters["start"] > filters["end"]:
            raise ValueError("Reversed date range")
    except ValueError:
        filters["start"] = filters["end"] = ""
        error = "Choose valid publication dates with the start on or before the end."
    return filters, error


def _performance_rows(db, conditions, params):
    """Aggregate the same activity and sentiment measures for reports and benchmarks."""
    summaries = db.execute(
        f"""
        SELECT {SOCIAL_BUSINESS_SQL} AS business_name,
               GROUP_CONCAT(DISTINCT NULLIF(TRIM(sm.business_type), '')) AS business_type,
               LOWER(TRIM(sm.platform)) AS platform,
               COUNT(*) AS total_records,
               COUNT(CASE WHEN sm.record_type = 'post' THEN 1 END) AS total_posts,
               COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS total_comments,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL} THEN 1 END) AS total_text_items,
               CAST(TOTAL(sm.likes) AS INTEGER) AS total_likes,
               COUNT(sm.likes) AS likes_metric_count,
               CAST(TOTAL(sm.shares) AS INTEGER) AS total_shares,
               COUNT(sm.shares) AS shares_metric_count,
               CAST(TOTAL(sm.views) AS INTEGER) AS total_views,
               COUNT(sm.views) AS views_metric_count,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                          AND LOWER(TRIM(sa.sentiment)) = 'positive' THEN 1 END) AS positive,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                          AND LOWER(TRIM(sa.sentiment)) = 'negative' THEN 1 END) AS negative,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                          AND LOWER(TRIM(sa.sentiment)) = 'neutral' THEN 1 END) AS neutral
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
        WHERE {' AND '.join(conditions)}
        GROUP BY LOWER({SOCIAL_BUSINESS_SQL}), LOWER(TRIM(sm.platform))
        ORDER BY MIN(sm.id)
        """,
        params,
    )
    return [dict(row) for row in summaries]


def _dashboard_day(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Expected YYYY-MM-DD")
    return date.fromisoformat(value)


def _dashboard_scope(user_id, filters):
    conditions, params = _publication_scope(user_id, filters)
    _add_sentiment_filter(conditions, params, filters.get("sentiment"))
    return conditions, params


def _add_sentiment_filter(conditions, params, sentiment):
    if sentiment == "unanalysed":
        conditions.append(SENTIMENT_CONTENT_MATCH_SQL)
        conditions.append("LOWER(TRIM(COALESCE(sa.sentiment, ''))) NOT IN ('positive', 'negative', 'neutral')")
    elif sentiment in SENTIMENT_LABELS:
        conditions.extend((SENTIMENT_CONTENT_MATCH_SQL, "LOWER(TRIM(sa.sentiment)) = ?"))
        params.append(sentiment)


def _dashboard_period_changes(db, user_id, filters, current, sentiments, start, end):
    if not (start and end):
        return {}, ""
    duration = (end - start).days + 1
    try:
        prior_start = start - timedelta(days=duration)
        prior_end = start - timedelta(days=1)
    except OverflowError:
        return {}, ""
    conditions, params = _dashboard_scope(user_id, {
        **filters, "start": prior_start.isoformat(), "end": prior_end.isoformat(),
    })
    rows = _performance_rows(db, conditions, params)
    if not rows:
        return {}, ""

    previous = {
        "posts": sum(row["total_posts"] for row in rows),
        "comments": sum(row["total_comments"] for row in rows),
        "competitors": len({row["business_name"].casefold() for row in rows
                            if row["business_name"] and row["business_name"] != MAIN_BUSINESS}),
    }
    changes = {}
    for key, value in previous.items():
        if not (value or current[key]):
            continue
        change = ((current[key] - value) / value * 100) if value else current[key]
        changes[key] = {
            "value": change,
            "label": f"{change:+.1f}%" if value else f"{change:+,} records" if key != "competitors" else f"{change:+,} businesses",
        }
    previous_sentiments = {key: sum(row[key] for row in rows) for key in SENTIMENT_LABELS}
    previous_total = sum(previous_sentiments.values())
    current_total = sum(sentiments.values())
    if current_total and previous_total and not filters["sentiment"]:
        for key, count in sentiments.items():
            change = (count / current_total - previous_sentiments[key] / previous_total) * 100
            changes[key] = {"value": change, "label": f"{change:+.1f} pp", "unit": "percentage points"}
    return changes, f"{prior_start.isoformat()} to {prior_end.isoformat()}"


FEEDBACK_THEMES = {
    "Service": re.compile(r"\b(service|staff|wait(?:ing|ed)?|slow|friendly|pelayan|layanan|lambat|mesra|cepat)\b", re.I),
    "Food and drinks": re.compile(r"\b(food|drink[s]?|taste|tasty|delicious|makanan|minuman|sedap|rasa|kopi)\b", re.I),
    "Pricing": re.compile(r"\b(price[s]?|cost|expensive|cheap|value|harga|mahal|murah|berbaloi)\b", re.I),
    "Dining experience": re.compile(r"\b(atmosphere|ambien[ct]e|clean|crowded|parking|comfortable|suasana|bersih|selesa|sesak)\b", re.I),
}


def _dashboard_comment_themes(records):
    themes = {name: {"label": name, "count": 0, "main_negative": 0,
                     "positive": 0, "neutral": 0, "negative": 0} for name in FEEDBACK_THEMES}
    for row in records:
        if row["record_type"] != "comment" or not row["comment_text"]:
            continue
        for name, pattern in FEEDBACK_THEMES.items():
            if pattern.search(row["comment_text"]):
                theme = themes[name]
                theme["count"] += 1
                if row["sentiment"] in SENTIMENT_LABELS:
                    theme[row["sentiment"]] += 1
                if row["business_name"] == MAIN_BUSINESS and row["sentiment"] == "negative":
                    theme["main_negative"] += 1
    return sorted((theme for theme in themes.values() if theme["count"] >= 2),
                  key=lambda item: (-item["count"], item["label"]))


class _InsightsRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _dashboard_insights_provider(endpoint, api_key, evidence):
    """Optional provider contract. Requests include aggregate statistics only."""
    req = Request(endpoint, data=json.dumps({"evidence": evidence}).encode("utf-8"),
                  headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
    if api_key:
        req.add_header("Authorization", "Bearer " + api_key)
    with build_opener(_InsightsRedirectHandler()).open(req, timeout=8) as response:
        result = json.loads(response.read(16385))
    insight = result.get("insight") if isinstance(result, dict) else None
    if not isinstance(insight, str) or not insight.strip() or len(insight) > 2000:
        raise ValueError("Unexpected insights response")
    return insight.strip()


@app.route("/dashboard", methods=["GET", "POST"])
@login_required
def dashboard():
    db = get_db()
    user_id = session["user_id"]
    preferences = get_user_preferences(user_id)

    valid_ranges = {"today", "7", "30", "month", "all", "custom"}
    default_range = preferences["dashboard_date_range"]
    if default_range not in valid_ranges:
        default_range = "all"
    selected_range = request.args.get("range")
    if selected_range is None:
        selected_range = (
            "custom" if request.args.get("start") or request.args.get("end")
            else default_range
        )
    if selected_range not in valid_ranges:
        selected_range = default_range

    period = request.args.get("period", "day").strip().lower()
    if period not in {"day", "week", "month"}:
        period = "day"

    zone_name = request.args.get("tz", "").strip()[:80]
    try:
        today = datetime.now(ZoneInfo(zone_name)).date() if zone_name else datetime.now().date()
    except (ValueError, ZoneInfoNotFoundError):
        zone_name = ""
        today = datetime.now().date()
    filter_start = filter_end = None
    date_error = ""
    if selected_range in {"today", "7", "30", "month"}:
        filter_end = today
        if selected_range == "month":
            filter_start = today.replace(day=1)
        else:
            days = 1 if selected_range == "today" else int(selected_range)
            filter_start = today - timedelta(days=days - 1)
    elif selected_range == "custom":
        try:
            filter_start = _dashboard_day(request.args.get("start", "").strip())
            filter_end = _dashboard_day(request.args.get("end", "").strip())
            if filter_start > filter_end:
                raise ValueError("Reversed range")
        except ValueError:
            date_error = "Choose valid custom dates with the start on or before the end."
            selected_range = "all"
            filter_start = filter_end = None

    selected_start = filter_start.isoformat() if filter_start else ""
    selected_end = filter_end.isoformat() if filter_end else ""

    selected_platform = request.args.get("platform", "").strip().lower()
    if selected_platform not in {"", *SOCIAL_PLATFORM_ORDER}:
        selected_platform = ""

    business_options = _workspace_businesses(db, user_id)
    selected_business = _canonical_business_name(request.args.get("business", ""))
    selected_business = next((name for name in business_options
                              if name.casefold() == selected_business.casefold()), "")

    selected_sentiment = request.args.get("sentiment", "").strip().lower()
    if selected_sentiment not in {
        "", "positive", "negative", "neutral", "unanalysed"
    }:
        selected_sentiment = ""

    dashboard_filters = {
        "range": selected_range, "start": selected_start, "end": selected_end,
        "platform": selected_platform, "business": selected_business,
        "sentiment": selected_sentiment, "period": period, "tz": zone_name,
    }
    conditions, params = _dashboard_scope(user_id, dashboard_filters)

    # sentiment_analysis has a UNIQUE social_media_data_id, so this left join
    # returns at most one row per social_media_data record.
    records = db.execute(
        f"""
        SELECT
            sm.id,
            LOWER(TRIM(sm.platform)) AS platform,
            {SOCIAL_BUSINESS_SQL} AS business_name,
            sm.account_name,
            sm.post_caption,
            sm.record_type,
            sm.source_type,
            {SENTIMENT_TEXT_SQL} AS comment_text,
            sm.external_id,
            sm.post_url,
            sm.post_id,
            sm.likes,
            sm.shares,
            sm.views,
            SUBSTR(sm.published_at, 1, 10) AS publication_date,
            CASE WHEN COALESCE(JULIANDAY(sm.created_at), 0) > COALESCE(JULIANDAY(sm.collected_at), 0)
                 THEN sm.created_at WHEN JULIANDAY(sm.collected_at) IS NOT NULL THEN sm.collected_at END AS recorded_at,
            MAX(COALESCE(JULIANDAY(sm.collected_at), 0), COALESCE(JULIANDAY(sm.created_at), 0)) AS recorded_order,
            CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL} THEN LOWER(TRIM(sa.sentiment)) END AS sentiment
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE {' AND '.join(conditions)}
        ORDER BY SUBSTR(sm.published_at, 1, 10), sm.id
        """,
        params,
    ).fetchall()

    sentiment_names = ("positive", "neutral", "negative")
    business_lookup = {name.casefold(): name for name in business_options}
    comparison_by_business = {}
    engagement_by_business = {}
    analyzed_comments = 0
    source_counts = {}
    source_labels = {
        "manual": "Manual entry",
        "csv_import": "CSV import",
        "apify": "Automatic collection",
        "official_api": "Automatic collection",
    }

    def metric_int(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    sentiment_counts = {name: 0 for name in sentiment_names}
    platform_labels = PLATFORM_LABELS
    newest_record = max((row for row in records if row["recorded_at"]),
                        key=lambda row: (row["recorded_order"], row["id"]), default=None)
    platform_groups = {}
    sentiment_platform = {
        name: {sentiment: 0 for sentiment in sentiment_names}
        for name in SOCIAL_PLATFORM_ORDER if any(row["platform"] == name for row in records)
    }
    total_posts = total_comments = 0
    timeline = {}
    content_groups = []

    def group_metrics(group):
        return group.setdefault("metrics", {
            "comments": 0, "likes": 0, "shares": 0, "views": 0,
        })

    def group_metric_counts(group):
        return group.setdefault("metric_counts", {
            "likes": 0, "shares": 0, "views": 0,
        })

    for row in records:
        platform = row["platform"] or ""
        name = row["business_name"] or ""
        business = business_lookup.get(name.casefold(), name)
        business_sentiment = comparison_by_business.setdefault(business, dict.fromkeys(sentiment_names, 0))
        source = source_labels.get((row["source_type"] or "").strip().lower(), "Other saved records")
        source_counts[source] = source_counts.get(source, 0) + 1
        is_post_record = row["record_type"] == "post"
        likes_value = row["likes"]
        shares_value = row["shares"]
        views_value = row["views"]
        likes = metric_int(likes_value)
        shares = metric_int(shares_value)
        views = metric_int(views_value)
        metric_values = {
            "likes": likes_value,
            "shares": shares_value,
            "views": views_value,
        }
        business_metrics = engagement_by_business.setdefault(business, {"likes": None, "shares": None})
        for metric, value in (("likes", likes_value), ("shares", shares_value)):
            if value is not None:
                business_metrics[metric] = (business_metrics[metric] or 0) + metric_int(value)
        sentiment = row["sentiment"]
        comment_count = int(not is_post_record)

        total_comments += comment_count
        total_posts += int(is_post_record)
        if sentiment in sentiment_counts:
            analyzed_comments += comment_count
            sentiment_counts[sentiment] += 1
            business_sentiment[sentiment] += 1
            sentiment_platform[platform][sentiment] += 1

        platform_group = platform_groups.setdefault(platform, {
            "business_name": platform_labels.get(platform, platform.title()),
            "metrics": {"comments": 0, "likes": 0, "shares": 0, "views": 0},
            "metric_counts": {"likes": 0, "shares": 0, "views": 0},
            "post_count": 0,
        })
        platform_group["post_count"] += int(is_post_record)
        metrics = group_metrics(platform_group)
        metrics["comments"] += comment_count
        metrics["likes"] += likes
        metrics["shares"] += shares
        metrics["views"] += views
        counts = group_metric_counts(platform_group)
        for metric, value in metric_values.items():
            counts[metric] += int(value is not None)

        publication_date = row["publication_date"]
        try:
            date_value = datetime.strptime(publication_date, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            date_value = None
        if date_value:
            if period == "week":
                bucket_date = date_value - timedelta(days=date_value.weekday())
                bucket = bucket_date.isoformat()
            elif period == "month":
                bucket = date_value.replace(day=1).isoformat()
            else:
                bucket = date_value.isoformat()
            date_group = timeline.setdefault(bucket, {
                "positive": 0,
                "negative": 0,
                "neutral": 0,
            })
            if sentiment in sentiment_names:
                date_group[sentiment] += 1


        if is_post_record and (likes_value is not None or shares_value is not None):
            content_groups.append({
                "platform": platform_labels[platform],
                "business_name": business,
                "post_info": (row["post_caption"] or row["account_name"] or row["post_url"]
                              or f"Post {row['id']}").strip(),
                "engagement": likes + shares,
                "likes": likes,
                "likes_available": likes_value is not None,
                "shares": shares,
                "shares_available": shares_value is not None,
            })

    total_sentiment = sum(sentiment_counts.values())
    sentiment_percentages = {
        name: round(count / total_sentiment * 100, 1) if total_sentiment else 0
        for name, count in sentiment_counts.items()
    }

    platform_order = [selected_platform] if selected_platform else SOCIAL_PLATFORM_ORDER
    platform_performance = []
    for platform in platform_order:
        group = platform_groups.get(platform, {})
        platform_performance.append({
            "platform": platform_labels[platform],
            "posts": group.get("post_count", 0),
            **group_metrics(group),
            **{
                f"{metric}_available": group_metric_counts(group)[metric] > 0
                for metric in ("likes", "shares", "views")
            },
        })
    trend_labels = sorted(timeline)
    sentiment_trend = {
        sentiment: [
            timeline[label][sentiment]
            if sum(timeline[label][name] for name in sentiment_names) > 0
            else None
            for label in trend_labels
        ]
        for sentiment in sentiment_names
    }
    sentiment_trend_points = sum(
        1 for label in trend_labels
        if sum(timeline[label][sentiment] for sentiment in sentiment_names) > 0
    )

    top_content = sorted(content_groups, key=lambda item: item["engagement"], reverse=True)

    competitor_count = sum(bool(business) and business != MAIN_BUSINESS for business in comparison_by_business)
    competitor_comparison = []
    for business in business_options:
        counts = comparison_by_business.get(business, {})
        analysed = sum(counts.values())
        if analysed:
            competitor_comparison.append({
                "business": business,
                "label": business_label(business),
                "counts": counts,
                "total": analysed,
                "percentages": {key: count / analysed * 100 for key, count in counts.items()},
            })

    dashboard_insights = []
    platform_engagement = {
        item["platform"]: item["likes"] + item["shares"]
        for item in platform_performance if item["likes_available"] or item["shares_available"]
    }
    best_engagement = max(platform_engagement.values(), default=0)
    if platform_engagement:
        leaders = [name for name, count in platform_engagement.items() if count == best_engagement]
        dashboard_insights.append({
            "title": "Leading platform" if len(leaders) == 1 else "Platforms tied for lead",
            "value": ", ".join(leaders),
            "detail": f"{best_engagement:,} recorded interactions per platform" if len(leaders) > 1
                      else f"{best_engagement:,} recorded interactions",
            "icon": "fa-arrow-trend-up",
        })
    dashboard_insights.append({
        "title": "Analysed comments", "value": f"{analyzed_comments:,}",
        "detail": "Customer comments with sentiment labels", "icon": "fa-comments",
    })
    if top_content:
        dashboard_insights.append({
            "title": "Highest recorded post engagement",
            "value": f"{top_content[0]['engagement']:,}",
            "detail": "Recorded likes and shares on one post", "icon": "fa-thumbs-up",
        })
    if not selected_sentiment and competitor_comparison:
        high_share = max(item["percentages"]["positive"] for item in competitor_comparison)
        if high_share:
            leaders = [item for item in competitor_comparison if item["percentages"]["positive"] == high_share]
            dashboard_insights.append({
                "title": "Highest positive share",
                "value": ", ".join(item["label"] for item in leaders),
                "detail": f"{high_share:.1f}% of analysed items",
                "icon": "fa-face-smile",
            })

    coverage = [
        {"label": platform_labels[name], "key": name, "posts": platform_groups[name]["post_count"],
         "comments": platform_groups[name]["metrics"]["comments"]}
        if name in platform_groups else
        {"label": platform_labels[name], "key": name, "posts": 0, "comments": 0}
        for name in SOCIAL_PLATFORM_ORDER if not selected_platform or name == selected_platform
    ]
    platform_sentiment = []
    for entry in coverage:
        counts = sentiment_platform.get(entry["key"], dict.fromkeys(sentiment_names, 0))
        total = sum(counts.values())
        platform_sentiment.append({
            "label": entry["label"], "counts": counts, "total": total,
            "percentages": {key: count / total * 100 if total else None for key, count in counts.items()},
        })
    if not selected_sentiment:
        for key, title, icon in (("positive", "Most positive platform", "fa-face-smile"),
                                ("negative", "Highest negative platform share", "fa-face-frown")):
            ranked = [item for item in platform_sentiment if item["total"] and item["counts"][key]]
            if ranked:
                best = max(item["percentages"][key] for item in ranked)
                leaders = [item for item in ranked if item["percentages"][key] == best]
                dashboard_insights.append({
                    "title": title, "icon": icon,
                    "value": ", ".join(item["label"] for item in leaders),
                    "detail": " · ".join(f"{item['counts'][key]}/{item['total']} analysed ({best:.1f}%)"
                                         for item in leaders),
                })

    main_metrics = engagement_by_business.get(MAIN_BUSINESS, {})
    if all(main_metrics.get(metric) is not None for metric in ("likes", "shares")):
        main_total = main_metrics["likes"] + main_metrics["shares"]
        peers = [(name, metrics["likes"] + metrics["shares"]) for name, metrics in engagement_by_business.items()
                 if name and name != MAIN_BUSINESS and metrics["likes"] is not None and metrics["shares"] is not None]
        if peers:
            peer, interactions = max(peers, key=lambda item: item[1])
            dashboard_insights.append({
                "title": "Recorded engagement difference", "icon": "fa-chart-simple",
                "value": f"{interactions - main_total:+,}",
                "detail": f"{business_label(peer)} ({interactions:,}) vs {MAIN_BUSINESS} ({main_total:,})",
            })

    changes, prior_period = _dashboard_period_changes(
        db, user_id, dashboard_filters,
        {"posts": total_posts, "comments": total_comments, "competitors": competitor_count},
        sentiment_counts, filter_start, filter_end,
    )
    themes = _dashboard_comment_themes(records)
    provider_url = os.environ.get("SOCIALBENCH_INSIGHTS_URL", "").strip()
    provider_ready = provider_url.startswith("https://")
    insights_token = session.get("dashboard_insights_token")
    generated_insight = provider_error = None
    if provider_ready and records:
        if not insights_token:
            insights_token = session["dashboard_insights_token"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            submitted = request.form.get("insights_token", "")
            if not secrets.compare_digest(submitted.encode(), insights_token.encode()):
                abort(400)
            evidence = {
                "filters": dashboard_filters, "posts": total_posts, "comments": total_comments,
                "sentiment": sentiment_counts, "platforms": platform_performance,
                "businesses": competitor_comparison, "feedback_themes": themes,
            }
            # Cache one response per browser session using a digest of the current evidence.
            digest = hashlib.sha256(json.dumps([provider_url, evidence], sort_keys=True).encode()).hexdigest()
            cached = session.get("dashboard_insights_cache", {})
            if cached.get("digest") == digest and datetime.now(timezone.utc).timestamp() - cached["at"] < 900:
                generated_insight = cached["text"]
            else:
                try:
                    generated_insight = _dashboard_insights_provider(
                        provider_url, os.environ.get("SOCIALBENCH_INSIGHTS_KEY", ""), evidence)
                    session["dashboard_insights_cache"] = {
                        "digest": digest, "at": datetime.now(timezone.utc).timestamp(), "text": generated_insight,
                    }
                except (OSError, ValueError):
                    app.logger.warning("Dashboard insights provider request failed")
                    provider_error = "The configured insights service could not respond. Local findings are available below."

    return render_template(
        "dashboard.html",
        active_page="dashboard",
        page_title="Dashboard",
        total_posts_collected=total_posts,
        total_comments=total_comments,
        total_records=len(records),
        total_competitors=competitor_count,
        dashboard_sources=sorted(source_counts.items(), key=lambda entry: (-entry[1], entry[0])),
        sentiment_counts=sentiment_counts,
        sentiment_percentages=sentiment_percentages,
        sentiment_total=total_sentiment,
        sentiment_by_platform=sentiment_platform,
        sentiment_trend=sentiment_trend,
        sentiment_trend_points=sentiment_trend_points,
        trend_labels=trend_labels,
        business_engagement=[
            {"label": business_label(name) if name else "Unknown business", **metrics}
            for name, metrics in engagement_by_business.items()
            if any(value is not None for value in metrics.values())
        ],
        trend_period=period,
        platform_performance=platform_performance,
        top_content=top_content[:5],
        competitor_comparison=competitor_comparison,
        has_competitor_sentiment=any(item["business"] != MAIN_BUSINESS for item in competitor_comparison),
        latest_update=newest_record["recorded_at"] if newest_record else None,
        dashboard_date_error=date_error,
        coverage=coverage,
        platform_sentiment=platform_sentiment,
        kpi_changes=changes,
        prior_period=prior_period,
        feedback_themes=themes,
        provider_ready=provider_ready,
        provider_error=provider_error,
        generated_insight=generated_insight,
        insights_token=insights_token,
        dashboard_insights=dashboard_insights,
        dashboard_filters=dashboard_filters,
        main_business=MAIN_BUSINESS,
        sentiment_model_metrics=load_evaluation_metrics(BASE_DIR),
        business_options=business_options,
        dashboard_platforms=SOCIAL_PLATFORM_ORDER,
        platform_labels=PLATFORM_LABELS,
        has_saved_data=bool(records) or db.execute(
            f"SELECT 1 FROM social_media_data AS sm WHERE sm.user_id = ? AND {SOCIAL_PLATFORM_SQL} LIMIT 1",
            (user_id,),
        ).fetchone() is not None,
        has_dashboard_data=bool(records),
    )


def _collection_scope(user_id, *, default_business="", competitors=False, fixed_business=None):
    """Scope record browsing independently of the benchmarking analytics filters."""
    prefix = "record_" if competitors else ""
    def argument(name, default=""):
        return request.args.get(prefix + name, default)

    filters = {
        "q": argument("q", "").strip()[:200],
        "platform": argument("platform", "").lower().strip(),
        "business": _canonical_business_name(argument("business", default_business))[:150],
        "kind": argument("kind", "").lower().strip(),
        "from_date": argument("from_date", "").strip(),
        "to_date": argument("to_date", "").strip(),
        "published_from": argument("published_from", "").strip(),
        "published_to": argument("published_to", "").strip(),
        "sentiment": argument("sentiment", "").strip().lower(),
    }
    if filters["platform"] not in SOCIAL_PLATFORMS:
        filters["platform"] = ""
    if filters["kind"] not in {"post", "comment"}:
        filters["kind"] = ""
    if filters["sentiment"] not in SENTIMENT_LABELS | {"unanalysed"}:
        filters["sentiment"] = ""

    error = None
    try:
        for key in ("from_date", "to_date", "published_from", "published_to"):
            if filters[key]:
                filters[key] = _dashboard_day(filters[key]).isoformat()
        if filters["from_date"] and filters["to_date"] and filters["from_date"] > filters["to_date"]:
            raise ValueError("Reversed date range")
        if filters["published_from"] and filters["published_to"] and filters["published_from"] > filters["published_to"]:
            raise ValueError("Reversed publication date range")
    except ValueError:
        filters["from_date"] = filters["to_date"] = ""
        filters["published_from"] = filters["published_to"] = ""
        error = "Enter valid collection or publication dates, with the start on or before the end."

    if fixed_business is not None:
        filters["business"] = fixed_business

    conditions = ["sm.user_id = ?", SOCIAL_PLATFORM_SQL]
    params = [user_id]
    if competitors:
        conditions.append(f"NULLIF(LOWER({SOCIAL_BUSINESS_SQL}), '') <> LOWER(?)")
        params.append(MAIN_BUSINESS)
    columns = {
        "platform": "LOWER(TRIM(sm.platform)) = ?",
        "business": f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)",
        "kind": "sm.record_type = ?",
        "from_date": "sm.collected_at >= ?",
        "to_date": "SUBSTR(sm.collected_at, 1, 10) <= ?",
        "published_from": "SUBSTR(sm.published_at, 1, 10) >= ?",
        "published_to": "SUBSTR(sm.published_at, 1, 10) <= ?",
    }
    for field, condition in columns.items():
        if filters[field]:
            conditions.append(condition)
            params.append(filters[field])
    if filters["q"]:
        conditions.append("""(
            INSTR(LOWER(COALESCE(sm.post_caption, '')), LOWER(?)) > 0 OR
            INSTR(LOWER(COALESCE(sm.comment_text, '')), LOWER(?)) > 0 OR
            INSTR(LOWER(COALESCE(sm.account_name, '')), LOWER(?)) > 0
        )""")
        params.extend([filters["q"]] * 3)

    _add_sentiment_filter(conditions, params, filters["sentiment"])
    return filters, " AND ".join(conditions), params, error


def _owned_social_record(db, user_id, record_id, *, competitors=False):
    row = db.execute(
        f"""SELECT sm.*, {SOCIAL_BUSINESS_SQL} AS normalized_business_name
            FROM social_media_data AS sm
            WHERE sm.user_id = ? AND sm.id = ? AND {SOCIAL_PLATFORM_SQL}""",
        (user_id, record_id),
    ).fetchone()
    if row is None or not row["normalized_business_name"]:
        return None
    if (row["normalized_business_name"] != MAIN_BUSINESS) != competitors:
        return None
    return dict(row) | {"business_name": row["normalized_business_name"]}


def _manual_form_values(record):
    if record is None:
        return {"kind": "post"}
    is_post = record["record_type"] == "post"
    post_date = record["published_at"] if is_post else record["post_published_at"]
    return {
        "business_name": _canonical_business_name(record["business_name"]),
        "platform": record["platform"].strip().lower(),
        "kind": record["record_type"],
        "post_url": record["post_url"],
        "account_name": record["account_name"],
        "text": (record["post_caption"] or record["comment_text"]) if is_post else record["comment_text"],
        "post_id": record["post_id"] or (record["external_id"] if is_post else None),
        "comment_id": None if is_post else record["external_id"],
        "likes": record["likes"],
        "shares": record["shares"],
        "views": record["views"],
        "post_published_at": (post_date or "")[:10],
        "comment_published_at": (record["published_at"] or "")[:10] if not is_post else "",
    }


def _save_manual_record(db, user_id, form, previous=None, *, competitors=False):
    requested_business = _canonical_business_name(form.get("business_name"))
    business = MAIN_BUSINESS
    if competitors:
        business = next((name for name in _workspace_businesses(db, user_id)
                         if name != MAIN_BUSINESS and name.casefold() == requested_business.casefold()), None)
        if not business:
            raise ValueError("Choose a registered competitor.")
    elif requested_business and requested_business != MAIN_BUSINESS:
        raise ValueError(f"Data Collection only accepts records for {MAIN_BUSINESS}.")
    previous_business = previous["business_name"] if previous else None
    if previous and business.casefold() != previous_business.casefold():
        raise ValueError("The business on an existing record cannot be changed.")

    record_type = form.get("kind", "")
    if record_type not in {"post", "comment"}:
        raise ValueError("Choose Post or Comment.")
    text = form.get("text", "").strip()
    if record_type == "comment" and not (text or _clean_import_text(form.get("comment_id"))):
        raise ValueError("Enter the customer comment or its comment ID.")
    post_url = _clean_import_text(form.get("post_url"))
    account_name = _clean_import_text(form.get("account_name"))
    prior_form = _manual_form_values(previous)
    raw = {
        **form,
        "source_type": record_type,
        "business_name": business,
        "business_type": (
            previous["business_type"] if previous
            else MANUAL_BUSINESSES.get(business)
        ),
        "comment_text": text,
        "collected_at": "",
        "sentiment": "",
    }
    if record_type == "post":
        raw.update(comment_id="", comment_published_at="")
    record = _normalise_import_record(raw, "Record", "manual")
    if post_url:
        parsed_url = urlsplit(post_url)
        if not parsed_url.path.rstrip("/") and not parsed_url.query:
            raise ValueError("Enter a link to the post or video.")

    # The date controls edit calendar dates. Retain any original time and
    # offset when the user leaves an imported publication date unchanged.
    if previous and record_type == previous["record_type"]:
        original_post_date = previous["published_at"] if record_type == "post" else previous["post_published_at"]
        if form.get("post_published_at", "") == prior_form["post_published_at"]:
            record["post_published_at"] = original_post_date
            if record_type == "post":
                record["published_at"] = original_post_date
        if record_type == "comment" and form.get("comment_published_at", "") == prior_form["comment_published_at"]:
            record["published_at"] = previous["published_at"]

    record_id = previous["id"] if previous else 0
    platform = record["platform"]
    if record_type == "post":
        duplicate = _find_post_record(
            db, user_id, platform, business, record["post_url"], record["external_id"],
            record["post_caption"], exclude_id=record_id, published_at=record["published_at"],
        )
    else:
        duplicate = _find_comment_record(
            db, user_id, platform, record["post_url"], record["comment_text"],
            record["external_id"], business, record["post_external_id"], record["published_at"],
            exclude_id=record_id, match_calendar_date=True,
        )
    if duplicate:
        raise ValueError("A matching record already exists. Open it from Saved records to make changes.")

    if previous is None:
        now = datetime.now(timezone.utc)
        record["created_at"] = now.isoformat(timespec="seconds")
        record["collected_at"] = now.astimezone().isoformat(timespec="seconds")
        _, _, _, saved_ids, _ = _save_social_record(
            db, user_id=user_id, run_id=None, record=record, source_type="manual",
        )
        return saved_ids[0], record_type

    # Preserve the original source and collection timestamps on edits.
    updated = db.execute(
        """UPDATE social_media_data
           SET platform = ?, business_name = ?, competitor_name = ?, business_type = ?,
               account_name = ?, post_url = ?, record_type = ?, post_id = ?, external_id = ?,
               post_caption = ?, comment_text = ?, published_at = ?, post_published_at = ?,
               likes = ?, shares = ?, views = ?
           WHERE id = ? AND user_id = ?""",
        (
            platform, business, business, record["business_type"], record["account_name"],
            record["post_url"], record_type, record["post_external_id"], record["external_id"],
            record["post_caption"], record["comment_text"], record["published_at"],
            record["post_published_at"] if record_type == "comment" else None,
            record["likes"], record["shares"], record["views"], record_id, user_id,
        ),
    )
    if not updated.rowcount:
        raise ValueError("This record could not be found.")
    if record_type != previous["record_type"] or text != (prior_form.get("text") or ""):
        db.execute("DELETE FROM sentiment_analysis WHERE social_media_data_id = ?", (record_id,))
        db.execute("DELETE FROM sentiment_predictions WHERE social_media_data_id = ?", (record_id,))
    return record_id, record_type


def _benchmark_args():
    return {key: request.args[key] for key in ("platform", "business", "start", "end") if request.args.get(key)}


def _collection_context(db, user_id, *, competitors=False, record_id=None):
    endpoint = "competitor_benchmarking" if competitors else "data_collection"
    benchmark_args = _benchmark_args() if competitors else {}
    prefix = "record_" if competitors else ""
    size = request.args.get(prefix + "page_size", 10, type=int)
    if size not in {10, 25, 50}:
        size = 10

    businesses = [name for name in _workspace_businesses(db, user_id) if name != MAIN_BUSINESS] if competitors else []
    editable = _owned_social_record(db, user_id, record_id, competitors=competitors) if record_id is not None else None
    if record_id is not None and editable is None:
        flash("This record could not be found.", "error")
        return redirect(url_for(endpoint, **benchmark_args, _anchor="collection-feedback"))

    selected = MAIN_BUSINESS
    if competitors:
        requested = _canonical_business_name(request.args.get("record_business", ""))
        selected = next((name for name in businesses if name.casefold() == requested.casefold()), "")
    filters, conditions, params, filter_error = _collection_scope(
        user_id, competitors=competitors, fixed_business=selected,
    )
    filter_args = {**benchmark_args, **{
        prefix + key: value for key, value in filters.items() if value and (competitors or key != "business")
    }}
    mutation_args = {**filter_args, **({prefix + "page_size": size} if size != 10 else {})}
    csrf_token = session.get("collection_history_csrf_token")
    if not csrf_token:
        csrf_token = session["collection_history_csrf_token"] = secrets.token_urlsafe(32)

    form_values = _manual_form_values(editable)
    if competitors and not editable:
        form_values["business_name"] = selected

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "save_manual":
            submitted = request.form.get("csrf_token", "")
            if not secrets.compare_digest(submitted.encode(), csrf_token.encode()):
                flash("Your collection form expired. Reload the page and try again.", "error")
                return redirect(url_for(endpoint, **mutation_args, _anchor="collection-feedback"))

            form_values = request.form.to_dict()
            try:
                db.execute("BEGIN IMMEDIATE")
                current = _owned_social_record(db, user_id, record_id, competitors=competitors) if editable else None
                if editable and current is None:
                    raise ValueError("This record was deleted. Reload Saved records.")
                saved_id, kind = _save_manual_record(db, user_id, form_values, current, competitors=competitors)
                db.commit()
            except ValueError as error:
                db.rollback()
                flash(str(error), "error")
            except sqlite3.IntegrityError:
                db.rollback()
                flash("A matching record already exists or the record changed. Check Saved records and try again.", "error")
            except sqlite3.Error:
                db.rollback()
                app.logger.exception("Could not save a social media record")
                flash("The record could not be saved. Please try again.", "error")
            else:
                flash(f"{kind.title()} {'updated' if editable else 'saved'}.", "success")
                _, warning = _analyse_comment_ids(db, user_id, [saved_id])
                if warning:
                    flash(warning, "info")
                _, error = refresh_master_dataset(db)
                if error:
                    app.logger.warning("The master CSV could not be synchronized after saving a record.")
                destination = mutation_args if editable else benchmark_args.copy()
                if competitors and not editable:
                    destination["record_business"] = _canonical_business_name(form_values.get("business_name"))
                return redirect(url_for(endpoint, **destination, _anchor="collection-feedback"))
        elif record_id is None and action in {"import_file", "import_csv"}:
            group = "competitors" if competitors else "main"
            expected = _canonical_business_name(request.form.get("upload_business")) if competitors else MAIN_BUSINESS
            uploaded_file = request.files.get("data_file") or request.files.get("csv_file")
            if request.form.get("dataset_group", group) != group:
                flash("Use the upload form for this business scope.", "error")
            elif not uploaded_file or not uploaded_file.filename:
                flash("Choose a CSV file to import.", "error")
            elif Path(uploaded_file.filename).suffix.lower() != ".csv":
                flash("Only CSV files are supported.", "error")
            else:
                _import_collection_file(db, user_id, uploaded_file, group, expected)
            return redirect(url_for(endpoint, **mutation_args, _anchor="collection-feedback"))
        else:
            flash("Choose a collection action.", "error")
            return redirect(url_for(endpoint, **mutation_args, _anchor="collection-feedback"))

    if filter_error:
        flash(filter_error, "error")

    tally = db.execute(
        f"""SELECT COUNT(*) FROM social_media_data AS sm
            LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
            WHERE {conditions}""", params,
    ).fetchone()[0]
    total_pages = max(1, (tally + size - 1) // size)
    page = min(max(1, request.args.get(prefix + "page", 1, type=int)), total_pages)
    records = []
    for row in db.execute(
        f"""SELECT sm.*, {SOCIAL_BUSINESS_SQL} AS normalized_business_name,
                   CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL} THEN LOWER(TRIM(sa.sentiment)) END AS sentiment
            FROM social_media_data AS sm
            LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
            WHERE {conditions}
            ORDER BY JULIANDAY(sm.collected_at) DESC, sm.id DESC LIMIT ? OFFSET ?""",
        (*params, size, (page - 1) * size),
    ):
        record = dict(row)
        record["business_name"] = row["normalized_business_name"]
        record["platform"] = row["platform"].strip().lower()
        record["sentiment"] = row["sentiment"] if row["sentiment"] in SENTIMENT_LABELS else None
        record["post_link"] = None
        if row["post_url"]:
            try:
                _validate_import_social_url(record["platform"], row["post_url"], "post_url", "Record")
            except ValueError:
                pass
            else:
                record["post_link"] = row["post_url"]
        records.append(record)

    coverage_where = ["sm.user_id = ?", SOCIAL_PLATFORM_SQL]
    coverage_params = [user_id]
    if selected:
        coverage_where.append(f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)")
        coverage_params.append(selected)
    else:
        coverage_where.append(f"NULLIF(LOWER({SOCIAL_BUSINESS_SQL}), '') <> LOWER(?)")
        coverage_params.append(MAIN_BUSINESS)
    overview = db.execute(
        f"""SELECT COUNT(*) AS records,
                   COUNT(CASE WHEN sm.record_type = 'post' THEN 1 END) AS posts,
                   COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS comments,
                   COUNT(CASE WHEN LOWER(TRIM(sm.platform)) = 'facebook' THEN 1 END) AS facebook,
                   COUNT(CASE WHEN LOWER(TRIM(sm.platform)) = 'instagram' THEN 1 END) AS instagram,
                   COUNT(CASE WHEN LOWER(TRIM(sm.platform)) = 'tiktok' THEN 1 END) AS tiktok,
                   COUNT(CASE WHEN JULIANDAY(sm.published_at) IS NULL THEN 1 END) AS missing_dates,
                   CASE WHEN COUNT(sm.likes) THEN CAST(TOTAL(sm.likes) AS INTEGER) END AS likes,
                   CASE WHEN COUNT(sm.shares) THEN CAST(TOTAL(sm.shares) AS INTEGER) END AS shares,
                   CASE WHEN COUNT(sm.views) THEN CAST(TOTAL(sm.views) AS INTEGER) END AS views
            FROM social_media_data AS sm WHERE {" AND ".join(coverage_where)}""",
        coverage_params,
    ).fetchone()
    last_saved = db.execute(
        f"""SELECT CASE WHEN COALESCE(JULIANDAY(sm.created_at), 0) > COALESCE(JULIANDAY(sm.collected_at), 0)
                        THEN sm.created_at WHEN JULIANDAY(sm.collected_at) IS NOT NULL THEN sm.collected_at END
            FROM social_media_data AS sm WHERE {" AND ".join(coverage_where)}
            ORDER BY MAX(COALESCE(JULIANDAY(sm.created_at), 0), COALESCE(JULIANDAY(sm.collected_at), 0)) DESC
            LIMIT 1""", coverage_params,
    ).fetchone()

    return {
        "manage_competitors": competitors, "collection_endpoint": endpoint, "record_prefix": prefix,
        "collection_analytics_args": benchmark_args, "collection_businesses": businesses,
        "collection_record_args": {key: value for key, value in mutation_args.items() if key.startswith("record_")},
        "collection_business": selected, "main_business": MAIN_BUSINESS, "platform_labels": PLATFORM_LABELS,
        "collection_filters": filters, "collection_filter_args": filter_args, "collection_mutation_args": mutation_args,
        "collection_form_action": url_for(
            ("edit_competitor_record" if competitors else "edit_collected_comment")
            if editable else endpoint,
            **({"record_id": editable["id"]} if editable else {}),
            **mutation_args, _anchor="collection-feedback",
        ),
        "collection_records": records, "collection_record_total": tally, "collection_page": page,
        "collection_page_size": size, "collection_total_pages": total_pages,
        "collection_csrf_token": csrf_token, "form_values": form_values, "editable": editable,
        "collection_overview": dict(overview) | {"last_saved": last_saved[0] if last_saved else None},
    }


@app.route("/data-collection", methods=["GET", "POST"])
@app.route("/data-collection/<int:record_id>/edit", methods=["GET", "POST"], endpoint="edit_collected_comment")
@login_required
def data_collection(record_id=None):
    context = _collection_context(get_db(), session["user_id"], record_id=record_id)
    if isinstance(context, Response):
        return context
    return render_template("dashboard.html", active_page="collection", page_title="Data Collection", **context)


@app.route("/data-collection/<int:comment_id>/delete", methods=["POST"])
@app.route("/competitor-benchmarking/<int:comment_id>/delete", methods=["POST"],
           defaults={"competitors": True}, endpoint="delete_competitor_record")
@login_required
def delete_collected_comment(comment_id, competitors=False):
    user_id = session["user_id"]
    prefix = "record_" if competitors else ""
    filters, _, _, _ = _collection_scope(user_id, competitors=competitors)
    endpoint = "competitor_benchmarking" if competitors else "data_collection"
    args = _benchmark_args() if competitors else {}
    args.update({prefix + key: value for key, value in filters.items()
                 if value and (competitors or key != "business")})
    destination = url_for(endpoint, **args, _anchor="collection-feedback")
    token = session.get("collection_history_csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(submitted.encode(), token.encode()):
        flash("Your collection form expired. Reload the page and try again.", "error")
        return redirect(destination)

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        if _owned_social_record(db, user_id, comment_id, competitors=competitors) is None:
            db.rollback()
            flash("This record could not be found.", "error")
            return redirect(destination)
        db.execute("DELETE FROM social_media_data WHERE id = ? AND user_id = ?", (comment_id, user_id))
        db.commit()
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Could not delete a social media record")
        flash("The record could not be deleted. Please try again.", "error")
    else:
        flash("Record deleted.", "success")
        _, error = refresh_master_dataset(db)
        if error:
            app.logger.warning("The master CSV could not be synchronized after deleting a record.")
    return redirect(destination)


@app.route("/data-collection/export")
@login_required
def export_collected_comments():
    db = get_db()
    default_business = "" if request.args.get("scope") == "all" else MAIN_BUSINESS
    _, conditions, params, error = _collection_scope(session["user_id"], default_business=default_business)
    if error:
        flash(error, "error")
        return redirect(url_for("data_collection", _anchor="saved-records"))

    rows = db.execute(
        f"""
        SELECT LOWER(TRIM(sm.platform)) AS platform,
               {SOCIAL_BUSINESS_SQL} AS business_name,
               sm.business_type, sm.account_name, sm.account_url, sm.post_url,
               sm.record_type, sm.external_id, sm.post_caption, sm.comment_text,
               sm.published_at, sm.likes, sm.shares, sm.views, sm.comment_count,
               sm.collected_at, sm.source_type, sa.sentiment, sm.created_at,
               COALESCE(sm.post_id, CASE WHEN sm.record_type = 'post' THEN sm.external_id END) AS post_id,
               CASE WHEN sm.record_type = 'comment' THEN sm.external_id END AS comment_id,
               CASE WHEN sm.record_type = 'post' THEN sm.published_at ELSE sm.post_published_at END AS post_published_at,
               CASE WHEN sm.record_type = 'comment' THEN sm.published_at END AS comment_published_at
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
        WHERE {conditions}
        ORDER BY sm.collected_at DESC, sm.id DESC
        """,
        params,
    )
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(column[0] for column in rows.description)
    writer.writerows(rows)
    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = 'attachment; filename="socialbench_collection_export.csv"'
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/data-collection/master.csv")
@login_required
def download_master_dataset():
    """Download the signed-in user's view of the shared master dataset."""

    db = get_db()
    rows = [
        row for row in _master_csv_rows_from_db(db, user_id=session["user_id"])
        if (row["business_name"] or "").strip().casefold() == MAIN_BUSINESS.casefold()
        and (row["platform"] or "").strip().lower() in SOCIAL_PLATFORMS
    ]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=MASTER_DATASET_COLUMNS)
    writer.writeheader()
    writer.writerows(_serialize_master_row(row) for row in rows)
    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{MASTER_DATASET_PATH.name}"'
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/data-collection/import-preview", methods=["POST"])
@app.route("/competitor-benchmarking/import-preview", methods=["POST"],
           defaults={"competitors": True}, endpoint="preview_competitor_import")
@login_required
def preview_collection_import(competitors=False):
    uploaded_file = request.files.get("data_file")
    filename = (uploaded_file.filename or "").strip() if uploaded_file else ""
    dataset_group = "competitors" if competitors else "main"
    if not filename:
        return jsonify({"error": "Choose a CSV file first."}), 400
    if request.form.get("dataset_group", dataset_group) != dataset_group:
        return jsonify({"error": "Use the upload form for this business scope."}), 400

    expected = _canonical_business_name(request.form.get("upload_business")) if competitors else MAIN_BUSINESS
    try:
        _, metadata = _inspect_import_file(
            uploaded_file.read(MAX_IMPORT_BYTES + 1), Path(filename).suffix.lower(), dataset_group, expected,
        )
    except ValueError as error:
        message = str(error)
        return jsonify({
            "error": message, "valid_count": 0, "invalid_count": 0,
            "error_count": 1, "errors": [message], "can_import": False,
        }), 400
    metadata["errors"] = metadata["errors"][:20]
    duplicate_header = metadata["error"] == "The CSV header contains duplicate column names."
    return jsonify(metadata), 400 if duplicate_header else 200


@app.route("/data-collection/template")
@login_required
def download_csv_template():
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    writer.writerow(CSV_DATASET_COLUMNS)

    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = (
        'attachment; filename="socialbench_collection_template.csv"'
    )

    return response

def _sentiment_timeline(rows):
    daily_counts = {}
    for row in rows:
        sentiment = row["sentiment"]
        publication_date = (row["published_at"] or "")[:10]
        if sentiment in SENTIMENT_LABELS and publication_date:
            try:
                day = datetime.strptime(publication_date, "%Y-%m-%d").date().isoformat()
            except ValueError:
                continue
            counts = daily_counts.setdefault(day, dict.fromkeys(SENTIMENT_LABELS, 0))
            counts[sentiment] += 1
    return [{"date": day, **daily_counts[day]} for day in sorted(daily_counts)]


@app.route("/sentiment-analysis")
@login_required
def sentiment_analysis():
    db = get_db()
    user_id = session["user_id"]

    businesses = _workspace_businesses(db, user_id)
    filters, filter_error = _view_publication_filters()
    requested = _canonical_business_name(request.args.get("business", MAIN_BUSINESS))
    filters["business"] = (next((name for name in businesses if name.casefold() == requested.casefold()),
                                MAIN_BUSINESS) if requested else "")
    initial_sentiment = request.args.get("sentiment", "").strip().lower()
    filters["kind"] = request.args.get("kind", "comment")
    if filters["kind"] not in {"comment", "post"}:
        filters["kind"] = "comment"
    conditions, params = _publication_scope(user_id, {**filters, "business": ""})
    conditions.extend((SENTIMENT_CONTENT_MATCH_SQL, "sm.record_type = ?"))
    params.append(filters["kind"])
    if filters["kind"] == "post" and not filters["platform"]:
        conditions[1] = f"({SOCIAL_PLATFORM_SQL} OR LOWER(TRIM(sm.platform)) = 'website')"

    rows = db.execute(
        f"""
        SELECT
            sm.id,
            LOWER(TRIM(sm.platform)) AS platform,
            {SOCIAL_BUSINESS_SQL} AS competitor_name,
            {SENTIMENT_TEXT_SQL} AS comment_text,
            sm.likes,
            sm.shares,
            sm.views,
            sm.published_at,
            sm.record_type,
            CASE WHEN LOWER(TRIM(sa.sentiment)) IN ('positive', 'negative', 'neutral')
                 THEN LOWER(TRIM(sa.sentiment)) END AS sentiment,
            ml.confidence AS ml_confidence
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        LEFT JOIN sentiment_predictions AS ml
            ON ml.social_media_data_id = sm.id
           AND ml.user_id = sm.user_id
           AND ml.model_name = 'existing_ml'
        WHERE {' AND '.join(conditions)}
        ORDER BY sm.id DESC
        """,
        params,
    ).fetchall()

    comparison = []
    for name in businesses:
        counts = dict.fromkeys(("positive", "negative", "neutral"), 0)
        for row in rows:
            if (row["competitor_name"] or "").casefold() == name.casefold() and row["sentiment"] in counts:
                counts[row["sentiment"]] += 1
        total_analyzed = sum(counts.values())
        comparison.append({
            "label": business_label(name), "total": total_analyzed, "counts": counts,
            "percentages": {label: count / total_analyzed * 100 if total_analyzed else None
                            for label, count in counts.items()},
        })
    if filters["business"]:
        rows = [row for row in rows if (row["competitor_name"] or "").casefold() == filters["business"].casefold()]

    # Calculate confidence scores when the model supports probabilities.
    confidence_by_id = {}
    for row in rows:
        if row["ml_confidence"] is not None:
            confidence_by_id[row["id"]] = round(
                float(row["ml_confidence"]) * 100, 1
            )

    sentiment_counts = {
        "positive": 0,
        "negative": 0,
        "neutral": 0,
    }

    for row in rows:
        sentiment = row["sentiment"]
        if sentiment in sentiment_counts:
            sentiment_counts[sentiment] += 1

    total = len(rows)
    analyzed = sum(sentiment_counts.values())
    unanalyzed = total - analyzed

    sentiment_percentages = {
        label: round(count / analyzed * 100, 1)
        if analyzed else 0
        for label, count in sentiment_counts.items()
    }

    return render_template(
        "dashboard.html",
        active_page="sentiment",
        page_title="Sentiment Analysis",
        sentiment_filters=filters,
        initial_sentiment=initial_sentiment,
        sentiment_filter_error=filter_error,
        sentiment_businesses=businesses,
        sentiment_timeline=_sentiment_timeline(rows),
        sentiment_comparison=comparison,
        rows=rows,
        total=total,
        analyzed=analyzed,
        unanalyzed=unanalyzed,
        positive=sentiment_counts["positive"],
        negative=sentiment_counts["negative"],
        neutral=sentiment_counts["neutral"],
        sentiment_counts=sentiment_counts,
        sentiment_percentages=sentiment_percentages,
        confidence_by_id=confidence_by_id,
        sentiment_platforms=sorted({row["platform"] for row in rows}),
        platform_labels=PLATFORM_LABELS,
    )


@app.route("/sentiment-analysis/analyze", methods=["POST"])
@login_required
def analyze_sentiment():
    db = get_db()
    user_id = session["user_id"]
    analyzed, error = _analyse_comment_ids(db, user_id)
    comment_ids = [
        row["id"] for row in db.execute(
            f"""SELECT sm.id FROM social_media_data AS sm
               INNER JOIN sentiment_analysis AS sa
                 ON sa.social_media_data_id = sm.id
               WHERE sm.user_id = ? AND {SENTIMENT_CONTENT_MATCH_SQL}""",
            (user_id,),
        ).fetchall()
    ]
    synced, sync_error = append_master_records(db, comment_ids)
    if error:
        flash(
            error + (" The master CSV also needs a refresh." if not synced else ""),
            "error",
        )
    elif analyzed:
        flash(
            f"Sentiment analysis completed for {analyzed} text item(s)."
            + (" The master CSV needs a refresh." if not synced else ""),
            "info" if not synced else "success",
        )
    else:
        flash(
            "No unanalyzed text found. Collect or save new text first."
            + (" The master CSV needs a refresh." if not synced else ""),
            "info",
        )

    filters = {name: request.form.get(name, "")
               for name in ("business", "platform", "start", "end", "kind")}
    return redirect(url_for("sentiment_analysis", **filters))


@app.route("/competitor-benchmarking", methods=["GET", "POST"])
@app.route("/competitor-benchmarking/<int:record_id>/edit", methods=["GET", "POST"], endpoint="edit_competitor_record")
@login_required
def competitor_benchmarking(record_id=None):
    db = get_db()
    user_id = session["user_id"]
    management = _collection_context(db, user_id, competitors=True, record_id=record_id)
    if isinstance(management, Response):
        return management

    business_options = _workspace_businesses(db, user_id)
    filters, filter_error = _view_publication_filters()
    requested = _canonical_business_name(request.args.get("business", ""))
    filters["business"] = next((name for name in business_options
                                if name.casefold() == requested.casefold()), "")
    conditions, params = _publication_scope(user_id, {**filters, "business": ""})
    business_names = list(dict.fromkeys((MAIN_BUSINESS, filters["business"]))) if filters["business"] else business_options
    if filters["business"]:
        conditions.append(f"LOWER({SOCIAL_BUSINESS_SQL}) IN ({', '.join('LOWER(?)' for _ in business_names)})")
        params.extend(business_names)
    rows = _performance_rows(db, conditions, params)
    platforms = [filters["platform"]] if filters["platform"] else SOCIAL_PLATFORM_ORDER
    platform_labels = PLATFORM_LABELS
    names = {name.casefold(): name for name in business_options}
    for row in rows:
        key = (row["business_name"] or "").casefold()
        row["business_name"] = names.get(key, row["business_name"])
    positions = {name: index for index, name in enumerate(business_options)}
    competitor_rows = sorted(
        (row for row in rows if row["business_name"] in positions),
        key=lambda row: (positions[row["business_name"]], platforms.index(row["platform"])),
    )

    business_summaries = []
    for business in business_names:
        business_rows = [row for row in competitor_rows if row["business_name"] == business]
        sentiment_counts = {
            label: sum(row[label] for row in business_rows)
            for label in ("positive", "negative", "neutral")
        }
        analyzed_count = sum(sentiment_counts.values())
        business_summaries.append({
            "business_name": business,
            "role": "Main Business" if business == MAIN_BUSINESS else "Competitor",
            "business_type": next((row["business_type"] for row in business_rows if row["business_type"]), "—"),
            "total_posts": sum(row["total_posts"] for row in business_rows),
            "total_comments": sum(row["total_comments"] for row in business_rows),
            "total_likes": sum(row["total_likes"] for row in business_rows),
            "likes_available": any(row["likes_metric_count"] for row in business_rows),
            "total_shares": sum(row["total_shares"] for row in business_rows),
            "shares_available": any(row["shares_metric_count"] for row in business_rows),
            "total_views": sum(row["total_views"] for row in business_rows),
            "views_available": any(row["views_metric_count"] for row in business_rows),
            **sentiment_counts,
            "positive_percentage": round(sentiment_counts["positive"] / analyzed_count * 100, 1) if analyzed_count else 0.0,
            "negative_percentage": round(sentiment_counts["negative"] / analyzed_count * 100, 1) if analyzed_count else 0.0,
            "neutral_percentage": round(sentiment_counts["neutral"] / analyzed_count * 100, 1) if analyzed_count else 0.0,
            "analyzed_count": analyzed_count,
        })

    total_posts = sum(row["total_posts"] for row in competitor_rows)
    total_comments = sum(row["total_comments"] for row in competitor_rows)
    total_likes = sum(row["total_likes"] for row in competitor_rows)
    total_shares = sum(row["total_shares"] for row in competitor_rows)
    total_views = sum(row["total_views"] for row in competitor_rows)
    has_likes = any(row["likes_metric_count"] for row in competitor_rows)
    has_shares = any(row["shares_metric_count"] for row in competitor_rows)
    has_views = any(row["views_metric_count"] for row in competitor_rows)
    has_interactions = has_likes or has_shares
    total_interactions = total_likes + total_shares if has_interactions else None

    platform_summary = []
    for platform in platforms:
        platform_rows = [row for row in competitor_rows if row["platform"] == platform]
        likes_recorded = any(row["likes_metric_count"] for row in platform_rows)
        shares_recorded = any(row["shares_metric_count"] for row in platform_rows)
        views_recorded = any(row["views_metric_count"] for row in platform_rows)
        likes = sum(row["total_likes"] for row in platform_rows)
        shares = sum(row["total_shares"] for row in platform_rows)
        platform_summary.append({
            "platform": platform,
            "name": platform_labels[platform],
            "posts": sum(row["total_posts"] for row in platform_rows),
            "comments": sum(row["total_comments"] for row in platform_rows),
            "likes": likes,
            "likes_recorded": likes_recorded,
            "shares": shares,
            "shares_recorded": shares_recorded,
            "views": sum(row["total_views"] for row in platform_rows),
            "views_recorded": views_recorded,
            "interactions": likes + shares if likes_recorded or shares_recorded else None,
        })

    chart_datasets = []
    if has_interactions:
        for business in business_names:
            by_platform = {
                row["platform"]: row for row in competitor_rows
                if row["business_name"] == business
            }
            chart_datasets.append({
                "label": business_label(business),
                "colorIndex": positions[business],
                "data": [
                    (by_platform[platform]["total_likes"] + by_platform[platform]["total_shares"])
                    if platform in by_platform and (
                        by_platform[platform]["likes_metric_count"]
                        or by_platform[platform]["shares_metric_count"]
                    )
                    else None
                    for platform in platforms
                ],
            })

    sentiment_comparison = [
        {
            "label": business_label(row["business_name"]), "total": row["analyzed_count"],
            "counts": {label: row[label] for label in ("positive", "negative", "neutral")},
            "percentages": {label: row[f"{label}_percentage"] if row["analyzed_count"] else None
                            for label in ("positive", "negative", "neutral")},
        }
        for row in business_summaries
    ]
    groups = []
    for role in ("Main Business", "Competitor"):
        scoped = [row for row in business_summaries if row["role"] == role]
        groups.append({
            "label": MAIN_BUSINESS if role == "Main Business" else "Competitors",
            "posts": sum(row["total_posts"] for row in scoped),
            "comments": sum(row["total_comments"] for row in scoped),
            "metrics": [metric for metric in ("likes", "shares", "views")
                        if any(row[f"{metric}_available"] for row in scoped)],
        })
    insights = []
    engaged = [(business_label(row["business_name"]), row["total_likes"] + row["total_shares"])
               for row in business_summaries if row["likes_available"] or row["shares_available"]]
    if len(engaged) > 1:
        most = max(value for _, value in engaged)
        leaders = ", ".join(name for name, value in engaged if value == most)
        insights.append(("Highest recorded business engagement", f"{leaders} · {most:,} recorded likes and shares"))
    analysed = [row for row in sentiment_comparison if row["total"]]
    if len(analysed) > 1:
        highest = max(row["counts"]["positive"] / row["total"] for row in analysed)
        leaders = [f"{row['label']} ({row['counts']['positive']:,} of {row['total']:,} analysed)"
                   for row in analysed if row["counts"]["positive"] / row["total"] == highest]
        insights.append(("Highest positive sentiment share", f"{highest:.1%} · " + ", ".join(leaders)))
    platforms_with_engagement = [row for row in platform_summary if row["interactions"] is not None]
    if len(platforms_with_engagement) > 1:
        most = max(row["interactions"] for row in platforms_with_engagement)
        leaders = ", ".join(row["name"] for row in platforms_with_engagement if row["interactions"] == most)
        insights.append(("Highest recorded platform engagement", f"{leaders} · {most:,} recorded likes and shares"))

    return render_template(
        "dashboard.html",
        active_page="competitors",
        page_title="Competitor Benchmarking",

        competitor_rows=competitor_rows,
        competitor_businesses=business_options,
        competitor_filters=filters,
        competitor_filter_error=filter_error,
        **management,
        competitor_platforms=platforms,
        competitor_platform_labels=platform_labels,
        competitor_platform_summary=platform_summary,
        competitor_business_summaries=business_summaries,
        competitor_sentiment_comparison=sentiment_comparison,
        competitor_scope_totals=groups,
        competitor_insights=insights,

        competitor_chart_datasets=chart_datasets,

        competitor_total_comments=total_comments,
        competitor_total_posts=total_posts,
        competitor_total_interactions=total_interactions,
        competitor_has_interactions=has_interactions,
        competitor_has_views=has_views,
        competitor_business_count=len({row["business_name"] for row in competitor_rows}),
    )


def get_report_data(user_id):
    """Return business and platform summaries for the current user."""
    db = get_db()

    selected_type = request.args.get("report_type", "main")
    if selected_type not in {"main", "benchmark"}:
        selected_type = "main"
    report_title = ("Main Business Performance Report" if selected_type == "main"
                    else "Competitor Benchmarking Report")
    business_options = _workspace_businesses(db, user_id)
    defaults = get_user_preferences(user_id)
    platform = request.args.get("platform", defaults["default_platform"]).strip().lower()
    filters, filter_error = _view_publication_filters()
    filters["platform"] = platform if platform in {*SOCIAL_PLATFORMS, "website"} else ""
    report_platforms = list(SOCIAL_PLATFORM_ORDER)
    if db.execute(
        "SELECT 1 FROM social_media_data WHERE user_id = ? AND LOWER(TRIM(platform)) = 'website'",
        (user_id,),
    ).fetchone() or filters["platform"] == "website":
        report_platforms.append("website")

    selected_range = request.args.get("range", "all")
    if selected_range not in {"all", "today", "7", "30", "90", "custom"}:
        selected_range = "all"
        filter_error = "Choose a valid report date range."
    if selected_range != "custom":
        filters["start"] = filters["end"] = ""
        if selected_range != "all":
            today = datetime.now().date()
            days = 1 if selected_range == "today" else int(selected_range)
            filters["start"] = (today - timedelta(days=days - 1)).isoformat()
            filters["end"] = today.isoformat()

    requested = _canonical_business_name(request.args.get("business", ""))
    competitor = _canonical_business_name(request.args.get("competitor", ""))
    competitor = next((name for name in business_options if name != MAIN_BUSINESS
                       and name.casefold() == competitor.casefold()), "")
    if selected_type == "main":
        business = next((name for name in business_options if name.casefold() == requested.casefold()),
                        MAIN_BUSINESS)
        if business != MAIN_BUSINESS:
            report_title = "Business Performance Report"
    else:
        business = MAIN_BUSINESS
    if selected_type == "benchmark":
        scope = [business, competitor] if competitor else business_options
    else:
        scope = [business]

    conditions, params = _publication_scope(user_id, filters, include_website=True)
    if filters["platform"] == "website":
        legacy_businesses = db.execute(
            f"""SELECT DISTINCT {SOCIAL_BUSINESS_SQL} FROM social_media_data AS sm
                WHERE sm.user_id = ? AND LOWER(TRIM(sm.platform)) = 'website'""",
            (user_id,),
        )
        scope = [row[0] for row in legacy_businesses if row[0]]
        business = ""
        report_title = "Website Performance Report"
    else:
        placeholders = ", ".join("LOWER(?)" for _ in scope)
        conditions.append(f"LOWER({SOCIAL_BUSINESS_SQL}) IN ({placeholders})")
        params.extend(scope)
    report_rows = _performance_rows(db, conditions, params)
    report_filters = {
        **filters, "business": business, "competitor": competitor, "report_type": selected_type,
        "range": selected_range,
    }
    timeline_rows = db.execute(
        f"""SELECT sm.published_at, LOWER(TRIM(sa.sentiment)) AS sentiment
            FROM social_media_data AS sm
            JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
            WHERE {' AND '.join(conditions)} AND {SENTIMENT_CONTENT_MATCH_SQL}""",
        params,
    )
    report_timeline = _sentiment_timeline(timeline_rows)

    total_records = sum(r["total_records"] for r in report_rows)
    total_comments = sum(r["total_comments"] for r in report_rows)
    has_likes = any(r["likes_metric_count"] for r in report_rows)
    has_shares = any(r["shares_metric_count"] for r in report_rows)
    has_views = any(r["views_metric_count"] for r in report_rows)
    has_interaction_metrics = has_likes or has_shares
    total_likes = (
        sum(r["total_likes"] for r in report_rows) if has_likes else None
    )
    total_shares = (
        sum(r["total_shares"] for r in report_rows) if has_shares else None
    )
    total_views = (
        sum(r["total_views"] for r in report_rows) if has_views else None
    )
    total_interactions = (
        sum(r["total_likes"] + r["total_shares"] for r in report_rows)
        if has_interaction_metrics else None
    )

    sentiment_totals = {
        "positive": sum(r["positive"] for r in report_rows),
        "negative": sum(r["negative"] for r in report_rows),
        "neutral": sum(r["neutral"] for r in report_rows),
    }

    total_text_items = sum(r["total_text_items"] for r in report_rows)
    analyzed_text_items = sum(sentiment_totals.values())

    business_names = sorted({
        r["business_name"] for r in report_rows
        if r["business_name"]
    })

    platform_names = [filters["platform"]] if filters["platform"] else SOCIAL_PLATFORM_ORDER
    platform_summary = []

    for platform in platform_names:
        platform_rows = [
            r for r in report_rows if r["platform"] == platform
        ]

        comments = sum(r["total_comments"] for r in platform_rows)
        likes = sum(r["total_likes"] for r in platform_rows)
        shares = sum(r["total_shares"] for r in platform_rows)
        views = sum(r["total_views"] for r in platform_rows)

        likes_recorded = any(r["likes_metric_count"] for r in platform_rows)
        shares_recorded = any(r["shares_metric_count"] for r in platform_rows)
        views_recorded = any(r["views_metric_count"] for r in platform_rows)
        platform_summary.append({
            "platform": PLATFORM_LABELS.get(platform, platform.title()),
            "records": sum(r["total_records"] for r in platform_rows),
            "comments": comments,
            "posts": sum(r["total_posts"] for r in platform_rows),
            "likes": likes,
            "likes_recorded": likes_recorded,
            "shares": shares,
            "shares_recorded": shares_recorded,
            "views": views,
            "views_recorded": views_recorded,
            "interactions": likes + shares if likes_recorded or shares_recorded else None,
        })

    # ==========================================
    # SMART INSIGHTS
    # ==========================================

    insights = []

    if total_records == 0:
        insights.append({
            "kind": "info",
            "title": "No data available yet",
            "text": "Add records through Data collection or adjust the report filters."
        })

    else:
        # Find the platform with the highest interactions.
        active_platforms = [
            item for item in platform_summary
            if item["interactions"] is not None
        ]

        if active_platforms:
            top_platform = max(
                active_platforms,
                key=lambda item: item["interactions"]
            )

            insights.append({
                "kind": "positive",
                "title": "Top-performing platform",
                "text": (
                    f"{top_platform['platform']} has the most recorded "
                    f"likes and shares: {top_platform['interactions']:,}."
                )
            })
        else:
            insights.append({
                "kind": "info",
                "title": "Engagement metrics unavailable",
                "text": "The selected records do not include recorded likes or shares."
            })

        # Analyse sentiment distribution.
        if analyzed_text_items > 0:
            positive_percentage = (
                sentiment_totals["positive"] / analyzed_text_items
            ) * 100

            negative_percentage = (
                sentiment_totals["negative"] / analyzed_text_items
            ) * 100

            if positive_percentage >= 50:
                insights.append({
                    "kind": "positive",
                    "title": "Positive customer feedback",
                    "text": (
                        f"{positive_percentage:.1f}% of analysed text items "
                        "are positive, indicating generally favourable feedback."
                    )
                })

            elif negative_percentage >= 30:
                insights.append({
                    "kind": "warning",
                    "title": "Negative feedback needs attention",
                    "text": (
                        f"{negative_percentage:.1f}% of analysed text items "
                        "are negative. Review customer concerns to identify "
                        "areas for improvement."
                    )
                })

            else:
                insights.append({
                    "kind": "info",
                    "title": "Sentiment overview",
                    "text": (
                        f"{positive_percentage:.1f}% of analysed text items "
                        "are positive. Continue monitoring customer feedback."
                    )
                })

        elif total_text_items > analyzed_text_items:
            insights.append({
                "kind": "info",
                "title": "Sentiment analysis pending",
                "text": "Analyse collected text items to generate sentiment insights."
            })

        # Find the business with the highest interactions.
        business_totals = {}

        for row in report_rows:
            name = row["business_name"]

            if name and (row["likes_metric_count"] or row["shares_metric_count"]):
                business_totals[name] = (
                    business_totals.get(name, 0)
                    + row["total_likes"]
                    + row["total_shares"]
                )

        if len(business_totals) > 1:
            top_business = max(
                business_totals,
                key=business_totals.get
            )

            insights.append({
                "kind": "info",
                "title": "Business engagement leader",
                "text": (
                    f"{top_business} has the highest recorded engagement "
                    f"with {business_totals[top_business]:,} interactions."
                )
            })

    report_comparison = []
    for name in scope:
        business_rows = [row for row in report_rows
                         if (row["business_name"] or "").casefold() == name.casefold()]
        counts = {label: sum(row[label] for row in business_rows)
                  for label in ("positive", "negative", "neutral")}
        count = sum(counts.values())
        report_comparison.append({
            "label": business_label(name),
            "color_index": business_options.index(name) if name in business_options else len(business_options),
            "total": count,
            "counts": counts,
            "percentages": {label: amount / count * 100 if count else None
                            for label, amount in counts.items()},
            "records": sum(row["total_records"] for row in business_rows),
            "interactions": (sum(row["total_likes"] + row["total_shares"] for row in business_rows)
                             if any(row["likes_metric_count"] or row["shares_metric_count"]
                                    for row in business_rows) else None),
        })
    recommendations = []
    if sentiment_totals["negative"]:
        recommendations.append(
            f"Review the {sentiment_totals['negative']:,} negative text items in scope for recurring concerns."
        )
    if total_records and not has_interaction_metrics:
        recommendations.append("Record likes and shares on future collections to support engagement comparisons.")
    if total_text_items > analyzed_text_items:
        recommendations.append(f"Analyse the {total_text_items - analyzed_text_items:,} pending text items.")
    if selected_type == "benchmark" and any(not item["records"] for item in report_comparison):
        recommendations.append("Collect records for businesses with no data in this period before comparing them.")

    return {
        "report_title": report_title,
        "report_scope": [business_label(name) for name in scope],
        "report_competitors": [name for name in business_options if name != MAIN_BUSINESS],
        "report_timeline": report_timeline,
        "report_comparison": report_comparison,
        "report_recommendations": recommendations,
        "report_rows": report_rows,
        "total_records": total_records,
        "total_comments": total_comments,
        "total_likes": total_likes,
        "total_shares": total_shares,
        "total_views": total_views,
        "total_interactions": total_interactions,
        "has_likes": has_likes,
        "has_shares": has_shares,
        "has_views": has_views,
        "has_interaction_metrics": has_interaction_metrics,
        "business_count": len(business_names),
        "platform_count": len({
            r["platform"] for r in report_rows
        }),
        "report_filter_error": filter_error,
        "business_names": business_names,
        "business_options": business_options,
        "report_filters": report_filters,
        "report_platforms": report_platforms,
        "platform_labels": PLATFORM_LABELS,
        "platform_summary": platform_summary,
        "sentiment_totals": sentiment_totals,
        "total_text_items": total_text_items,
        "analyzed_text_items": analyzed_text_items,
        "insights": insights,
    }

@app.route("/reports")
@login_required
def reports():
    report_data = get_report_data(session["user_id"])

    return render_template(
        "dashboard.html",
        active_page="reports",
        page_title="Reports",
        **report_data
    )

@app.route("/reports/export-csv")
@login_required
def export_report_csv():
    report_data = get_report_data(session["user_id"])

    output = io.StringIO(newline="")
    writer = csv.writer(output)

    writer.writerow([
        "Business Name",
        "Platform",
        "Posts",
        "Comments",
        "Likes",
        "Shares",
        "Views",
        "Total Interactions",
        "Positive",
        "Negative",
        "Neutral",
    ])

    for row in report_data["report_rows"]:
        writer.writerow([
            row["business_name"],
            PLATFORM_LABELS.get(row["platform"], row["platform"].title()),
            row["total_posts"],
            row["total_comments"],
            row["total_likes"] if row["likes_metric_count"] else "",
            row["total_shares"] if row["shares_metric_count"] else "",
            row["total_views"] if row["views_metric_count"] else "",
            (
                row["total_likes"] + row["total_shares"]
                if row["likes_metric_count"] or row["shares_metric_count"]
                else ""
            ),
            row["positive"],
            row["negative"],
            row["neutral"],
        ])

    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )

    response.headers["Content-Disposition"] = (
        'attachment; filename="socialbench_report.csv"'
    )

    return response

ACCOUNT_SETTINGS_SECTIONS = (
    ("general", "General", "fa-sliders"),
    ("account", "Account", "fa-user"),
    ("appearance", "Appearance", "fa-circle-half-stroke"),
    ("security", "Security", "fa-shield-halved"),
    ("notifications", "Notifications", "fa-bell"),
)
PROFILE_AVATAR_COLOURS = {
    "#7A263A": ("Blue", "blue"),
    "#687344": ("Purple", "purple"),
    "#A65D45": ("Pink", "pink"),
    "#3F4852": ("Indigo", "indigo"),
    "#B58A45": ("Sky blue", "sky"),
}


def _profile_form_token():
    token = session.get("profile_csrf_token")
    if not token:
        token = session["profile_csrf_token"] = secrets.token_urlsafe(32)
    return token


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    user_id = session["user_id"]
    section = request.args.get("section", "general")
    if section not in {key for key, _, _ in ACCOUNT_SETTINGS_SECTIONS}:
        section = "general"

    user = db.execute(
        "SELECT name, email, created_at FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if user is None:
        session.clear()
        flash("Your account could not be found. Please sign in again.", "error")
        return redirect(url_for("login"))

    businesses = [
        row["business_name"]
        for row in db.execute(
            """
            SELECT DISTINCT COALESCE(
                NULLIF(TRIM(business_name), ''),
                NULLIF(TRIM(competitor_name), '')
            ) AS business_name
            FROM social_media_data
            WHERE user_id = ?
              AND (TRIM(COALESCE(business_name, '')) <> ''
                   OR TRIM(COALESCE(competitor_name, '')) <> '')
            ORDER BY business_name COLLATE NOCASE
            """,
            (user_id,),
        )
    ]

    csrf_token = session.get("settings_csrf_token")
    if not csrf_token:
        csrf_token = session["settings_csrf_token"] = secrets.token_urlsafe(32)

    if request.method == "POST":
        settings_url = url_for("settings", section=section)
        submitted_token = request.form.get("csrf_token", "").encode("utf-8")
        if not secrets.compare_digest(submitted_token, csrf_token.encode("utf-8")):
            flash("Your settings form expired. Reload Settings and try again.", "error")
            return redirect(settings_url)

        action = request.form.get("action", "save")
        if action == "reset":
            try:
                db.execute("DELETE FROM user_settings WHERE user_id = ?", (user_id,))
                db.commit()
                flash("Your preferences have been reset to the defaults.", "success")
            except sqlite3.Error:
                db.rollback()
                app.logger.exception("Could not reset user settings")
                flash("Preferences could not be reset. Please try again.", "error")
            return redirect(settings_url)

        if action != "save":
            flash("Choose a valid settings action.", "error")
            return redirect(settings_url)

        allowed_values = {
            "language": {"en"},
            "date_format": {"DD/MM/YYYY", "MM/DD/YYYY", "YYYY-MM-DD"},
            "time_format": {"12-hour", "24-hour"},
            "dashboard_date_range": {"today", "7", "30", "all"},
            "theme_mode": {"light", "dark"},
            "theme_color": {"pastel"},
            "default_platform": {"", *SOCIAL_PLATFORMS},
            "default_business": {"", *businesses},
            "report_export_format": {"csv", "pdf"},
        }
        updates = {}
        for key, allowed in allowed_values.items():
            if key in request.form:
                value = request.form[key].strip()
                if value not in allowed:
                    field_name = key.replace("_", " ")
                    flash(f"Choose a valid value for {field_name}.", "error")
                    return redirect(settings_url)
                updates[key] = value
        for key in ("notify_data_collection", "notify_sentiment", "notify_reports", "notify_system"):
            if key in request.form:
                updates[key] = int(request.form[key] == "1")

        if not updates:
            flash("Choose at least one preference to save.", "error")
            return redirect(settings_url)

        # Write only the submitted preferences on conflict so independent
        # settings forms can save without replacing each other's changes.
        initial_values = DEFAULT_USER_PREFERENCES | updates
        columns = ", ".join(initial_values)
        placeholders = ", ".join("?" for _ in initial_values)
        assignments = ", ".join(f"{key} = excluded.{key}" for key in updates)
        try:
            db.execute(
                f"""
                INSERT INTO user_settings (user_id, {columns}, updated_at)
                VALUES (?, {placeholders}, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    {assignments}, updated_at = excluded.updated_at
                """,
                (
                    user_id, *initial_values.values(),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            db.commit()
            flash("Your preferences have been saved.", "success")
        except sqlite3.Error:
            db.rollback()
            app.logger.exception("Could not save user settings")
            flash("Preferences could not be saved. Please try again.", "error")
        return redirect(settings_url)

    preferences = get_user_preferences(user_id)
    if preferences["default_business"] not in businesses:
        preferences["default_business"] = ""
    return render_template(
        "dashboard.html",
        active_page="settings",
        page_title="Settings",
        settings=preferences,
        settings_section=section,
        settings_sections=ACCOUNT_SETTINGS_SECTIONS,
        settings_user=user,
        businesses=businesses,
        settings_csrf_token=csrf_token,
        profile_csrf_token=_profile_form_token() if section == "security" else None,
    )


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    db = get_db()
    user_id = session["user_id"]
    user = db.execute(
        "SELECT name, email, created_at, avatar_color FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if user is None:
        session.clear()
        flash("Your account could not be found. Please sign in again.", "error")
        return redirect(url_for("login"))

    csrf_token = _profile_form_token()
    edit_values = dict(user)
    show_editor = request.args.get("edit") == "1"

    if request.method == "POST":
        action = request.form.get("action", "")
        destination = (
            url_for("settings", section="security")
            if action == "change_password" else url_for("profile")
        )
        submitted_token = request.form.get("csrf_token", "").encode("utf-8")
        if not secrets.compare_digest(submitted_token, csrf_token.encode("utf-8")):
            flash("Your account form expired. Reload the page and try again.", "error")
            return redirect(destination)

        if action == "change_password":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")
            password_record = db.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            password_hash = password_record["password_hash"] if password_record else ""

            if not password_hash or not check_password_hash(password_hash, current_password):
                flash("Your current password is incorrect.", "error")
            elif len(new_password) < 8:
                flash("Your new password must contain at least 8 characters.", "error")
            elif not (
                any(char.islower() for char in new_password)
                and any(char.isupper() for char in new_password)
            ):
                flash("Your new password needs uppercase and lowercase letters.", "error")
            elif not any(char.isdigit() for char in new_password):
                flash("Your new password needs at least one number.", "error")
            elif not any(not char.isalnum() for char in new_password):
                flash("Your new password needs at least one special character.", "error")
            elif new_password == current_password:
                flash("Your new password must be different from your current password.", "error")
            elif new_password != confirm_password:
                flash("The new passwords do not match.", "error")
            else:
                try:
                    updated = db.execute(
                        "UPDATE users SET password_hash = ? WHERE id = ? AND password_hash = ?",
                        (generate_password_hash(new_password), user_id, password_hash),
                    )
                    db.commit()
                    if updated.rowcount:
                        flash("Your password has been changed successfully.", "success")
                    else:
                        flash("Your password may have changed. Enter your current password and try again.", "error")
                except sqlite3.Error:
                    db.rollback()
                    app.logger.exception("Could not change the account password")
                    flash("Your password could not be updated. Please try again.", "error")
            return redirect(destination)

        if action not in {"update_profile", "update_avatar"}:
            flash("Choose a valid profile action.", "error")
            return redirect(destination)

        show_editor = action == "update_profile"
        name = request.form.get("name", "").strip() if show_editor else user["name"]
        email = request.form.get("email", "").strip().lower() if show_editor else user["email"]
        avatar_color = request.form.get("avatar_color", user["avatar_color"])
        edit_values.update(name=name, email=email, avatar_color=avatar_color)

        if show_editor and not (2 <= len(name) <= 100):
            flash("Full name must be between 2 and 100 characters.", "error")
        elif show_editor and (len(email) > 254 or not valid_email(email)):
            flash("Please enter a valid email address.", "error")
        elif avatar_color not in PROFILE_AVATAR_COLOURS:
            flash("Please select a valid avatar colour.", "error")
        else:
            try:
                if action == "update_profile":
                    db.execute(
                        "UPDATE users SET name = ?, email = ?, avatar_color = ? WHERE id = ?",
                        (name, email, avatar_color, user_id),
                    )
                else:
                    db.execute(
                        "UPDATE users SET avatar_color = ? WHERE id = ?",
                        (avatar_color, user_id),
                    )
                db.commit()
                if action == "update_profile":
                    session.update(user_name=name, user_email=email)
                flash("Your profile has been updated.", "success")
                return redirect(destination)
            except sqlite3.IntegrityError:
                db.rollback()
                flash("This email address is already in use.", "error")
            except sqlite3.Error:
                db.rollback()
                app.logger.exception("Could not save the account profile")
                flash("Your profile could not be updated. Please try again.", "error")

    login_activities = db.execute(
        """
        SELECT logged_in_at, device, browser
        FROM login_activity
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 10
        """,
        (user_id,),
    ).fetchall()

    delete_account_csrf_token = session.get("delete_account_csrf_token")
    if not delete_account_csrf_token:
        delete_account_csrf_token = session["delete_account_csrf_token"] = secrets.token_urlsafe(32)

    return render_template(
        "dashboard.html",
        active_page="profile",
        page_title="My Profile",
        profile_user=user,
        profile_csrf_token=csrf_token,
        avatar_colours=PROFILE_AVATAR_COLOURS,
        profile_edit_values=edit_values,
        show_profile_editor=show_editor,
        login_activities=login_activities,
        delete_account_csrf_token=delete_account_csrf_token,
    )


@app.route("/delete-account", methods=["POST"])
@login_required
def delete_account():
    """Delete only the authenticated account after CSRF and password checks."""

    db = get_db()
    user_id = session["user_id"]
    csrf_token = session.get("delete_account_csrf_token", "")
    submitted_token = request.form.get("csrf_token", "")
    if not csrf_token or not secrets.compare_digest(
        submitted_token.encode("utf-8"), csrf_token.encode("utf-8")
    ):
        flash("Your deletion form expired. Reload your profile and try again.", "error")
        return redirect(url_for("profile"))

    current_password = request.form.get("current_password", "")
    previous_master_rows = []
    master_csv_updated = False

    try:
        # Lock out concurrent account changes while validating the password and
        # deleting this user's cascading records.
        db.execute("BEGIN IMMEDIATE")
        user = db.execute(
            "SELECT password_hash FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if user is None:
            db.rollback()
            session.clear()
            flash("Your account could not be found. Please sign in again.", "error")
            return redirect(url_for("login"))

        if not current_password or not check_password_hash(
            user["password_hash"], current_password
        ):
            db.rollback()
            flash("The current password is incorrect. Your account was not deleted.", "error")
            return redirect(url_for("profile"))

        previous_master_rows = [
            _serialize_master_row(row)
            for row in _master_csv_rows_from_db(db)
        ]
        deleted = db.execute(
            "DELETE FROM users WHERE id = ?",
            (user_id,),
        )
        if deleted.rowcount != 1:
            raise sqlite3.IntegrityError("The authenticated account was not deleted.")

        remaining_master_rows = [
            _serialize_master_row(row)
            for row in _master_csv_rows_from_db(db)
        ]
        _write_master_csv_atomically(remaining_master_rows)
        master_csv_updated = True
        db.commit()
    except Exception:
        if db.in_transaction:
            db.rollback()
        if master_csv_updated:
            try:
                _write_master_csv_atomically(previous_master_rows)
            except Exception:
                app.logger.exception("Master CSV rollback after failed account deletion also failed")
        app.logger.exception("Account deletion failed for authenticated user %s", user_id)
        flash("Account deletion could not be completed. Your account is still active.", "error")
        return redirect(url_for("profile"))

    session.clear()
    flash("Your account and associated data have been permanently deleted.", "success")
    return redirect(url_for("login"))

# ==========================================
# 8. LOGOUT
# ==========================================

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()

    flash("You have been signed out.", "success")

    return redirect(url_for("login"))


# ==========================================
# 9. FORGOT PASSWORD
# ==========================================

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()

        if not email or len(email) > 254 or not valid_email(email):
            flash("Please enter a valid email address.", "error")
            return render_template("forgot_password.html", email_value=email), 400

        db = get_db()
        user = db.execute(
            "SELECT id FROM users WHERE email = ?",
            (email,),
        ).fetchone()

        if user is None:
            # Do not reveal whether an email is registered.
            flash(
                "If an account exists for that email, recovery instructions can be issued."
                if DEBUG
                else "If an account exists for that email, recovery instructions have been sent.",
                "info",
            )
            return redirect(url_for("forgot_password"))

        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_reset_token(raw_token)

        expires_at = (
            datetime.now(timezone.utc)
            + timedelta(minutes=30)
        ).isoformat()

        # Invalidate previous unused reset links for this user.
        db.execute(
            """
            UPDATE password_resets
            SET used = 1
            WHERE user_id = ? AND used = 0
            """,
            (user["id"],),
        )

        db.execute(
            """
            INSERT INTO password_resets (
                user_id,
                token_hash,
                expires_at
            )
            VALUES (?, ?, ?)
            """,
            (
                user["id"],
                token_hash,
                expires_at,
            ),
        )

        db.commit()

        if DEBUG:
            recovery_url = url_for(
                "reset_password",
                token=raw_token,
                _external=True,
            )

            flash(
                "If an account exists for that email, recovery instructions can be issued.",
                "info",
            )
            flash(
                "Development recovery link: " + recovery_url,
                "dev-reset",
            )
        else:
            try:
                public_base_url = os.environ.get(
                    "PUBLIC_BASE_URL", ""
                ).rstrip("/")
                if not public_base_url.startswith("https://"):
                    raise RuntimeError(
                        "PUBLIC_BASE_URL must be set to the HTTPS site URL."
                    )

                recovery_url = (
                    public_base_url
                    + url_for("reset_password", token=raw_token)
                )
                send_password_reset_email(email, recovery_url)
            except Exception:
                # Do not leave a usable token behind when delivery failed.
                db.execute(
                    "UPDATE password_resets SET used = 1 WHERE token_hash = ?",
                    (token_hash,),
                )
                db.commit()
                app.logger.exception(
                    "Could not deliver a password reset email"
                )
                flash(
                    "Unable to send password recovery instructions right now. Please try again later.",
                    "error",
                )
            else:
                flash(
                    "If an account exists for that email, recovery instructions have been sent.",
                    "info",
                )

        return redirect(url_for("forgot_password"))

    return render_template("forgot_password.html", email_value="")


# ==========================================
# 10. RESET PASSWORD
# ==========================================

@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    db = get_db()

    token_hash = hash_reset_token(token)
    now = datetime.now(timezone.utc)

    reset = db.execute(
        """
        SELECT id, user_id, expires_at
        FROM password_resets
        WHERE token_hash = ? AND used = 0
        """,
        (token_hash,),
    ).fetchone()

    if reset is None:
        return render_template(
            "reset_password.html",
            token_invalid=True,
            error_message="This password reset link is invalid or has already been used.",
        ), 400

    expires_at = datetime.fromisoformat(reset["expires_at"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if expires_at <= now:
        db.execute(
            "UPDATE password_resets SET used = 1 WHERE id = ?",
            (reset["id"],),
        )
        db.commit()
        return render_template(
            "reset_password.html",
            token_invalid=True,
            error_message="This password reset link has expired. Please request a new one.",
        ), 400

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get(
            "confirm_password", ""
        )

        if len(password) < 8 or not password.strip():
            flash(
                "Your password must contain at least 8 characters.",
                "error",
            )
            return render_template("reset_password.html", token_invalid=False), 400

        if password != confirm_password:
            flash("The passwords do not match.", "error")
            return render_template("reset_password.html", token_invalid=False), 400

        db.execute(
            """
            UPDATE users
            SET password_hash = ?
            WHERE id = ?
            """,
            (
                generate_password_hash(password),
                reset["user_id"],
            ),
        )

        # Invalidate this token and any other open reset tokens for the user.
        db.execute(
            """
            UPDATE password_resets
            SET used = 1
            WHERE user_id = ? AND used = 0
            """,
            (reset["user_id"],),
        )

        db.commit()

        flash(
            "Password updated successfully. Please sign in.",
            "success",
        )

        return redirect(url_for("login"))

    return render_template("reset_password.html", token_invalid=False)


if __name__ == "__main__":
    app.run(debug=DEBUG)
