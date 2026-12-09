import os
import re
import math
import sqlite3
import secrets
import hashlib
import csv
import io
import tempfile
import smtplib
import ssl
from email.message import EmailMessage

from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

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
        OR (sm.record_type = 'post' AND sm.source_type <> 'manual' AND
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
    WHEN 'lepark thai street food' THEN 'Lepark Thai'
    ELSE TRIM(COALESCE(NULLIF(TRIM(sm.business_name), ''), sm.competitor_name))
END"""
SOCIAL_PLATFORM_SQL = "LOWER(TRIM(sm.platform)) IN ('facebook', 'instagram', 'tiktok')"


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
MASTER_DATASET_PREVIEW_COLUMNS = (
    "platform", "business_name", "account_url", "record_type", "post_id",
    "comment_id", "post_type", "post_url", "post_caption", "comment_text", "post_date",
    "comment_date", "likes_count", "shares_count", "views_count",
    "comments_count", "comment_likes", "sentiment", "collected_at",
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


def _migrate_legacy_master_dataset(db):
    """Upgrade the known prior CSV header from SQLite without losing records."""

    if not MASTER_DATASET_PATH.exists():
        return False, None
    try:
        with MASTER_DATASET_PATH.open("r", encoding="utf-8-sig", newline="") as handle:
            header = tuple(csv.reader(handle).__next__())
    except (OSError, csv.Error, StopIteration) as error:
        return False, str(error)
    if header != LEGACY_MASTER_DATASET_COLUMNS:
        return False, None
    _, error = refresh_master_dataset(db)
    return True, error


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


def check_master_csv_integrity(db):
    """Compare the shared CSV header and record IDs with SQLite."""

    try:
        ensure_master_csv()
        csv_rows = _read_master_csv_rows()
        csv_by_id = {row["record_id"]: row for row in csv_rows}
        db_rows = {
            str(row["record_id"]): _serialize_master_row(row)
            for row in _master_csv_rows_from_db(db)
        }
        if csv_by_id != db_rows:
            return False, "Master CSV is out of sync with SQLite. Refresh the dataset."
        return True, "Master CSV matches SQLite."
    except (OSError, sqlite3.Error, ValueError) as error:
        return False, f"Master CSV integrity check failed: {error}"


def get_user_master_stats(db, user_id, business_name=None):
    conditions = ["user_id = ?"]
    parameters = [user_id]
    if business_name:
        conditions.append("LOWER(TRIM(COALESCE(business_name, ''))) = LOWER(?)")
        parameters.append(business_name)
        conditions.append("LOWER(TRIM(platform)) IN ('facebook', 'instagram', 'tiktok')")
    row = db.execute(
        f"""SELECT COUNT(*) AS total_records,
                  SUM(CASE WHEN LOWER(platform) = 'facebook' THEN 1 ELSE 0 END) AS facebook_records,
                  SUM(CASE WHEN LOWER(platform) = 'instagram' THEN 1 ELSE 0 END) AS instagram_records,
                  SUM(CASE WHEN LOWER(platform) = 'tiktok' THEN 1 ELSE 0 END) AS tiktok_records,
                  SUM(CASE WHEN LOWER(platform) = 'website' THEN 1 ELSE 0 END) AS website_records,
                  COUNT(CASE WHEN record_type = 'comment' THEN 1 END) AS total_comments,
                  COUNT(CASE WHEN record_type = 'post' THEN 1 END) AS total_posts,
                  MAX(collected_at) AS last_updated
           FROM social_media_data WHERE {' AND '.join(conditions)}""",
        parameters,
    ).fetchone()
    return {key: row[key] or 0 for key in (
        "total_records", "facebook_records", "instagram_records",
        "tiktok_records", "website_records", "total_comments", "total_posts",
    )} | {"last_updated": row["last_updated"]}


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
IMPORT_REQUIRED_COLUMNS = {
    "platform", "business_name", "comment_text", "collected_at", "source_type",
}
IMPORT_SUPPORTED_COLUMNS = set(CSV_DATASET_COLUMNS) | {"published_at"}


def _inspect_import_file(content, extension, dataset_group="combined"):
    """Validate once for both preview and import, with original row numbers."""
    if extension != ".csv":
        raise ValueError("Only CSV files are supported.")
    if len(content) > MAX_IMPORT_BYTES:
        raise ValueError("The import file must be 5 MB or smaller.")
    if dataset_group not in {"combined", "main", "competitors"}:
        raise ValueError("Choose either the main business or competitor dataset.")

    try:
        decoded = content.decode("utf-8-sig")
        reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
        header = next(reader, None)
        if not header or not any(value.strip() for value in header):
            raise ValueError("The CSV file is empty or has no header row.")
        columns = [value.strip() for value in header]
        normalized = [value.lower().replace(" ", "_") for value in columns]
        required = IMPORT_REQUIRED_COLUMNS if dataset_group == "combined" else set(CSV_DATASET_COLUMNS)
        missing = sorted(required - set(normalized))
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
                if dataset_group == "competitors" and record["business_name"] not in BENCHMARK_BUSINESSES[1:]:
                    raise ValueError(
                        f"{row_label}: business_name in the competitor file must be SIAM or Lepark Thai."
                    )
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
        "can_import": bool(records and (not errors or dataset_group == "combined")),
    }


def _find_post_record(db, user_id, platform, business_name, post_url,
                      external_id, post_caption, exclude_id=0):
    row = db.execute(
        f"""
        SELECT sm.id FROM social_media_data AS sm
        WHERE sm.user_id = ? AND LOWER(TRIM(sm.platform)) = ?
          AND LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)
          AND sm.record_type = 'post' AND sm.id <> ?
          AND (
              (? IS NOT NULL AND (sm.external_id = ? OR sm.post_id = ?))
              OR (? IS NOT NULL AND social_post_key(sm.post_url) = ?)
              OR (? IS NULL AND sm.post_url IS NULL AND sm.post_caption = ?)
          )
        ORDER BY COALESCE(sm.external_id = ?, 0) DESC, sm.id LIMIT 1
        """,
        (
            user_id, platform, business_name, exclude_id,
            external_id, external_id, external_id, post_url, _social_post_key(post_url),
            post_url, post_caption, external_id,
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
        post_caption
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
                   collected_at = COALESCE(?, collected_at)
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
        post_id, comment.get("published_at"),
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
               SET collected_at = COALESCE(?, collected_at),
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
                    ON CONFLICT(social_media_data_id) DO NOTHING""",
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
                           collection_limit=None):
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cursor = db.execute(
        """INSERT INTO collection_runs (
               user_id, platform, business_name, account_name, account_url,
               post_url, source_type, collection_limit, started_at, status
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')""",
        (
            user_id, platform, business_name or "", account_name or None,
            account_url or None, post_url or None, source_type,
            collection_limit, started_at,
        ),
    )
    db.commit()
    return cursor.lastrowid, started_at


def _finish_collection_run(db, run_id, *, status, posts=0, comments=0,
                           successful=0, failed=0, error_summary=None,
                           platform=None, business_name=None,
                           records_returned=None):
    db.execute(
        """UPDATE collection_runs
           SET status = ?, posts_collected = ?, comments_collected = ?,
               records_returned = COALESCE(?, records_returned),
               successful_records = ?, failed_records = ?, error_summary = ?,
               completed_at = ?, platform = COALESCE(?, platform),
               business_name = COALESCE(?, business_name)
           WHERE id = ?""",
        (
            status, posts, comments, records_returned, successful, failed,
            (error_summary or "")[:3000] or None,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            platform, business_name, run_id,
        ),
    )
    db.commit()


















def _import_collection_file(db, user_id, uploaded_file, dataset_group="combined"):
    source_type = "csv_import"
    extension = ".csv"
    content = uploaded_file.read(MAX_IMPORT_BYTES + 1)
    run_id, _ = _create_collection_run(
        db, user_id=user_id, platform="multiple", business_name="",
        account_name=None, account_url=None, post_url=None,
        source_type=source_type,
    )

    try:
        records, validation = _inspect_import_file(content, extension, dataset_group)
        errors = validation["errors"]
        if not validation["can_import"]:
            raise ValueError(" ".join(errors[:5]))
    except ValueError as error:
        _finish_collection_run(
            db, run_id, status="failed", failed=1, error_summary=str(error),
            records_returned=0,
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
    record_ids = []
    for record in records:
        try:
            post_count, comment_count, duplicate_count, saved_ids, _comment_id = _save_social_record(
                db,
                user_id=user_id,
                run_id=run_id,
                record=record,
                source_type=source_type,
            )
        except sqlite3.Error:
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
        errors.append(
            "SQLite saved the records, but the master CSV could not be updated. "
            "Use Refresh Dataset to retry."
        )
    imported_count = posts_added + comments_added
    if imported_count or duplicates:
        status = "partial" if errors else "completed"
    else:
        status = "failed"
    summary = "; ".join(errors[:8]) or None
    _finish_collection_run(
        db, run_id, status=status, posts=posts_added, comments=comments_added,
        successful=posts_added + comments_added, failed=len(errors),
        error_summary=summary, platform=run_platform, business_name=run_business,
        records_returned=len(records),
    )
    message = (
        f"Imported {posts_added} posts and {comments_added} comments; "
        f"skipped {duplicates} duplicate records."
        if imported_count
        else f"No new records imported; skipped {duplicates} duplicate records."
    )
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


def render_login(status=200):
    """Render the login page while preserving the selected form."""

    return render_template(
        "login.html",
        mode=request.args.get("mode", "signin"),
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
            return render_login(400)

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
            return render_login(401)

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
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if len(name) < 2 or len(name) > 100:
        flash(
            "Enter a name between 2 and 100 characters.",
            "error",
        )
        return redirect(url_for("login", mode="signup"))

    if not valid_email(email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("login", mode="signup"))

    if len(password) < 8:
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

@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    user_id = session["user_id"]
    preferences = get_user_preferences(user_id)

    valid_ranges = {"today", "7", "30", "all", "custom"}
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

    today = datetime.now().date()
    selected_start = ""
    selected_end = ""
    filter_start = None
    filter_end = None

    if selected_range == "today":
        filter_start = filter_end = today
    elif selected_range in {"7", "30"}:
        filter_end = today
        filter_start = today - timedelta(days=int(selected_range) - 1)
    elif selected_range == "custom":
        raw_start = request.args.get("start", "").strip()
        raw_end = request.args.get("end", "").strip()
        try:
            filter_start = (
                datetime.strptime(raw_start, "%Y-%m-%d").date()
                if raw_start else None
            )
            filter_end = (
                datetime.strptime(raw_end, "%Y-%m-%d").date()
                if raw_end else None
            )
            if filter_start and filter_end and filter_start > filter_end:
                raise ValueError("Start date must be before end date.")
        except ValueError:
            flash("Choose a valid dashboard date range.", "error")
            selected_range = default_range
            filter_start = filter_end = None
            if selected_range == "today":
                filter_start = filter_end = today
            elif selected_range in {"7", "30"}:
                filter_end = today
                filter_start = today - timedelta(
                    days=int(selected_range) - 1
                )

    if filter_start:
        selected_start = filter_start.isoformat()
    if filter_end:
        selected_end = filter_end.isoformat()

    selected_platform = request.args.get("platform", "").strip().lower()
    if selected_platform not in {"", *SOCIAL_PLATFORM_ORDER}:
        selected_platform = ""

    available_businesses = {
        _canonical_business_name(row["business_name"])
        for row in db.execute("SELECT DISTINCT business_name FROM social_media_data WHERE user_id = ?", (user_id,))
    }
    business_options = [business for business in BENCHMARK_BUSINESSES
                        if business in MANUAL_BUSINESSES or business in available_businesses]
    selected_business = _canonical_business_name(request.args.get("business", ""))
    if selected_business not in business_options:
        selected_business = ""

    selected_sentiment = request.args.get("sentiment", "").strip().lower()
    if selected_sentiment not in {
        "", "positive", "negative", "neutral", "unanalysed"
    }:
        selected_sentiment = ""

    benchmark_names = ", ".join("?" for _ in business_options)
    benchmark_scope = f"LOWER({SOCIAL_BUSINESS_SQL}) IN ({benchmark_names})"
    benchmark_params = [user_id, *(name.casefold() for name in business_options)]
    conditions = ["sm.user_id = ?", SOCIAL_PLATFORM_SQL, benchmark_scope]
    params = benchmark_params.copy()
    if selected_business:
        conditions.append(f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)")
        params.append(selected_business)
    if filter_start:
        conditions.append("SUBSTR(sm.published_at, 1, 10) >= DATE(?)")
        params.append(filter_start.isoformat())
    if filter_end:
        conditions.append("SUBSTR(sm.published_at, 1, 10) <= DATE(?)")
        params.append(filter_end.isoformat())
    if selected_platform:
        conditions.append("LOWER(TRIM(sm.platform)) = ?")
        params.append(selected_platform)
    if selected_sentiment:
        conditions.append(SENTIMENT_CONTENT_MATCH_SQL)
    if selected_sentiment == "unanalysed":
        conditions.append(
            "(sa.id IS NULL OR LOWER(TRIM(COALESCE(sa.sentiment, ''))) "
            "NOT IN ('positive', 'negative', 'neutral'))"
        )
    elif selected_sentiment:
        conditions.append("LOWER(TRIM(sa.sentiment)) = ?")
        params.append(selected_sentiment)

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
            sm.post_url,
            sm.post_id,
            sm.likes,
            sm.shares,
            sm.views,
            SUBSTR(sm.published_at, 1, 10) AS publication_date,
            sm.collected_at,
            JULIANDAY(sm.collected_at) AS collection_order,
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
    comparison_by_business = {}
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
    latest_collections = sorted(
        records, key=lambda row: (row["collection_order"] or 0, row["id"]), reverse=True,
    )[:4]
    recent_activity = []
    for row in latest_collections:
        is_post_record = row["record_type"] == "post"
        recent_activity.append({
            "platform": platform_labels.get(row["platform"], row["platform"].title()),
            "type": "Post" if is_post_record else "Comment",
            "detail": (
                (row["post_caption"] or row["account_name"] or "Post collected")
                if is_post_record else (row["comment_text"] or "Comment collected")
            ),
            "collected_at": row["collected_at"],
            "business": business_label(row["business_name"]),
            "sentiment": row["sentiment"] if row["sentiment"] in sentiment_names else "",
        })
    platform_groups = {}
    sentiment_platform = {
        name: {sentiment: 0 for sentiment in sentiment_names}
        for name in SOCIAL_PLATFORM_ORDER if any(row["platform"] == name for row in records)
    }
    total_posts = total_comments = 0
    timeline = {}
    content_groups = {}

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
        business = _canonical_business_name(row["business_name"])
        business_sentiment = comparison_by_business.setdefault(business, dict.fromkeys(sentiment_names, 0))
        source = source_labels.get((row["source_type"] or "").strip().lower(), "Other saved records")
        source_counts[source] = source_counts.get(source, 0) + 1
        comment = (row["comment_text"] or "").strip()
        post_url = (row["post_url"] or "").strip()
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
        sentiment = row["sentiment"]
        comment_count = int(not is_post_record)

        total_comments += comment_count
        total_posts += int(is_post_record)
        if sentiment in sentiment_counts:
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
                "engagement": 0,
                "positive": 0,
                "negative": 0,
                "neutral": 0,
                "platforms": {},
            })
            date_group["engagement"] += likes + shares + comment_count
            if sentiment in sentiment_names:
                date_group[sentiment] += 1
                platform_series = date_group["platforms"].setdefault(
                    platform,
                    {name: 0 for name in sentiment_names},
                )
                platform_series[sentiment] += 1

        post_key = _social_post_key(post_url) or row["post_id"] or f"record:{row['id']}"
        content_key = (post_key, platform, business)
        content = content_groups.setdefault(content_key, {
            "platform": platform_labels.get(platform, platform.title() or "—"),
            "business_name": business,
            "post_info": (row["post_caption"] or "").strip()
                or comment[:160]
                or (row["account_name"] or "").strip()
                or "Post details unavailable",
            "has_post": is_post_record,
            "comments": 0,
            "likes": 0,
            "shares": 0,
            "metric_counts": {"likes": 0, "shares": 0},
        })
        if is_post_record:
            content["post_info"] = row["post_caption"] or row["account_name"] or content["post_info"]
            content["has_post"] = True
        content["comments"] += comment_count
        content["likes"] += likes
        content["shares"] += shares
        content["metric_counts"]["likes"] += int(likes_value is not None)
        content["metric_counts"]["shares"] += int(shares_value is not None)

    total_sentiment = sum(sentiment_counts.values())
    sentiment_percentages = {
        name: round(count / total_sentiment * 100, 1) if total_sentiment else 0
        for name, count in sentiment_counts.items()
    }

    platform_order = [name for name in SOCIAL_PLATFORM_ORDER if name in platform_groups]
    platform_performance = []
    for platform in platform_order:
        group = platform_groups[platform]
        platform_performance.append({
            "platform": platform_labels[platform],
            "posts": group["post_count"],
            **group["metrics"],
            **{
                f"{metric}_available": group["metric_counts"][metric] > 0
                for metric in ("likes", "shares", "views")
            },
        })
    trend_labels = sorted(timeline)
    engagement_trend = [timeline[label]["engagement"] for label in trend_labels]
    sentiment_trend = {
        sentiment: [
            timeline[label][sentiment]
            if sum(timeline[label][name] for name in sentiment_names) > 0
            else None
            for label in trend_labels
        ]
        for sentiment in sentiment_names
    }
    sentiment_trend_by_platform = {
        platform: {
            sentiment: [
                (
                    timeline[label]["platforms"][platform][sentiment]
                    if platform in timeline[label]["platforms"]
                    and sum(timeline[label]["platforms"][platform].values()) > 0
                    else None
                )
                for label in trend_labels
            ]
            for sentiment in sentiment_names
        }
        for platform in platform_order
    }
    sentiment_trend_points = sum(
        1 for label in trend_labels
        if sum(timeline[label][sentiment] for sentiment in sentiment_names) > 0
    )

    top_content = []
    for item in content_groups.values():
        item["engagement"] = item["likes"] + item["shares"] + item["comments"]
        if not item["has_post"] or not item["engagement"]:
            continue
        for metric in ("likes", "shares"):
            item[f"{metric}_available"] = item["metric_counts"][metric] > 0
        top_content.append(item)
    top_content.sort(key=lambda item: item["engagement"], reverse=True)

    competitor_count = sum(business != MAIN_BUSINESS for business in comparison_by_business)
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

    competitors_with_sentiment = [
        item for item in competitor_comparison if item["business"] != MAIN_BUSINESS
    ]
    dashboard_insights = []
    platform_engagement = {
        item["platform"]: item["likes"] + item["shares"] + item["comments"]
        for item in platform_performance
    }
    best_engagement = max(platform_engagement.values(), default=0)
    if best_engagement:
        leaders = [name for name, count in platform_engagement.items() if count == best_engagement]
        dashboard_insights.append({
            "title": "Leading platform" if len(leaders) == 1 else "Platforms tied for lead",
            "value": ", ".join(leaders),
            "detail": f"{best_engagement:,} recorded interactions per platform" if len(leaders) > 1
                      else f"{best_engagement:,} recorded interactions",
            "icon": "fa-arrow-trend-up",
        })
    if not selected_sentiment:
        for sentiment in ("positive", "negative"):
            high_share = max(
                (item["percentages"][sentiment] for item in competitors_with_sentiment),
                default=0,
            )
            if high_share:
                leaders = [
                    item for item in competitors_with_sentiment
                    if item["percentages"][sentiment] == high_share
                ]
                dashboard_insights.append({
                    "title": f"Highest {sentiment} share",
                    "value": ", ".join(item["label"] for item in leaders),
                    "detail": (
                        f"{high_share:.1f}% of {leaders[0]['total']:,} analysed items"
                        if len(leaders) == 1 else f"Tied at {high_share:.1f}% of analysed items"
                    ),
                    "icon": "fa-face-smile" if sentiment == "positive" else "fa-face-frown",
                })

    if selected_range == "all":
        actual_dates = [row["publication_date"] for row in records if row["publication_date"]]
        selected_start = min(actual_dates, default="")
        selected_end = max(actual_dates, default="")

    dashboard_filters = {
        "range": selected_range,
        "start": selected_start,
        "end": selected_end,
        "platform": selected_platform,
        "business": selected_business,
        "sentiment": selected_sentiment,
        "period": period,
    }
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
        sentiment_trend_by_platform=sentiment_trend_by_platform,
        sentiment_trend_points=sentiment_trend_points,
        trend_labels=trend_labels,
        engagement_trend=engagement_trend,
        trend_period=period,
        platform_performance=platform_performance,
        top_content=top_content[:5],
        competitor_comparison=competitor_comparison,
        has_competitor_sentiment=bool(competitors_with_sentiment),
        recent_activity=recent_activity,
        dashboard_insights=dashboard_insights,
        dashboard_filters=dashboard_filters,
        sentiment_model_metrics=load_evaluation_metrics(BASE_DIR),
        business_options=business_options,
        dashboard_platforms=SOCIAL_PLATFORM_ORDER,
        platform_labels=PLATFORM_LABELS,
        has_saved_data=bool(available_businesses),
        has_dashboard_data=bool(records),
    )


def _collection_scope(user_id, *, default_business=""):
    """Use the same saved-record filters for the table and its CSV export."""
    filters = {
        "q": request.args.get("q", "").strip()[:200],
        "platform": request.args.get("platform", "").lower().strip(),
        "business": _canonical_business_name(request.args.get("business", default_business))[:150],
        "kind": request.args.get("kind", "").lower().strip(),
        "from_date": request.args.get("from_date", "").strip(),
        "to_date": request.args.get("to_date", "").strip(),
    }
    if filters["platform"] not in SOCIAL_PLATFORMS:
        filters["platform"] = ""
    if filters["kind"] not in {"post", "comment"}:
        filters["kind"] = ""

    error = None
    try:
        for key in ("from_date", "to_date"):
            if filters[key]:
                filters[key] = datetime.strptime(filters[key], "%Y-%m-%d").date().isoformat()
        if filters["from_date"] and filters["to_date"] and filters["from_date"] > filters["to_date"]:
            raise ValueError("Reversed date range")
    except ValueError:
        filters["from_date"] = filters["to_date"] = ""
        error = "Enter a valid collection date range, with the start on or before the end."

    conditions = ["sm.user_id = ?", SOCIAL_PLATFORM_SQL]
    params = [user_id]
    columns = {
        "platform": "LOWER(TRIM(sm.platform)) = ?",
        "business": f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)",
        "kind": "sm.record_type = ?",
        "from_date": "sm.collected_at >= ?",
        "to_date": "SUBSTR(sm.collected_at, 1, 10) <= ?",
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

    return filters, " AND ".join(conditions), params, error


def _owned_social_record(db, user_id, record_id):
    row = db.execute(
        f"""SELECT sm.*, {SOCIAL_BUSINESS_SQL} AS normalized_business_name
            FROM social_media_data AS sm
            WHERE sm.user_id = ? AND sm.id = ? AND {SOCIAL_PLATFORM_SQL}""",
        (user_id, record_id),
    ).fetchone()
    return dict(row) | {"business_name": row["normalized_business_name"]} if row else None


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


def _save_manual_record(db, user_id, form, previous=None):
    business = _canonical_business_name(form.get("business_name"))
    previous_business = _canonical_business_name(previous["business_name"]) if previous else None
    if not business or (business not in MANUAL_BUSINESSES and business != previous_business):
        raise ValueError("Choose a business from the list.")

    record_type = form.get("kind", "")
    if record_type not in {"post", "comment"}:
        raise ValueError("Choose Post or Comment.")
    text = form.get("text", "").strip()
    post_url = _clean_import_text(form.get("post_url"))
    account_name = _clean_import_text(form.get("account_name"))
    manual = previous is None or previous["source_type"] == "manual"
    prior_form = _manual_form_values(previous)
    for key, value, label in (
        ("post_url", post_url, "Enter the public post URL."),
        ("account_name", account_name, "Enter the account name."),
        ("text", text, "Enter the post caption." if record_type == "post" else "Enter the customer comment."),
    ):
        if not value and (manual or prior_form.get(key) or record_type != prior_form.get("kind")):
            raise ValueError(label)
    raw = {
        **form,
        "source_type": record_type,
        "business_name": business,
        "business_type": (
            previous["business_type"] if previous and business == previous_business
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
            record["post_caption"], exclude_id=record_id,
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


@app.route("/data-collection", methods=["GET", "POST"])
@app.route("/data-collection/<int:record_id>/edit", methods=["GET", "POST"], endpoint="edit_collected_comment")
@login_required
def data_collection(record_id=None):
    db = get_db()
    user_id = session["user_id"]
    filters, conditions, params, filter_error = _collection_scope(user_id)
    filter_args = {key: value for key, value in filters.items() if value}
    csrf_token = session.get("collection_history_csrf_token")
    if not csrf_token:
        csrf_token = session["collection_history_csrf_token"] = secrets.token_urlsafe(32)

    editable = _owned_social_record(db, user_id, record_id) if record_id is not None else None
    if record_id is not None and editable is None:
        flash("This record could not be found.", "error")
        return redirect(url_for("data_collection", **filter_args, _anchor="collection-feedback"))
    form_values = _manual_form_values(editable)

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "save_manual":
            submitted = request.form.get("csrf_token", "")
            if not secrets.compare_digest(submitted.encode("utf-8"), csrf_token.encode("utf-8")):
                flash("Your collection form expired. Reload the page and try again.", "error")
                return redirect(url_for("data_collection", _anchor="manual-collection"))

            form_values = request.form.to_dict()
            try:
                db.execute("BEGIN IMMEDIATE")
                current = _owned_social_record(db, user_id, record_id) if editable else None
                if editable and current is None:
                    raise ValueError("This record was deleted. Reload Saved records.")
                saved_id, kind = _save_manual_record(db, user_id, form_values, current)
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
                if kind == "comment":
                    _, warning = _analyse_comment_ids(db, user_id, [saved_id])
                    if warning:
                        flash(warning, "info")
                _, error = refresh_master_dataset(db)
                if error:
                    flash("The record was saved. Refresh the master CSV when available.", "info")
                return redirect(url_for("data_collection", **(filter_args if editable else {}), _anchor="collection-feedback"))
        elif not record_id and action == "refresh_master":
            _, error = refresh_master_dataset(db)
            if error:
                flash("The master CSV could not be refreshed. Please try again.", "error")
            else:
                flash("Master CSV refreshed successfully from SQLite.", "success")
            return redirect(url_for("data_collection", _anchor="collection-feedback"))
        elif not record_id and action in {"import_file", "import_csv"}:
            uploaded_file = request.files.get("data_file") or request.files.get("csv_file")
            dataset_group = (request.form.get("dataset_group") or "combined").strip().lower()
            if not uploaded_file or not uploaded_file.filename:
                flash("Choose a CSV file to import.", "error")
            elif Path(uploaded_file.filename).suffix.lower() != ".csv":
                flash("Only CSV files are supported.", "error")
            elif dataset_group not in {"combined", "main", "competitors"}:
                flash("Choose either the main business or competitor dataset.", "error")
            else:
                _import_collection_file(db, user_id, uploaded_file, dataset_group=dataset_group)
            return redirect(url_for("data_collection", _anchor="collection-feedback"))
        else:
            flash("Choose a collection action.", "error")
            return redirect(url_for("data_collection"))

    if filter_error:
        flash(filter_error, "error")

    platform_totals = db.execute(
        f"""SELECT LOWER(TRIM(sm.platform)) AS platform, COUNT(*) AS records,
                   COUNT(CASE WHEN sm.record_type = 'post' THEN 1 END) AS posts,
                   COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS comments
            FROM social_media_data AS sm WHERE {conditions}
            GROUP BY LOWER(TRIM(sm.platform))""",
        params,
    ).fetchall()
    total_records = sum(row["records"] for row in platform_totals)
    page_size = request.args.get("page_size", 10, type=int)
    if page_size not in {10, 25, 50}:
        page_size = 10
    total_pages = max(1, (total_records + page_size - 1) // page_size)
    page = min(max(1, request.args.get("page", 1, type=int)), total_pages)

    records = db.execute(
        f"""SELECT sm.*, {SOCIAL_BUSINESS_SQL} AS normalized_business_name, sa.sentiment
            FROM social_media_data AS sm
            LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
            WHERE {conditions}
            ORDER BY sm.collected_at DESC, sm.id DESC LIMIT ? OFFSET ?""",
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    business_options = sorted(set(MANUAL_BUSINESSES) | {
        row[0] for row in db.execute(
            f"""SELECT DISTINCT {SOCIAL_BUSINESS_SQL} FROM social_media_data AS sm
                WHERE sm.user_id = ? AND {SOCIAL_PLATFORM_SQL}""", (user_id,),
        ) if row[0]
    }, key=str.casefold)
    collection_records = []
    for row in records:
        record = dict(row)
        record["business_name"] = row["normalized_business_name"]
        record["platform"] = row["platform"].strip().lower()
        record["post_link"] = None
        if row["post_url"]:
            try:
                _validate_import_social_url(record["platform"], row["post_url"], "post_url", "Record")
            except ValueError:
                pass
            else:
                record["post_link"] = row["post_url"]
        collection_records.append(record)

    if not MASTER_DATASET_PATH.exists():
        refresh_master_dataset(db)
    _, migration_error = _migrate_legacy_master_dataset(db)
    if migration_error:
        app.logger.error("Legacy master CSV migration failed: %s", migration_error)
    master_integrity, master_integrity_message = check_master_csv_integrity(db)
    master_stats = get_user_master_stats(db, user_id, business_name=MAIN_BUSINESS)
    master_preview = [
        _serialize_master_row(row)
        for row in reversed(_master_csv_rows_from_db(db, user_id=user_id))
        if _canonical_business_name(row["business_name"]) == MAIN_BUSINESS
        and row["platform"].strip().lower() in SOCIAL_PLATFORMS
    ][:25]
    collection_history = db.execute(
        """SELECT cr.id, cr.platform, cr.business_name, cr.started_at, cr.comments_collected,
                  records_returned, successful_records, failed_records, cr.status, cr.error_summary
           FROM collection_runs AS cr
           WHERE cr.user_id = ? AND cr.source_type = 'csv_import'
             AND (cr.successful_records = 0 OR EXISTS (
                 SELECT 1 FROM social_media_data AS sm
                 WHERE sm.collection_run_id = cr.id AND sm.user_id = cr.user_id
             ))
           ORDER BY cr.id DESC LIMIT 30""",
        (user_id,),
    ).fetchall()

    manual_businesses = MANUAL_BUSINESSES.copy()
    if editable:
        manual_businesses.setdefault(editable["business_name"], editable["business_type"] or "")
    return render_template(
        "dashboard.html",
        active_page="collection",
        page_title="Data Collection",
        record_id=record_id,
        editable=editable,
        form_values=form_values,
        manual_businesses=manual_businesses,
        collection_filters=filters,
        collection_filter_args=filter_args,
        collection_records=collection_records,
        collection_page=page,
        collection_page_size=page_size,
        collection_total_pages=total_pages,
        collection_total=total_records,
        collection_post_total=sum(row["posts"] for row in platform_totals),
        collection_comment_total=sum(row["comments"] for row in platform_totals),
        collection_platform_totals={row["platform"]: row["records"] for row in platform_totals},
        business_options=business_options,
        platform_labels=PLATFORM_LABELS,
        collection_history=collection_history,
        collection_history_csrf_token=csrf_token,
        master_dataset_filename=MASTER_DATASET_PATH.name,
        master_dataset_preview_columns=MASTER_DATASET_PREVIEW_COLUMNS,
        master_integrity=master_integrity,
        master_integrity_message=master_integrity_message,
        master_stats=master_stats,
        master_preview=master_preview,
    )


@app.route("/data-collection/history/<int:run_id>/delete", methods=["POST"])
@login_required
def delete_collection_history(run_id):
    """Delete one history entry for the authenticated user, keeping saved data."""

    csrf_token = session.get("collection_history_csrf_token", "")
    submitted_token = request.form.get("csrf_token", "")
    if not csrf_token or not secrets.compare_digest(
        submitted_token.encode("utf-8"), csrf_token.encode("utf-8")
    ):
        flash("Your history form expired. Reload the page and try again.", "error")
        return redirect(url_for("data_collection"))

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute(
            """DELETE FROM collection_runs
               WHERE id = ? AND user_id = ? AND source_type = 'csv_import'
""",
            (run_id, session["user_id"]),
        )
        if cursor.rowcount != 1:
            db.rollback()
            flash("Collection history entry not found or access denied.", "error")
        else:
            # social_media_data.collection_run_id uses ON DELETE SET NULL, so
            # deleting history does not remove comments or posts collected in that run.
            db.commit()
            flash(
                "Collection history entry deleted. Collected records remain saved.",
                "success",
            )
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Collection history deletion failed for user %s", session["user_id"])
        flash("The collection history entry could not be deleted. Please try again.", "error")

    return redirect(url_for("data_collection"))


@app.route("/data-collection/<int:comment_id>/delete", methods=["POST"])
@login_required
def delete_collected_comment(comment_id):
    user_id = session["user_id"]
    filters, _, _, _ = _collection_scope(user_id)
    destination = url_for("data_collection", **{k: v for k, v in filters.items() if v}, _anchor="collection-feedback")
    token = session.get("collection_history_csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(submitted.encode("utf-8"), token.encode("utf-8")):
        flash("Your collection form expired. Reload the page and try again.", "error")
        return redirect(destination)

    db = get_db()
    try:
        cursor = db.execute(
            f"""DELETE FROM social_media_data AS sm
                WHERE sm.id = ? AND sm.user_id = ? AND {SOCIAL_PLATFORM_SQL}""",
            (comment_id, user_id),
        )
        db.commit()
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Could not delete a social media record")
        flash("The record could not be deleted. Please try again.", "error")
        return redirect(destination)

    if cursor.rowcount == 0:
        flash("This record could not be found.", "error")
    else:
        flash("Record deleted.", "success")
        _, error = refresh_master_dataset(db)
        if error:
            flash("Refresh the master CSV to update the generated copy.", "info")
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
@login_required
def preview_collection_import():
    uploaded_file = request.files.get("data_file")
    filename = (uploaded_file.filename or "").strip() if uploaded_file else ""
    dataset_group = (request.form.get("dataset_group") or "combined").strip().lower()
    if not filename:
        return jsonify({"error": "Choose a CSV file first."}), 400
    if dataset_group not in {"combined", "main", "competitors"}:
        return jsonify({"error": "Choose either the main business or competitor dataset."}), 400

    extension = Path(filename).suffix.lower()
    if extension != ".csv":
        return jsonify({"error": "Only CSV files are supported. Export a CSV from Google Colab and try again."}), 400
    try:
        _, metadata = _inspect_import_file(
            uploaded_file.read(MAX_IMPORT_BYTES + 1), extension, dataset_group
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

@app.route("/sentiment-analysis")
@login_required
def sentiment_analysis():
    db = get_db()
    user_id = session["user_id"]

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
            sa.sentiment,
            ml.confidence AS ml_confidence
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        LEFT JOIN sentiment_predictions AS ml
            ON ml.social_media_data_id = sm.id
           AND ml.user_id = sm.user_id
           AND ml.model_name = 'existing_ml'
        WHERE sm.user_id = ?
          AND {SENTIMENT_CONTENT_MATCH_SQL}
        ORDER BY sm.id DESC
        """,
        (user_id,),
    ).fetchall()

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

    return redirect(url_for("sentiment_analysis"))


@app.route("/competitor-benchmarking")
@login_required
def competitor_benchmarking():
    db = get_db()
    user_id = session["user_id"]

    has_siam = db.execute(
        f"""SELECT 1 FROM social_media_data AS sm
            WHERE sm.user_id = ? AND LOWER({SOCIAL_BUSINESS_SQL}) = 'siam'
              AND {SOCIAL_PLATFORM_SQL} LIMIT 1""",
        (user_id,),
    ).fetchone()
    business_names = list(BENCHMARK_BUSINESSES if has_siam else MANUAL_BUSINESSES)
    placeholders = ", ".join("?" for _ in business_names)
    rows = db.execute(
        f"""
        SELECT {SOCIAL_BUSINESS_SQL} AS business_name,
               GROUP_CONCAT(DISTINCT NULLIF(TRIM(sm.business_type), '')) AS business_type,
               LOWER(TRIM(sm.platform)) AS platform,
               COUNT(CASE WHEN sm.record_type = 'post' THEN 1 END) AS total_posts,
               COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS total_comments,
               CAST(TOTAL(sm.likes) AS INTEGER) AS total_likes,
               COUNT(sm.likes) AS likes_metric_count,
               CAST(TOTAL(sm.shares) AS INTEGER) AS total_shares,
               COUNT(sm.shares) AS shares_metric_count,
               CAST(TOTAL(sm.views) AS INTEGER) AS total_views,
               COUNT(sm.views) AS views_metric_count,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                                     AND LOWER(TRIM(COALESCE(sa.sentiment, ''))) = 'positive'
                                   THEN 1 END) AS positive,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                                     AND LOWER(TRIM(COALESCE(sa.sentiment, ''))) = 'negative'
                                   THEN 1 END) AS negative,
               COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                                     AND LOWER(TRIM(COALESCE(sa.sentiment, ''))) = 'neutral'
                                   THEN 1 END) AS neutral
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
          AND LOWER({SOCIAL_BUSINESS_SQL}) IN ({placeholders})
          AND LOWER(TRIM(sm.platform)) IN ('facebook', 'instagram', 'tiktok')
        GROUP BY LOWER({SOCIAL_BUSINESS_SQL}), LOWER(TRIM(sm.platform))
        ORDER BY business_name, platform
        """,
        (user_id, *(name.casefold() for name in business_names)),
    ).fetchall()

    platforms = [
        platform for platform in SOCIAL_PLATFORM_ORDER
        if any(row["platform"] == platform for row in rows)
    ]
    platform_labels = PLATFORM_LABELS
    rows_by_key = {
        (
            BUSINESS_NAME_ALIASES.get((row["business_name"] or "").strip().casefold(), row["business_name"]),
            row["platform"],
        ): dict(row)
        for row in rows
    }

    competitor_rows = [
        rows_by_key[(business, platform)]
        for business in business_names
        for platform in platforms
        if (business, platform) in rows_by_key
    ]

    business_summaries = []
    for index, business in enumerate(business_names):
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
                "businessKey": business.casefold(),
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

    return render_template(
        "dashboard.html",
        active_page="competitors",
        page_title="Competitor Benchmarking",

        competitor_rows=competitor_rows,
        competitor_businesses=business_names,
        competitor_platforms=platforms,
        competitor_platform_labels=platform_labels,
        competitor_platform_summary=platform_summary,
        competitor_business_summaries=business_summaries,

        competitor_chart_datasets=chart_datasets,

        competitor_total_comments=total_comments,
        competitor_total_posts=total_posts,
        competitor_total_interactions=total_interactions,
        competitor_has_views=has_views,
        competitor_business_count=len({row["business_name"] for row in competitor_rows}),
    )


def get_report_data(user_id):
    """Return business and platform summaries for the current user."""
    db = get_db()

    # ==========================================
    # REPORT FILTER SETTINGS
    # ==========================================

    selected_range = request.args.get("range", "all").strip()
    selected_start = request.args.get("start", "").strip()
    selected_end = request.args.get("end", "").strip()
    defaults = get_user_preferences(user_id)
    selected_platform = request.args.get(
        "platform", defaults["default_platform"]
    ).strip().lower()
    selected_business = _canonical_business_name(request.args.get(
        "business", defaults["default_business"]
    ))

    allowed_ranges = {"all", "7", "30", "90", "custom"}
    report_platforms = {
        row["platform"] for row in db.execute(
            "SELECT DISTINCT LOWER(TRIM(platform)) AS platform FROM social_media_data WHERE user_id = ?",
            (user_id,),
        )
    }
    allowed_platforms = {"", *SOCIAL_PLATFORMS, "website"}
    report_filter_error = ""

    if selected_range not in allowed_ranges:
        selected_range = "all"
        report_filter_error = "Choose a valid report date range."

    if selected_platform not in allowed_platforms:
        selected_platform = ""
        report_filter_error = "Choose a valid platform filter."

    today = datetime.now().date()

    filter_conditions = ["sm.user_id = ?"]
    filter_params = [user_id]

    if selected_range in {"7", "30", "90"}:
        days = int(selected_range)
        start_date = (today - timedelta(days=days - 1)).isoformat()

        filter_conditions.append("SUBSTR(sm.published_at, 1, 10) >= DATE(?)")
        filter_conditions.append("SUBSTR(sm.published_at, 1, 10) <= DATE(?)")
        filter_params.extend([start_date, today.isoformat()])

    elif selected_range == "custom":
        try:
            if selected_start:
                datetime.strptime(selected_start, "%Y-%m-%d")

            if selected_end:
                datetime.strptime(selected_end, "%Y-%m-%d")

            if selected_start and selected_end and selected_start > selected_end:
                selected_start = ""
                selected_end = ""
                report_filter_error = "The report start date must be on or before the end date."

        except ValueError:
            selected_start = ""
            selected_end = ""
            report_filter_error = "Choose valid report dates."

        if selected_start:
            filter_conditions.append(
                "SUBSTR(sm.published_at, 1, 10) >= DATE(?)"
            )
            filter_params.append(selected_start)

        if selected_end:
            filter_conditions.append(
                "SUBSTR(sm.published_at, 1, 10) <= DATE(?)"
            )
            filter_params.append(selected_end)

    if selected_platform:
        filter_conditions.append("LOWER(sm.platform) = ?")
        filter_params.append(selected_platform)

    if selected_business:
        filter_conditions.append(f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)")
        filter_params.append(selected_business)

    report_filters = {
        "range": selected_range,
        "start": selected_start,
        "end": selected_end,
        "platform": selected_platform,
        "business": selected_business,
    }

    rows = db.execute(
        f"""
        SELECT
            {SOCIAL_BUSINESS_SQL} AS business_name,
            LOWER(sm.platform) AS platform,
            COUNT(*) AS total_records,
            COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS total_comments,
            COUNT(CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                       THEN 1 END) AS total_text_items,
            CAST(TOTAL(sm.likes) AS INTEGER) AS total_likes,
            COUNT(sm.likes) AS likes_metric_count,
            CAST(TOTAL(sm.shares) AS INTEGER) AS total_shares,
            COUNT(sm.shares) AS shares_metric_count,
            CAST(TOTAL(sm.views) AS INTEGER) AS total_views,
            COUNT(sm.views) AS views_metric_count,
            SUM(
                CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                          AND LOWER(COALESCE(sa.sentiment, '')) = 'positive'
                THEN 1 ELSE 0 END
            ) AS positive,
            SUM(
                CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                          AND LOWER(COALESCE(sa.sentiment, '')) = 'negative'
                THEN 1 ELSE 0 END
            ) AS negative,
            SUM(
                CASE WHEN {SENTIMENT_CONTENT_MATCH_SQL}
                          AND LOWER(COALESCE(sa.sentiment, '')) = 'neutral'
                THEN 1 ELSE 0 END
            ) AS neutral
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE {" AND ".join(filter_conditions)}
        GROUP BY
            LOWER({SOCIAL_BUSINESS_SQL}), LOWER(sm.platform)
        ORDER BY business_name, platform
        """,
        filter_params
    ).fetchall()

    report_rows = [dict(row) for row in rows]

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

    # Keep the filter choices complete when a saved default platform/business
    # combination currently has no matching rows.
    business_option_rows = db.execute(
        """
        SELECT DISTINCT COALESCE(
            NULLIF(TRIM(business_name), ''),
            NULLIF(TRIM(competitor_name), '')
        ) AS business_name
        FROM social_media_data
        WHERE user_id = ?
          AND (
              TRIM(COALESCE(business_name, '')) <> ''
              OR TRIM(COALESCE(competitor_name, '')) <> ''
          )
        ORDER BY business_name COLLATE NOCASE
        """,
        (user_id,),
    ).fetchall()
    business_options = sorted({_canonical_business_name(row["business_name"]) for row in business_option_rows}, key=str.casefold)

    platform_names = ["instagram", "tiktok", "facebook", "website"]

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

        if business_totals:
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

    return {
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
        "report_filter_error": report_filter_error,
        "business_names": business_names,
        "business_options": business_options,
        "report_filters": report_filters,
        "report_platforms": sorted(report_platforms | ({selected_platform} if selected_platform else set())),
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
            row["platform"].title(),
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
        db = get_db()

        # Do not reveal whether an email is registered.
        flash(
            "If an account exists for that email, "
            "recovery instructions can be issued.",
            "info",
        )

        user = db.execute(
            "SELECT id FROM users WHERE email = ?",
            (email,),
        ).fetchone()

        if user:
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

        return redirect(url_for("forgot_password"))

    return render_template("forgot_password.html")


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
        abort(
            400,
            description="This password reset link is invalid or expired.",
        )

    expires_at = datetime.fromisoformat(reset["expires_at"])

    if expires_at <= now:
        abort(
            400,
            description="This password reset link is invalid or expired.",
        )

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get(
            "confirm_password", ""
        )

        if len(password) < 8:
            flash(
                "Your password must contain at least 8 characters.",
                "error",
            )

        elif password != confirm_password:
            flash("The passwords do not match.", "error")

        else:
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

            # Each reset link can only be used once.
            db.execute(
                """
                UPDATE password_resets
                SET used = 1
                WHERE id = ?
                """,
                (reset["id"],),
            )

            db.commit()

            flash(
                "Password updated successfully. Please sign in.",
                "success",
            )

            return redirect(url_for("login"))

    return render_template("reset_password.html")


if __name__ == "__main__":
    app.run(debug=DEBUG)
