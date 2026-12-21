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
from collections import Counter, defaultdict
from email.message import EmailMessage

from datetime import date, datetime, timedelta, timezone
from functools import wraps
from http.client import HTTPException
from pathlib import Path
from statistics import median, quantiles
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import xlsxwriter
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
    send_file,
)
from werkzeug.security import (
    generate_password_hash,
    check_password_hash,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.datastructures import MultiDict
from dotenv import load_dotenv

# Load project-root settings before importing local modules that may inspect
# environment-backed configuration. Existing process variables take precedence.
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)

from sentiment_models import (
    MODEL_LABELS,
    has_prediction_model,
    load_active_model,
    load_evaluation_metrics,
    normalize_sentiment_batch,
)
import benchbot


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


@app.after_request
def keep_workspace_responses_current(response):
    # Returning to an authenticated view must read the current saved records.
    if session.get("user_id") and request.endpoint != "static":
        response.cache_control.private = True
        response.cache_control.no_store = True
    return response


DEFAULT_USER_PREFERENCES = {
    "language": "en",
    "date_format": "DD/MM/YYYY",
    "time_format": "24-hour",
    "dashboard_date_range": "all",
    "theme_mode": "light",
    "theme_color": "pastel",
    "sidebar_density": "comfortable",
    "notify_data_collection": 1,
    "notify_sentiment": 1,
    "notify_reports": 1,
    "notify_system": 1,
    "default_platform": "",
    "default_business": "",
    "default_sentiment": "",
    "report_export_format": "pdf",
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

    # Add account fields without rebuilding users or changing existing records.
    user_columns = {
        row["name"]
        for row in db.execute("PRAGMA table_info(users)").fetchall()
    }

    if "avatar_color" not in user_columns:
        db.execute("""
            ALTER TABLE users
            ADD COLUMN avatar_color TEXT NOT NULL DEFAULT '#7A263A'
        """)
    if "avatar_image" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN avatar_image BLOB")
    if "password_updated_at" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN password_updated_at TEXT")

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
            sidebar_density TEXT NOT NULL DEFAULT 'comfortable',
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
            default_sentiment TEXT NOT NULL DEFAULT '',
            report_export_format TEXT NOT NULL DEFAULT 'pdf',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)
    settings_columns = {row["name"] for row in db.execute("PRAGMA table_info(user_settings)")}
    if "sidebar_density" not in settings_columns:
        db.execute("ALTER TABLE user_settings ADD COLUMN sidebar_density TEXT NOT NULL DEFAULT 'comfortable'")
    if "default_sentiment" not in settings_columns:
        db.execute("ALTER TABLE user_settings ADD COLUMN default_sentiment TEXT NOT NULL DEFAULT ''")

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

    from workspace_improvements import init_schema as init_workspace_schema
    init_workspace_schema(db)
    # Existing accounts keep their main-business data; empty accounts start setup.
    db.execute("""INSERT OR IGNORE INTO workspace_identity(user_id,main_business)
        SELECT u.id,COALESCE((SELECT COALESCE(NULLIF(sm.business_name,''),sm.competitor_name)
            FROM social_media_data sm WHERE sm.user_id=u.id
            AND LOWER(COALESCE(sm.business_type,'')) IN ('main business','main') ORDER BY sm.id LIMIT 1),
            (SELECT COALESCE(NULLIF(sm.business_name,''),sm.competitor_name)
             FROM social_media_data sm WHERE sm.user_id=u.id ORDER BY sm.id LIMIT 1),'') FROM users u""")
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
          AND NOT EXISTS (SELECT 1 FROM sentiment_reviews sr
              WHERE sr.record_id=sm.id AND sr.user_id=sm.user_id AND sr.active=1
                AND sr.reviewed_text=sm.comment_text)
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

def _invalidate_saved_text_analysis(db, user_id, record_id):
    """Invalidate labels and human approval in the same source-edit transaction."""
    from workspace_improvements import invalidate_source_review
    db.execute("DELETE FROM sentiment_analysis WHERE social_media_data_id = ?", (record_id,))
    db.execute("DELETE FROM sentiment_predictions WHERE social_media_data_id = ?", (record_id,))
    db.execute("DELETE FROM sentiment_language_notes WHERE record_id=? AND user_id=?", (record_id,user_id))
    invalidate_source_review(db, user_id, record_id)


def _current_source_review_label(db, user_id, record_id):
    row = db.execute("""SELECT sr.label FROM sentiment_reviews sr
        JOIN social_media_data sm ON sm.id=sr.record_id AND sm.user_id=sr.user_id
        WHERE sr.user_id=? AND sr.record_id=? AND sr.active=1
          AND sm.record_type='comment' AND sr.reviewed_text=sm.comment_text""",
        (user_id,record_id)).fetchone()
    return row[0] if row else None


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
    preferences["theme_mode"] = "light"
    return preferences


@app.context_processor
def inject_user_preferences():
    """Make the signed-in user's display settings available on app pages."""

    user_id = session.get("user_id")
    preferences = get_user_preferences(user_id)
    latest_records = []
    if user_id is not None and preferences["notify_data_collection"]:
        latest_records = get_db().execute(
            """SELECT platform, record_type, collected_at FROM social_media_data
               WHERE user_id = ? ORDER BY id DESC LIMIT 3""",
            (user_id,),
        ).fetchall()
    return {
        "user_preferences": preferences,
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


def current_main_business():
    """Resolve account setup without changing another account's business scope."""
    from flask import has_request_context
    if has_request_context() and session.get('user_id'):
        configured=get_db().execute('SELECT main_business FROM workspace_identity WHERE user_id=?',(session['user_id'],)).fetchone()
        if configured is not None:
            return configured[0] or 'Your business'
    # Compatibility for legacy databases until their identity is migrated.
    return MAIN_BUSINESS


@app.before_request
def require_workspace_setup():
    uid=session.get('user_id')
    if not uid or request.endpoint in {'static','home','login','register','logout','workspace_setup','benchbot_message','forgot_password','reset_password'}:
        return
    row=get_db().execute('SELECT main_business FROM workspace_identity WHERE user_id=?',(uid,)).fetchone()
    if row is not None and not row[0]:
        if request.method=='GET' and request.endpoint in {'strategy_tools','strategy_lab'}:
            session['workspace_setup_next']=request.full_path.rstrip('?')
        return redirect(url_for('workspace_setup'))


def _workspace_businesses(db, user_id, *, include_website=False):
    """Use existing businesses and the user's saved competitor names."""
    names = {}
    configured = db.execute('SELECT main_business FROM workspace_identity WHERE user_id=?',(user_id,)).fetchone()
    if configured and configured[0]: names[configured[0].casefold()] = configured[0]
    elif configured is None: names[current_main_business().casefold()] = current_main_business()
    for item in db.execute('SELECT name FROM workspace_competitors WHERE user_id=? ORDER BY name',(user_id,)):
        names.setdefault(item[0].casefold(),item[0])
    platforms = f"({SOCIAL_PLATFORM_SQL} OR LOWER(TRIM(sm.platform)) = 'website')" if include_website else SOCIAL_PLATFORM_SQL
    for row in db.execute(
        f"""SELECT {SOCIAL_BUSINESS_SQL} FROM social_media_data AS sm
            WHERE sm.user_id = ? AND {platforms} ORDER BY sm.id""",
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
                if dataset_group == "main" and record["business_name"] != current_main_business():
                    raise ValueError(
                        f"{row_label}: business_name in the main business file must be {current_main_business()}."
                    )
                if dataset_group == "competitors" and record["business_name"] == current_main_business():
                    raise ValueError(
                        f"{row_label}: use Data Collection to import records for {current_main_business()}."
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
            _invalidate_saved_text_analysis(db, user_id, existing_id)
        if sentiment in SENTIMENT_LABELS:
            sentiment = _current_source_review_label(db, user_id, existing_id) or sentiment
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
            _invalidate_saved_text_analysis(db, user_id, existing_id)
        sentiment = comment.get("sentiment")
        if sentiment in {"positive", "negative", "neutral"}:
            sentiment = _current_source_review_label(db, user_id, existing_id) or sentiment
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

        if source_type=='csv_import' and record.get('sentiment') in SENTIMENT_LABELS:
            from sentiment_languages import language_hint, VERSION
            for saved_id in record_ids:
                if _current_source_review_label(db,user_id,saved_id):continue
                saved=db.execute(f'SELECT record_type,{SENTIMENT_TEXT_SQL} AS text FROM social_media_data sm WHERE id=? AND user_id=?',(saved_id,user_id)).fetchone()
                db.execute('''INSERT INTO sentiment_language_notes
                    (record_id,user_id,source_text,source_kind,method,language,mixed,needs_review,reasons_json,version,updated_at)
                    VALUES (?,?,?,?,'saved_label',?,0,1,?,?,?) ON CONFLICT(record_id) DO UPDATE SET
                    source_text=excluded.source_text,source_kind=excluded.source_kind,method=excluded.method,
                    language=excluded.language,mixed=0,needs_review=1,reasons_json=excluded.reasons_json,
                    version=excluded.version,updated_at=excluded.updated_at''',
                    (saved_id,user_id,saved['text'] or '',saved['record_type'],language_hint(saved['text']),
                     json.dumps(['CSV-provided label; not independently verified by the model.']),VERSION,datetime.now(timezone.utc).isoformat()))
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
            f"""SELECT sm.id, sm.record_type, {SENTIMENT_TEXT_SQL} AS comment_text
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
        deferred = 0
        from sentiment_languages import assess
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
            assessment=assess(row['comment_text'],sentiment,confidence)
            db.execute('''INSERT INTO sentiment_language_notes
                (record_id,user_id,source_text,source_kind,method,language,mixed,needs_review,reasons_json,version,updated_at)
                SELECT sm.id,sm.user_id,?,?,?,?,?,?,?,?,? FROM social_media_data sm
                WHERE sm.id=? AND sm.user_id=? AND sm.record_type=? AND '''+SENTIMENT_TEXT_SQL+'''=?
                ON CONFLICT(record_id) DO UPDATE SET source_text=excluded.source_text,source_kind=excluded.source_kind,
                method=excluded.method,language=excluded.language,mixed=excluded.mixed,needs_review=excluded.needs_review,
                reasons_json=excluded.reasons_json,version=excluded.version,updated_at=excluded.updated_at''',
                (row['comment_text'],row['record_type'],assessment['method'],assessment['language'],int(assessment['mixed']),
                 int(assessment['needs_review']),json.dumps(assessment['reasons']),assessment['version'],datetime.now(timezone.utc).isoformat(),
                 row['id'],user_id,row['record_type'],row['comment_text']))
            if assessment['label'] is None:
                deferred += 1
                continue
            sentiment=assessment['label']
            confidence=assessment['confidence']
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
                explanation=json.dumps(assessment,ensure_ascii=False),
            )
            analyzed += 1
        db.commit()
        return analyzed, (f'{deferred} text item(s) remain pending because the language or wording needs human review. Open Data Review to label supported comments.' if deferred else None)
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
    db.execute('UPDATE collection_runs SET dataset_group=? WHERE id=? AND user_id=?',(dataset_group,run_id,user_id))
    db.commit()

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
        return run_id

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
        db.executemany('INSERT OR IGNORE INTO import_record_links(run_id,record_id,user_id) VALUES (?,?,?)',
                       [(run_id,rid,user_id) for rid in saved_ids])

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
    message = (f"Imported {posts_added} {'post' if posts_added == 1 else 'posts'} and "
               f"{comments_added} {'comment' if comments_added == 1 else 'comments'}"
               if imported_count else "No new records imported")
    message += (f". Matched {duplicates} existing {'record' if duplicates == 1 else 'records'}; "
                f"{skipped} {'row was' if skipped == 1 else 'rows were'} not saved.")
    if errors:
        message += f" {len(errors)} row or processing issue(s): " + "; ".join(errors[:3])
        flash(message, "error" if not imported_count else "info")
    elif not imported_count:
        flash(message, "info" if duplicates else "error")
    else:
        flash(message, "success")
    return run_id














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
    contact_email = os.environ.get("SOCIALBENCH_CONTACT_EMAIL", "").strip()
    return render_template(
        "public_home.html",
        contact_email=contact_email if valid_email(contact_email) else "",
        copyright_year=date.today().year,
        benchbot_questions=[question for _, question in benchbot.QUESTIONS],
        benchbot_hosted=bool(os.environ.get("SOCIALBENCH_INSIGHTS_URL", "").strip().startswith("https://")),
    )


@app.post("/benchbot/message")
def benchbot_message():
    if session.get("user_id"):
        return jsonify(error="BenchBot is available on the public homepage."), 403
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
        request.origin and request.origin != request.host_url.rstrip("/")
    ):
        return jsonify(error="Open BenchBot from the SocialBench AI homepage."), 403

    request.max_content_length = 4096
    try:
        payload = request.get_json(silent=True)
    except RequestEntityTooLarge:
        return jsonify(error="Keep your question under 500 characters."), 413
    question = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(question, str) or not question.strip() or len(question) > 500:
        return jsonify(error="Enter a question between 1 and 500 characters."), 400
    if not benchbot.allow_request(request.remote_addr):
        return jsonify(error="BenchBot is busy. Give it a minute and try again."), 429, {"Retry-After": "60"}

    question = question.strip()
    topic, exact = benchbot.find_topic(question)
    reply, destination = benchbot.TOPICS.get(topic, (benchbot.UNKNOWN_REPLY, None))
    endpoint = os.environ.get("SOCIALBENCH_INSIGHTS_URL", "").strip()
    if not exact and endpoint.startswith("https://") and benchbot.provider_slots.acquire(blocking=False):
        try:
            evidence = {
                "task": "homepage_assistant",
                "instructions": benchbot.INSTRUCTIONS,
                "knowledge": benchbot.KNOWLEDGE,
                "question": question,
            }
            reply = _dashboard_insights_provider(endpoint, os.environ.get("SOCIALBENCH_INSIGHTS_KEY", ""), evidence)
        except (HTTPException, OSError, ValueError):
            app.logger.warning("BenchBot provider unavailable. A local reply was returned.")
        finally:
            benchbot.provider_slots.release()

    links = {
        "about": ("About SocialBench AI", url_for("home", _anchor="about")),
        "features": ("Explore Features", url_for("home", _anchor="features")),
        "contact": ("Contact", url_for("home", _anchor="contact")),
        "register": ("Get Started", url_for("login", mode="signup")),
        "signin": ("Sign In", url_for("login")),
        "recovery": ("Password Recovery", url_for("forgot_password")),
    }
    link = None
    if destination:
        label, url = links[destination]
        link = {"label": label, "url": url}
    return jsonify(reply=reply, link=link), 200, {"Cache-Control": "no-store"}


# ==========================================
# 5. SIGN IN
# ==========================================

@app.route('/workspace-setup',methods=['GET','POST'])
@login_required
def workspace_setup():
    db=get_db();uid=session['user_id']
    token=session.setdefault('workspace_setup_csrf',secrets.token_urlsafe(32))
    row=db.execute('SELECT main_business FROM workspace_identity WHERE user_id=?',(uid,)).fetchone()
    existing=row[0] if row else ''
    peers=[r[0] for r in db.execute('SELECT name FROM workspace_competitors WHERE user_id=? ORDER BY name',(uid,))]
    error=None
    if request.method=='POST':
        if not secrets.compare_digest(token.encode(),request.form.get('csrf_token','').encode()):abort(400)
        name=_canonical_business_name(request.form.get('main_business'))
        competitors=list(dict.fromkeys(_canonical_business_name(v.strip()) for v in request.form.get('competitors','').splitlines() if v.strip()))
        if not 2<=len(name)<=150:error='Enter your business name using 2–150 characters.'
        elif len(competitors)>20 or any(not 2<=len(v)<=150 for v in competitors):error='Add up to 20 competitors, with 2–150 characters per name.'
        elif any(v.casefold()==name.casefold() for v in competitors):error='Your main business cannot also be a competitor.'
        elif existing and name!=existing and db.execute('SELECT 1 FROM social_media_data WHERE user_id=? LIMIT 1',(uid,)).fetchone():error='Your business already has saved records. Keep its name unchanged when updating competitors.'
        if not error:
            db.execute('INSERT INTO workspace_identity(user_id,main_business) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET main_business=excluded.main_business',(uid,name))
            db.execute('DELETE FROM workspace_competitors WHERE user_id=?',(uid,))
            db.executemany('INSERT OR IGNORE INTO workspace_competitors(user_id,name) VALUES (?,?)',[(uid,v) for v in competitors])
            db.commit()
            flash('Workspace ready. Add your first post or customer comment.','success')
            destination=session.pop('workspace_setup_next','')
            if destination.split('?',1)[0] not in {'/strategy-tools','/strategy-lab'}:destination=url_for('dashboard')
            return redirect(destination)
    return render_template('dashboard.html',active_page='setup',page_title='Set Up Workspace',setup_token=token,setup_error=error,setup_name=request.form.get('main_business',existing),setup_competitors=request.form.get('competitors','\n'.join(peers)))




@app.route("/login", methods=["GET", "POST"])
def login():
    # Homepage feature links may return only to these known local destinations.
    tool_destinations = {url_for('strategy_tools', tool=tool) for tool in (
        'blind-spots', 'mixed', 'radar', 'campaigns', 'content', 'experiments'
    )}
    tool_destinations.update((url_for('strategy_lab'), url_for('strategy_tools'), url_for('dashboard')))
    if 'next' in request.args:
        destination = request.args.get('next', '')
        session.pop('_login_destination', None)
        if destination in tool_destinations:
            session['_login_destination'] = destination
    if session.get("user_id"):
        return redirect(session.pop('_login_destination', None) or url_for("dashboard"))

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

        destination = session.get('_login_destination')
        if destination not in tool_destinations:
            destination = url_for('dashboard')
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

        return redirect(destination)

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
    confirmation = request.form.get("confirm_password")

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

    if confirmation is not None and password != confirmation:
        session["_auth_signup_form"] = {"name": name, "email": email}
        flash("The passwords do not match.", "error")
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
    db.execute('INSERT INTO workspace_identity(user_id,main_business) VALUES (?,?)',(cursor.lastrowid,''))
    db.commit()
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
    from workspace_improvements import EXCLUDED_SQL
    conditions.append(EXCLUDED_SQL)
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


def _view_publication_filters(values=None, *, keep_invalid=False):
    values = request.args if values is None else values
    filters = {name: values.get(name, "").strip()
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
        if not keep_invalid:
            filters["start"] = filters["end"] = ""
        error = "Choose valid publication dates with the start on or before the end."
    return filters, error


def _performance_rows(db, conditions, params, *, benchmark=False):
    """Aggregate the same activity and sentiment measures for reports and benchmarks."""
    extra = ""
    if benchmark:
        comment_text = f"sm.record_type = 'comment' AND {SENTIMENT_CONTENT_MATCH_SQL}"
        complete_post = "sm.record_type = 'post' AND sm.likes IS NOT NULL AND sm.shares IS NOT NULL"
        comment_counts = ", ".join(
            f"COUNT(CASE WHEN {comment_text} AND LOWER(TRIM(sa.sentiment)) = '{label}' THEN 1 END) AS comment_{label}"
            for label in SENTIMENT_ORDER
        )
        extra = f""", {comment_counts},
               COUNT(CASE WHEN {complete_post} THEN 1 END) AS measured_posts,
               CAST(TOTAL(CASE WHEN {complete_post} THEN sm.likes + sm.shares END) AS INTEGER) AS post_interactions"""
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
               {extra}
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
    if filters.get("start") or filters.get("end"):
        day = "SUBSTR(sm.published_at, 1, 10)"
        conditions.append(f"DATE({day}, '+0 days') = {day}")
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
    rows = _dashboard_records(db, conditions, params)
    if not rows:
        return {}, ""

    previous_posts, _ = _dashboard_unique_posts(rows)
    previous_comments = [row for row in rows if row["record_type"] == "comment"]
    previous_sentiments = Counter(row["sentiment"] for row in previous_comments if row["sentiment"] in SENTIMENT_LABELS)
    previous = {
        "posts": len(previous_posts),
        "comments": len(previous_comments),
        "analysed_comments": sum(previous_sentiments.values()),
    }
    changes = {}
    for key, value in previous.items():
        if not (value or current[key]):
            continue
        change = ((current[key] - value) / value * 100) if value else current[key]
        changes[key] = {
            "value": change,
            "label": f"{change:+.1f}%" if value else f"{change:+,} records",
        }
    previous_total = sum(previous_sentiments.values())
    current_total = sum(sentiments.values())
    if current_total and previous_total and not filters["sentiment"]:
        change = (sentiments["positive"] / current_total - previous_sentiments["positive"] / previous_total) * 100
        changes["positive_share"] = {"value": change, "label": f"{change:+.1f} pp", "unit": "percentage points"}
    return changes, f"{prior_start.isoformat()} to {prior_end.isoformat()}"


DASHBOARD_TREND_RANGES = (
    ("1d", "1D", 1), ("7d", "7D", 7), ("1m", "1M", 30), ("3m", "3M", 90), ("6m", "6M", 180), ("1y", "1Y", 365),
)


def _dashboard_sentiment_trend(db, user_id, filters, today, filter_start, filter_end, args):
    """Return daily analysed comment counts and a same-length baseline."""
    days_by_range = {key: days for key, _, days in DASHBOARD_TREND_RANGES}
    selected = args.get("sentiment_range")
    error = ""
    if selected == "custom":
        start_text = args.get("sentiment_start", "").strip()
        end_text = args.get("sentiment_end", "").strip()
        try:
            start, end = _dashboard_day(start_text), _dashboard_day(end_text)
            if start > end:
                raise ValueError("Reversed range")
        except ValueError:
            error = "Choose valid publication dates with the start on or before the end."
    elif selected not in days_by_range and filter_start and filter_end:
        start, end = filter_start, filter_end
        selected = {"today": "1d", "7": "7d", "30": "1m", "90": "3m"}.get(filters["range"], "custom")
    else:
        selected = selected if selected in days_by_range else "1m"
        end = today
        start = end - timedelta(days=days_by_range[selected] - 1)

    if error:
        return {"range": selected, "start": start_text, "end": end_text, "error": error}

    start = max(start, filter_start) if filter_start else start
    end = min(end, filter_end) if filter_end else end
    if start > end:
        return {"range": selected, "start": filter_start.isoformat() if filter_start else "",
                "end": filter_end.isoformat() if filter_end else "",
                "error": "This chart range does not overlap the dashboard publication dates."}

    length = (end - start).days + 1
    prior_start = start - timedelta(days=length) if start.toordinal() > length else None
    prior_end = start - timedelta(days=1) if prior_start else None
    start_text, end_text = start.isoformat(), end.isoformat()
    conditions, params = _dashboard_scope(user_id, {
        **filters, "start": (prior_start or start).isoformat(), "end": end_text,
    })
    day = "SUBSTR(sm.published_at, 1, 10)"
    label = "LOWER(TRIM(sa.sentiment))"
    rows = db.execute(
        f"""
        SELECT {day} AS day, {label} AS label, COUNT(*) AS count
        FROM social_media_data AS sm
        JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
        WHERE {' AND '.join(conditions)}
          AND sm.record_type = 'comment' AND {SENTIMENT_CONTENT_MATCH_SQL}
          AND {label} IN ('positive', 'negative', 'neutral')
          AND DATE({day}, '+0 days') = {day}
        GROUP BY {day}, {label}
        ORDER BY {day}
        """,
        params,
    )
    daily = {}
    previous = 0
    for row in rows:
        if row["day"] < start_text:
            previous += row["count"]
        else:
            counts = daily.setdefault(row["day"], dict.fromkeys(SENTIMENT_ORDER, 0))
            counts[row["label"]] = row["count"]

    total = sum(sum(counts.values()) for counts in daily.values())
    return {
        "range": selected, "start": start_text, "end": end_text, "error": "",
        "days": [{"date": day, **counts} for day, counts in daily.items()],
        "total": total, "previous": previous,
        "prior_start": prior_start.isoformat() if prior_start else "",
        "prior_end": prior_end.isoformat() if prior_end else "",
        "change": (total - previous) * 100 / previous if previous else None,
    }


FEEDBACK_THEMES = {
    "Service": re.compile(r"\b(service|staff|wait(?:ing|ed)?|slow|friendly|pelayan|layanan|lambat|mesra|cepat)\b", re.I),
    "Food and drinks": re.compile(r"\b(food|drink[s]?|taste|tasty|delicious|makanan|minuman|sedap|rasa|kopi)\b", re.I),
    "Pricing": re.compile(r"\b(price[s]?|cost|expensive|cheap|value|harga|mahal|murah|berbaloi)\b", re.I),
    "Dining experience": re.compile(r"\b(atmosphere|ambien[ct]e|clean|crowded|parking|comfortable|suasana|bersih|selesa|sesak)\b", re.I),
}


def _matching_feedback_themes(text, patterns):
    from sentiment_languages import topic_text
    normalized=topic_text(text)
    return (name for name, pattern in patterns.items() if pattern.search(normalized))


def _dashboard_comment_themes(records):
    themes = {name: {"label": name, "count": 0, "main_negative": 0,
                     "positive": 0, "neutral": 0, "negative": 0} for name in FEEDBACK_THEMES}
    for row in records:
        if row["record_type"] != "comment" or not row["comment_text"]:
            continue
        for name in _matching_feedback_themes(row["comment_text"], FEEDBACK_THEMES):
            theme = themes[name]
            theme["count"] += 1
            if row["sentiment"] in SENTIMENT_LABELS:
                theme[row["sentiment"]] += 1
            if row["business_name"] == current_main_business() and row["sentiment"] == "negative":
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


def _dashboard_records(db, conditions, params):
    # sentiment_analysis has a UNIQUE social_media_data_id, so this left join
    # returns at most one row per social_media_data record.
    return db.execute(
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
            sm.comment_count,
            sm.published_at,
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


def _dashboard_post_aliases(row):
    scope = (row["platform"], (row["business_name"] or "").casefold())
    identifiers = (row["post_id"], row["external_id"]) if row["record_type"] == "post" else (row["post_id"],)
    aliases = {(*scope, "id", value.strip()) for value in identifiers if value and value.strip()}
    url = _social_post_key(row["post_url"])
    if url:
        aliases.add((*scope, "url", url))
    return aliases


def _dashboard_unique_posts(records):
    """Collapse snapshots of the same post without adding their counters together."""
    posts, aliases_by_group, groups_by_alias = {}, {}, {}
    for row in records:
        if row["record_type"] != "post":
            continue
        aliases = _dashboard_post_aliases(row)
        matches = {groups_by_alias[key] for key in aliases if key in groups_by_alias}
        group = min(matches, default=row["id"])
        snapshots = [row]
        for match in matches:
            snapshots.append(posts.pop(match))
            aliases.update(aliases_by_group.pop(match))
        posts[group] = max(snapshots, key=lambda item: (
            sum(item[field] is not None for field in ("likes", "shares", "comment_count", "views")),
            item["recorded_order"], item["id"],
        ))
        aliases_by_group[group] = aliases
        groups_by_alias.update(dict.fromkeys(aliases, group))
    return posts, groups_by_alias


def _dashboard_post_metrics(records, businesses):
    posts, groups = _dashboard_unique_posts(records)
    linked = Counter()
    comments = [row for row in records if row["record_type"] == "comment"]
    for row in comments:
        matches = {groups[key] for key in _dashboard_post_aliases(row) if key in groups}
        if len(matches) == 1:
            linked[next(iter(matches))] += 1

    extra_comments = len(comments)
    comments_incomplete = False
    metrics = ("likes", "shares", "comments")
    engagement_days = {}
    ranking = []
    platform_totals = defaultdict(Counter)
    platform_counts = defaultdict(Counter)
    comparison = {}
    for group, row in posts.items():
        platform, business = row["platform"], row["business_name"] or ""
        recorded_comments = row["comment_count"]
        extra_comments -= linked[group]
        comments_incomplete |= recorded_comments is None
        values = {
            "likes": row["likes"], "shares": row["shares"], "views": row["views"],
            "comments": recorded_comments if recorded_comments is not None else linked[group] or None,
        }
        platform_totals[platform]["posts"] += 1
        for key, value in values.items():
            if value is not None:
                platform_totals[platform][key] += value
                platform_counts[platform][key] += 1

        benchmark = comparison.setdefault((business, platform), {
            "business_name": business, "platform": platform,
            "total_posts": 0, "measured_posts": 0, "post_interactions": 0,
        })
        benchmark["total_posts"] += 1
        has_pair = values["likes"] is not None and values["shares"] is not None
        if has_pair:
            benchmark["measured_posts"] += 1
            benchmark["post_interactions"] += values["likes"] + values["shares"]

        publication_day = _sentiment_publication_day(row["published_at"])
        if not publication_day:
            continue
        day = publication_day.isoformat()
        activity = engagement_days.setdefault(day, {"date": day, "posts": 0, "coverage": Counter(),
                                                    **dict.fromkeys((*metrics, "interactions"))})
        activity["posts"] += 1
        known = [values[key] for key in metrics if values[key] is not None]
        if known:
            activity["interactions"] = (activity["interactions"] or 0) + sum(known)
            activity["coverage"]["interactions"] += 1
        for key in metrics:
            if values[key] is not None:
                activity[key] = (activity[key] or 0) + values[key]
                activity["coverage"][key] += 1

        if has_pair:
            ranking.append({
                "id": row["id"], "platform": PLATFORM_LABELS[platform], "business_name": business,
                "post_info": (row["post_caption"] or "").strip(), "date": publication_day.isoformat(),
                "recorded_comments": recorded_comments, **values,
            })

    # Use one ranking formula for the entire list.
    complete = [item for item in ranking if item["recorded_comments"] is not None]
    ranking_metrics = metrics if complete else metrics[:2]
    ranking = complete or ranking
    for item in ranking:
        item["engagement"] = sum(item[key] for key in ranking_metrics)
    totals = sum(sum(values[key] for key in metrics) for values in platform_totals.values())
    measured = bool(extra_comments or any(platform_counts[key][metric] for key in platform_counts for metric in metrics))
    partial = comments_incomplete or any(
        platform_counts[key][metric] < values["posts"]
        for key, values in platform_totals.items() for metric in ("likes", "shares")
    )
    return {
        "posts": len(posts), "comments": len(comments), "interactions": totals + extra_comments if measured else None,
        "partial": partial, "platform_totals": platform_totals, "platform_counts": platform_counts,
        "engagement_days": [engagement_days[day] for day in sorted(engagement_days)],
        "ranking_basis": "Likes, shares and recorded comments" if complete else "Recorded likes and shares",
        "ranked_posts": len(ranking),
        "top_content": sorted(ranking, key=lambda item: (item["engagement"], item["date"], item["id"]), reverse=True)[:5],
        "comparison": _comparable_post_engagement(list(comparison.values()), businesses),
    }


def _dashboard_findings(performance, sentiment, platforms, sentiment_filter):
    findings = []
    if performance["comparison"]:
        peer = max(performance["comparison"], key=lambda row: abs(row["other"] - row["main"]))
        gap = peer["other"] - peer["main"]
        direction = "higher" if gap > 0 else "lower"
        findings.append({
            "title": "Matched-platform averages" if not gap else "Largest comparable competitor gap",
            "value": f"{abs(gap):.1f} {direction} per post" if gap else "Equal averages",
            "detail": (f"{peer['label']} averaged {peer['other']:.1f} on {peer['other_sample']} posts. "
                       f"{current_main_business()} averaged {peer['main']:.1f} on {peer['main_sample']} posts. "
                       f"Recorded likes and shares on {peer['platforms']}."),
            "icon": "fa-code-compare",
        })
    if sentiment["total"] and not sentiment_filter:
        dominant = max(SENTIMENT_ORDER, key=lambda label: sentiment["counts"][label])
        count = sentiment["counts"][dominant]
        leaders = [label for label in SENTIMENT_ORDER if sentiment["counts"][label] == count]
        findings.append({
            "title": "Leading comment sentiment" if len(leaders) == 1 else "Comment sentiment tie",
            "value": " and ".join(label.title() for label in leaders),
            "detail": f"{count:,} of {sentiment['total']:,} analysed comments ({count / sentiment['total']:.1%}) per category."
                      if len(leaders) > 1 else f"{count:,} of {sentiment['total']:,} analysed comments ({count / sentiment['total']:.1%}).",
            "icon": "fa-comment-dots",
        })
    if performance["top_content"]:
        leader = performance["top_content"][0]
        findings.append({
            "title": "Top post on the selected metrics",
            "value": f"{leader['engagement']:,} recorded interactions",
            "detail": (f"{leader['platform']} · {leader['date']}. "
                       f"Ranked among {performance['ranked_posts']:,} eligible posts by {performance['ranking_basis'].lower()}."),
            "icon": "fa-arrow-trend-up",
        })
    fully_measured = [row for row in platforms if row["posts"] and row["coverage"].get("likes") == row["posts"]]
    if len(findings) < 3 and len(fully_measured) > 1:
        best = max(row["likes"] / row["posts"] for row in fully_measured)
        leaders = [row for row in fully_measured if row["likes"] / row["posts"] == best]
        findings.append({
            "title": "Highest measured likes per post",
            "value": ", ".join(row["platform"] for row in leaders),
            "detail": f"{best:.1f} likes per post. " + " · ".join(f"{row['posts']:,} posts on {row['platform']}" for row in leaders),
            "icon": "fa-thumbs-up",
        })
    return findings


@app.route("/dashboard", methods=["GET", "POST"])
@login_required
def dashboard():
    db = get_db()
    user_id = session["user_id"]
    preferences = get_user_preferences(user_id)

    valid_ranges = {"today", "7", "30", "90", "month", "all", "custom"}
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

    zone_name = request.args.get("tz", "").strip()[:80]
    try:
        today = datetime.now(ZoneInfo(zone_name)).date() if zone_name else datetime.now().date()
    except (ValueError, ZoneInfoNotFoundError):
        zone_name = ""
        today = datetime.now().date()
    filter_start = filter_end = None
    date_error = ""
    if selected_range in {"today", "7", "30", "90", "month"}:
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
    selected_business = _canonical_business_name(request.args.get("business", preferences["default_business"]))
    selected_business = next((name for name in business_options
                              if name.casefold() == selected_business.casefold()), "")

    selected_sentiment = request.args.get("sentiment", preferences["default_sentiment"]).strip().lower()
    if selected_sentiment not in {
        "", "positive", "negative", "neutral", "unanalysed"
    }:
        selected_sentiment = ""

    dashboard_filters = {
        "range": selected_range, "start": selected_start, "end": selected_end,
        "platform": selected_platform, "business": selected_business,
        "sentiment": selected_sentiment, "tz": zone_name,
    }
    sentiment_trend = _dashboard_sentiment_trend(
        db, user_id, dashboard_filters, today, filter_start, filter_end, request.args,
    )
    conditions, params = _dashboard_scope(user_id, dashboard_filters)

    records = _dashboard_records(db, conditions, params)

    business_lookup = {name.casefold(): name for name in business_options}
    sources = {"manual": "Manual entry", "csv_import": "CSV import", "apify": "Automatic collection",
               "official_api": "Automatic collection"}
    source_counts = Counter(sources.get((row["source_type"] or "").strip().lower(), "Other saved records") for row in records)
    newest_record = max((row for row in records if row["recorded_at"]),
                        key=lambda row: (row["recorded_order"], row["id"]), default=None)
    saved_by_platform = Counter(row["platform"] for row in records if row["record_type"] == "comment")
    classified_comments = [row for row in records if row["record_type"] == "comment" and row["sentiment"] in SENTIMENT_LABELS]
    sentiment_counts = dict.fromkeys(SENTIMENT_ORDER, 0)
    sentiment_by_platform = defaultdict(Counter)
    sentiment_by_business = defaultdict(Counter)
    for row in classified_comments:
        sentiment_counts[row["sentiment"]] += 1
        sentiment_by_platform[row["platform"]][row["sentiment"]] += 1
        business = row["business_name"] or ""
        sentiment_by_business[business_lookup.get(business.casefold(), business)][row["sentiment"]] += 1
    summary = _sentiment_breakdown(sentiment_counts)

    performance = _dashboard_post_metrics(records, business_options)
    platform_order = [selected_platform] if selected_platform else SOCIAL_PLATFORM_ORDER
    platform_performance, coverage, platform_sentiment = [], [], []
    for platform in platform_order:
        values = performance["platform_totals"][platform]
        available = performance["platform_counts"][platform]
        metrics = ("likes", "shares", "views", "comments")
        platform_performance.append({
            "key": platform, "platform": PLATFORM_LABELS[platform], "posts": values["posts"],
            "has_records": bool(values["posts"] or saved_by_platform[platform]),
            "saved_comments": saved_by_platform[platform], "coverage": dict(available),
            **{metric: values[metric] if available[metric] else None for metric in metrics},
            **{f"{metric}_available": bool(available[metric]) for metric in metrics},
        })
        coverage.append({"label": PLATFORM_LABELS[platform], "key": platform,
                         "posts": values["posts"], "comments": saved_by_platform[platform]})
        platform_sentiment.append({"label": PLATFORM_LABELS[platform], **_sentiment_breakdown(sentiment_by_platform[platform])})

    competitor_comparison = [
        {"business": business, "label": business_label(business), **_sentiment_breakdown(sentiment_by_business[business])}
        for business in business_options if sentiment_by_business[business]
    ]
    competitor_count = len({name for row in records if (name := row["business_name"]) and name != current_main_business()})
    changes, prior_period = _dashboard_period_changes(
        db, user_id, dashboard_filters, {**performance, "analysed_comments": summary["total"]},
        sentiment_counts, filter_start, filter_end,
    )
    themes = _dashboard_comment_themes(records)
    dashboard_insights = _dashboard_findings(performance, summary, platform_performance, selected_sentiment)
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
                "filters": dashboard_filters, "posts": performance["posts"], "comments": performance["comments"],
                "sentiment": sentiment_counts, "platforms": platform_performance,
                "businesses": competitor_comparison, "post_comparison": performance["comparison"], "feedback_themes": themes,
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
        total_posts_collected=performance["posts"],
        total_comments=performance["comments"],
        total_interactions=performance["interactions"],
        interactions_partial=performance["partial"],
        total_records=len(records),
        total_competitors=competitor_count,
        dashboard_sources=sorted(source_counts.items(), key=lambda entry: (-entry[1], entry[0])),
        sentiment_counts=sentiment_counts,
        sentiment_percentages=summary["percentages"],
        sentiment_total=summary["total"],
        sentiment_trend=sentiment_trend,
        sentiment_trend_ranges=DASHBOARD_TREND_RANGES,
        engagement_days=performance["engagement_days"],
        platform_performance=platform_performance,
        top_content=performance["top_content"],
        ranked_posts=performance["ranked_posts"],
        ranking_basis=performance["ranking_basis"],
        performance_comparison=performance["comparison"],
        competitor_comparison=competitor_comparison,
        has_competitor_sentiment=any(item["business"] != current_main_business() for item in competitor_comparison),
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
        main_business=current_main_business(),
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
    inherited = {"platform": "platform", "published_from": "start", "published_to": "end"} if competitors else {}
    def argument(name, default=""):
        return request.args.get(prefix + name, request.args.get(inherited.get(name, ""), default))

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
        params.append(current_main_business())
        if error:
            conditions.append("0")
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
    if competitors and (filters["published_from"] or filters["published_to"]):
        day = "SUBSTR(sm.published_at, 1, 10)"
        conditions.append(f"DATE({day}, '+0 days') = {day}")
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
    if (row["normalized_business_name"] != current_main_business()) != competitors:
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
    business = current_main_business()
    if competitors:
        business = next((name for name in _workspace_businesses(db, user_id)
                         if name != current_main_business() and name.casefold() == requested_business.casefold()), None)
        if not business:
            raise ValueError("Choose a registered competitor.")
    elif requested_business and requested_business != current_main_business():
        raise ValueError(f"Data Collection only accepts records for {current_main_business()}.")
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
            else ("Competitor" if competitors else "Main Business")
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
        _invalidate_saved_text_analysis(db, user_id, record_id)
    if record_type != previous["record_type"]:
        # Record IDs survive type changes; post-only metadata must not follow them.
        db.execute("UPDATE social_media_data SET post_type=NULL,comment_count=NULL WHERE id=? AND user_id=?", (record_id,user_id))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_post_formats'").fetchone():
            db.execute("DELETE FROM strategy_post_formats WHERE record_id=? AND user_id=?", (record_id,user_id))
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

    businesses = [name for name in _workspace_businesses(db, user_id) if name != current_main_business()] if competitors else []
    editable = _owned_social_record(db, user_id, record_id, competitors=competitors) if record_id is not None else None
    if record_id is not None and editable is None:
        flash("This record could not be found.", "error")
        return redirect(url_for(endpoint, **benchmark_args, _anchor="collection-feedback"))

    selected = current_main_business()
    if competitors:
        requested = _canonical_business_name(request.args.get("record_business", benchmark_args.get("business", "")))
        selected = next((name for name in businesses if name.casefold() == requested.casefold()), "")
    filters, conditions, params, filter_error = _collection_scope(
        user_id, competitors=competitors, fixed_business=selected,
    )
    filter_args = {**benchmark_args, **{
        prefix + key: value for key, value in filters.items()
        if (competitors or key != "business") and (value or (competitors and prefix + key in request.args))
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
            expected = _canonical_business_name(request.form.get("upload_business")) if competitors else current_main_business()
            uploaded_file = request.files.get("data_file") or request.files.get("csv_file")
            if request.form.get("dataset_group", group) != group:
                flash("Use the upload form for this business scope.", "error")
            elif not uploaded_file or not uploaded_file.filename:
                flash("Choose a CSV file to import.", "error")
            elif Path(uploaded_file.filename).suffix.lower() != ".csv":
                flash("Only CSV files are supported.", "error")
            else:
                run_id=_import_collection_file(db, user_id, uploaded_file, group, expected)
                return redirect(url_for(endpoint,**mutation_args,import_run=run_id,_anchor='import-result'))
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

    overview = {}
    if not competitors:
        overview = _main_collection_overview(db, user_id)
    receipt=None
    if request.args.get('import_run'):
        run_id=request.args.get('import_run',type=int)
        if run_id is None:abort(400)
        from workspace_improvements import import_result
        receipt=import_result(db,user_id,run_id,'competitors' if competitors else 'main')

    return {
        "manage_competitors": competitors, "collection_endpoint": endpoint, "record_prefix": prefix,
        "collection_analytics_args": benchmark_args, "collection_businesses": businesses,
        "collection_record_args": {key: value for key, value in mutation_args.items() if key.startswith("record_")},
        "collection_business": selected, "main_business": current_main_business(), "platform_labels": PLATFORM_LABELS,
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
        "collection_overview": overview,
        "import_result":receipt,
    }


def _main_collection_overview(db, user_id):
    coverage_where = ["sm.user_id = ?", SOCIAL_PLATFORM_SQL, f"LOWER({SOCIAL_BUSINESS_SQL}) = LOWER(?)"]
    coverage_params = [user_id, current_main_business()]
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

    by_platform = {
        row["platform"]: {"posts": row["posts"], "comments": row["comments"]}
        for row in db.execute(
            f"""SELECT LOWER(TRIM(sm.platform)) AS platform,
                        COUNT(CASE WHEN sm.record_type = 'post' THEN 1 END) AS posts,
                        COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS comments
                 FROM social_media_data sm WHERE {" AND ".join(coverage_where)} GROUP BY 1""",
            coverage_params,
        )
    }
    return dict(overview) | {
        "last_saved": last_saved[0] if last_saved else None,
        "by_platform": [by_platform.get(key) for key in SOCIAL_PLATFORM_ORDER],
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
                 if (competitors or key != "business") and (value or (competitors and prefix + key in request.args))})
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


def _collection_export_rows(db, conditions, params):
    return db.execute(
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


@app.route("/data-collection/export")
@login_required
def export_collected_comments():
    db = get_db()
    default_business = "" if request.args.get("scope") == "all" else current_main_business()
    _, conditions, params, error = _collection_scope(session["user_id"], default_business=default_business)
    if error:
        flash(error, "error")
        return redirect(url_for("data_collection", _anchor="saved-records"))

    rows = _collection_export_rows(db, conditions, params)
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


def _collection_workbook(rows):
    """Split a single, account-scoped query across two worksheets."""
    output = io.BytesIO()
    columns = [column[0] for column in rows.description]
    widths = {
        "business_name": 30, "account_name": 24, "post_caption": 48, "comment_text": 48,
        "account_url": 36, "post_url": 36, "external_id": 26, "post_id": 26, "comment_id": 26,
    }
    with xlsxwriter.Workbook(output, {"constant_memory": True}) as workbook:
        main = workbook.add_worksheet("Main Business")
        competitors = workbook.add_worksheet("Competitors")
        counts = {main: 0, competitors: 0}
        for sheet, color in ((main, "#5368C5"), (competitors, "#9950B5")):
            sheet.set_tab_color(color)
            sheet.freeze_panes(1, 2)
            sheet.set_row(0, 24)
            header = workbook.add_format({
                "bold": True, "font_color": "#FFFFFF", "bg_color": color, "valign": "vcenter",
            })
            sheet.write_row(0, 0, columns, header)
            for index, name in enumerate(columns):
                width = 28 if name.endswith("_at") else widths.get(name, max(14, len(name) + 5))
                sheet.set_column(index, index, width)

        for record in rows:
            sheet = main if record["business_name"] == current_main_business() else competitors
            counts[sheet] += 1
            if counts[sheet] >= sheet.xls_rowmax:
                raise ValueError(f"{sheet.name} exceeds the Excel worksheet row limit.")
            for index, value in enumerate(record):
                if value is None:
                    continue
                # Keep IDs, URLs and user-entered text literal, including leading '='.
                if isinstance(value, str):
                    sheet.write_string(counts[sheet], index, value)
                else:
                    sheet.write_number(counts[sheet], index, value)

        for sheet, count in counts.items():
            sheet.autofilter(0, 0, count, len(columns) - 1)
    output.seek(0)
    return output


@app.get("/data-collection/master.xlsx")
@login_required
def download_collection_workbook():
    rows = _collection_export_rows(
        get_db(), f"sm.user_id = ? AND {SOCIAL_PLATFORM_SQL}", [session["user_id"]]
    )
    try:
        workbook = _collection_workbook(rows)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("data_collection", _anchor="collection-feedback"))
    response = send_file(
        workbook, as_attachment=True, download_name="socialbench_master.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/data-collection/master.csv")
@login_required
def download_master_dataset():
    """Download the signed-in user's view of the shared master dataset."""

    db = get_db()
    rows = [
        row for row in _master_csv_rows_from_db(db, user_id=session["user_id"])
        if (row["business_name"] or "").strip().casefold() == current_main_business().casefold()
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

    expected = _canonical_business_name(request.form.get("upload_business")) if competitors else current_main_business()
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

SENTIMENT_ORDER = ("positive", "negative", "neutral")
SENTIMENT_FILTER_FIELDS = ("business", "platform", "start", "end", "sentiment", "status", "kind", "period")
SENTIMENT_MIN_COMPARISON = 5
SENTIMENT_THEME_PATTERNS = {
    "Food quality": re.compile(
        r"\b(food|drinks?|taste|tasty|delicious|makanan|minuman|sedap|sedak|rasa|kopi)\b", re.I
    ),
    "Service quality": re.compile(r"\b(service|servis|staff|pelayan|layanan|friendly|mesra)\b", re.I),
    "Price and value": FEEDBACK_THEMES["Pricing"],
    "Dining experience": FEEDBACK_THEMES["Dining experience"],
    "Product satisfaction": re.compile(
        r"\b(satisfied|disappointed|(?:tak )?puas hati|kecewa|recommend|recommended|order again)\b", re.I
    ),
    "Delivery or waiting time": re.compile(
        r"\b(delivery|penghantaran|wait(?:ed|ing)?|queue|antre|beratur|lambat|menunggu|tunggu|slow)\b", re.I
    ),
}
FEEDBACK_PRIVATE_TEXT = (
    (re.compile(r"(?i)(?:https?://|www\.)\S+"), "[link hidden]"),
    (re.compile(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b"), "[email hidden]"),
    (re.compile(r"(?<!\w)@\w[\w.-]*"), "[handle hidden]"),
    (re.compile(r"(?<!\w)\+?\d(?:[ ()-]*\d){6,}(?!\w)"), "[number hidden]"),
)


def _sentiment_publication_day(value):
    try:
        return _dashboard_day((value or "")[:10])
    except ValueError:
        return None


def _sentiment_period_start(day, period):
    if period == "week":
        return day - timedelta(days=day.weekday())
    if period == "month":
        return day.replace(day=1)
    return day


def _sentiment_default_period(rows):
    dates = [day for row in rows if (day := _sentiment_publication_day(row["published_at"]))]
    span = (max(dates) - min(dates)).days if dates else 0
    return "month" if span > 84 else "week" if span > 24 else "day"


def _sentiment_timeline(rows, period="day"):
    counts = defaultdict(lambda: dict.fromkeys(SENTIMENT_ORDER, 0))
    for row in rows:
        if row["sentiment"] in SENTIMENT_LABELS:
            day = _sentiment_publication_day(row["published_at"])
            if day is not None:
                counts[_sentiment_period_start(day, period).isoformat()][row["sentiment"]] += 1
    return [{"date": day, **counts[day]} for day in sorted(counts)]


def _sentiment_filters(values, businesses):
    filters = {name: values.get(name, "").strip() for name in SENTIMENT_FILTER_FIELDS}
    requested = _canonical_business_name(filters["business"])
    filters["business"] = next((name for name in businesses if name.casefold() == requested.casefold()), "")
    filters["kind"] = "post" if filters["kind"] == "post" else "comment"
    allowed_platforms = SOCIAL_PLATFORMS | ({"website"} if filters["kind"] == "post" else set())
    for key, allowed, fallback in (
        ("platform", allowed_platforms, ""), ("sentiment", SENTIMENT_LABELS, ""),
        ("status", {"analysed", "pending"}, ""), ("period", {"day", "week", "month"}, ""),
    ):
        filters[key] = filters[key].lower()
        if filters[key] not in allowed:
            filters[key] = fallback
    error = None
    try:
        for key in ("start", "end"):
            if filters[key]:
                _dashboard_day(filters[key])
        if filters["start"] and filters["end"] and filters["start"] > filters["end"]:
            raise ValueError("Reversed date range")
    except ValueError:
        error = "Choose valid publication dates with the start on or before the end."
    return filters, error


def _sentiment_scope_rows(db, user_id, filters):
    conditions, params = _publication_scope(user_id, filters, include_website=True)
    if filters["kind"] == "post" and not filters["platform"]:
        conditions[1] = f"({SOCIAL_PLATFORM_SQL} OR LOWER(TRIM(sm.platform)) = 'website')"
    conditions.extend((SENTIMENT_CONTENT_MATCH_SQL, "sm.record_type = ?"))
    params.append(filters["kind"])
    if filters["start"] or filters["end"]:
        day = "SUBSTR(sm.published_at, 1, 10)"
        conditions.append(f"DATE({day}, '+0 days') = {day}")
    _add_sentiment_filter(conditions, params, filters["sentiment"])
    if filters["status"] == "pending":
        _add_sentiment_filter(conditions, params, "unanalysed")
    elif filters["status"] == "analysed":
        conditions.append("LOWER(TRIM(sa.sentiment)) IN ('positive', 'negative', 'neutral')")
    return db.execute(
        f"""
        SELECT sm.id, LOWER(TRIM(sm.platform)) AS platform,
               {SOCIAL_BUSINESS_SQL} AS business_name, {SENTIMENT_TEXT_SQL} AS text,
               sm.published_at,
               CASE WHEN LOWER(TRIM(sa.sentiment)) IN ('positive', 'negative', 'neutral')
                    THEN LOWER(TRIM(sa.sentiment)) END AS sentiment,
               CASE WHEN LOWER(TRIM(sa.sentiment)) = ml.sentiment AND COALESCE(ln.method,'')<>'saved_label' AND NOT EXISTS (
                   SELECT 1 FROM sentiment_reviews sr WHERE sr.record_id=sm.id AND sr.user_id=sm.user_id
                   AND sr.active=1 AND sr.reviewed_text=sm.comment_text
               ) THEN ml.confidence END AS confidence,
               ln.method AS analysis_method, ln.language AS language_hint,
               (ml.id IS NOT NULL AND COALESCE(ln.method,'')<>'saved_label') AS has_model_prediction,
               ln.mixed AS mixed_opinion, ln.needs_review AS needs_review,
               ln.reasons_json AS review_reasons,
               EXISTS(SELECT 1 FROM sentiment_reviews sr WHERE sr.record_id=sm.id
                   AND sr.user_id=sm.user_id AND sr.active=1 AND sm.record_type='comment'
                   AND sr.reviewed_text=sm.comment_text) AS human_reviewed
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
        LEFT JOIN sentiment_predictions AS ml ON ml.social_media_data_id = sm.id
            AND ml.user_id = sm.user_id AND ml.model_name = 'existing_ml'
        LEFT JOIN sentiment_language_notes ln ON ln.record_id=sm.id AND ln.user_id=sm.user_id
            AND ln.source_kind=sm.record_type AND ln.source_text={SENTIMENT_TEXT_SQL}
        WHERE {' AND '.join(conditions)}
        ORDER BY SUBSTR(sm.published_at, 1, 10) DESC, sm.id DESC
        """,
        params,
    ).fetchall()


def _sentiment_breakdown(counter):
    counts = {key: counter.get(key, 0) for key in SENTIMENT_ORDER}
    total = sum(counts.values())
    return {
        "counts": counts,
        "total": total,
        "percentages": {key: round(100 * count / total, 1) if total else 0.0
                        for key, count in counts.items()},
    }


def _sentiment_comment_patterns(rows):
    lengths = []
    cells = defaultdict(Counter)
    malaysia_time = timezone(timedelta(hours=8))
    for row in rows:
        if row["sentiment"] not in SENTIMENT_LABELS:
            continue
        lengths.append(len(row["text"].strip()))
        timestamp = row["published_at"] or ""
        if len(timestamp) <= 10:
            continue
        try:
            published = datetime.fromisoformat(timestamp)
        except ValueError:
            continue
        if published.utcoffset() is None:
            continue
        local = published.astimezone(malaysia_time)
        cells[local.weekday(), local.hour // 4][row["sentiment"]] += 1

    if not lengths:
        return {"histogram": [], "timestamped": 0, "heatmap": []}

    bin_width = max(10, math.ceil(max(lengths) / 120) * 10)
    frequencies = Counter((length - 1) // bin_width for length in lengths)
    histogram = [
        {"label": f"{index * bin_width + 1}–{(index + 1) * bin_width}", "count": frequencies[index]}
        for index in range(max(frequencies) + 1)
    ]
    timestamped = sum(counter.total() for counter in cells.values())
    heatmap = []
    if timestamped >= 20 and timestamped * 4 >= len(lengths):
        for day, name in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            bands = []
            for band in range(6):
                cell = _sentiment_breakdown(cells[day, band])
                counts, sample = cell["counts"], cell["total"]
                balance = (counts["positive"] - counts["negative"]) / sample if sample >= 5 else None
                bands.append({**cell, "balance": balance})
            heatmap.append({"day": name, "bands": bands})
    return {"histogram": histogram, "timestamped": timestamped, "heatmap": heatmap}


def _sentiment_feedback(rows, filters):
    themes = {
        label: {"label": label, "ids": set(), "positive": 0, "negative": 0, "neutral": 0,
                "main_negative": 0}
        for label in SENTIMENT_THEME_PATTERNS
    }
    feedback = []
    for row in rows:
        safe_text = row["text"]
        for pattern, replacement in FEEDBACK_PRIVATE_TEXT:
            safe_text = pattern.sub(replacement, safe_text)
        from sentiment_languages import language_hint, assess
        item=dict(row)
        item['language_hint']=item.get('language_hint') or language_hint(row['text'])
        if item.get('human_reviewed'):
            item.update(analysis_method='human_review',needs_review=False,review_reasons=[])
        elif item.get('review_reasons'):
            item['review_reasons']=json.loads(item['review_reasons'])
        else:
            assessment=assess(row['text'],row['sentiment'],item.get('confidence'))
            item['review_reasons']=assessment['reasons']
            item['needs_review']=assessment['needs_review']
        if not item.get('analysis_method'):
            item['analysis_method']='local_ml' if item.get('has_model_prediction') else 'saved_label' if row['sentiment'] else 'pending'
        if item['analysis_method']=='saved_label':
            item['needs_review']=True
            item['review_reasons'].append('Imported or saved label; not independently verified by this analysis.')
        feedback.append({**item, "text": safe_text, "day": _sentiment_publication_day(row["published_at"])})
        if filters["kind"] != "comment" or row["sentiment"] is None:
            continue
        for label in _matching_feedback_themes(safe_text, SENTIMENT_THEME_PATTERNS):
            theme = themes[label]
            theme["ids"].add(row["id"])
            theme[row["sentiment"]] += 1
            if row["business_name"] == current_main_business() and row["sentiment"] == "negative":
                theme["main_negative"] += 1
    recurring = [{**theme, "count": len(theme["ids"])} for theme in themes.values() if len(theme["ids"]) >= 2]
    return feedback, sorted(recurring, key=lambda theme: (-theme["count"], theme["label"]))


def _sentiment_insights(summary, platforms, businesses, timeline, themes, filters):
    total = summary["total"]
    item = "comments" if filters["kind"] == "comment" else "captions"
    if not total:
        return [{"title": "Overall sentiment", "text": "There are no analysed items in this view."}]
    counts = summary["counts"]
    percentages = summary["percentages"]
    findings = [{
        "title": "Overall sentiment",
        "text": f"Of {total:,} analysed {item}, " + ", ".join(
            f"{counts[key]:,} ({percentages[key]:.1f}%) were {key}" for key in SENTIMENT_ORDER
        ) + ("." if total >= SENTIMENT_MIN_COMPARISON else ". This is a small sample."),
    }]
    if filters["kind"] == "comment":
        for key, title in (("positive", "Positive feedback"), ("negative", "Recurring complaints")):
            matching = sorted((theme for theme in themes if theme[key] >= 2),
                              key=lambda theme: (-theme[key], theme["label"]))
            detail = ", ".join(f"{theme['label'].lower()} ({theme[key]:,} comments)" for theme in matching[:3])
            findings.append({"title": title, "text": ("Topics mentioned in " + key + " comments include " + detail + ".")
                             if matching else f"Too few {key} comments mention the same topic in this view."})

    def comparison(group, empty_message, *, main_business=False):
        eligible = [row for row in group if row["total"] >= SENTIMENT_MIN_COMPARISON]
        if filters["sentiment"]:
            return "Clear the sentiment filter to compare sentiment shares."
        if len(eligible) < 2 or (main_business and not any(row.get("is_main") for row in eligible)):
            return empty_message
        if main_business:
            eligible.sort(key=lambda row: (not row["is_main"], -row["total"], row["label"]))
        else:
            eligible.sort(key=lambda row: (-row["total"], row["label"]))
        return "Positive share among analysed " + item + " was " + ", ".join(
            f"{row['percentages']['positive']:.1f}% for {row['label']} (n={row['total']:,})" for row in eligible[:3]
        ) + "."

    findings.extend((
        {"title": "Platform differences",
         "text": comparison(platforms, f"At least {SENTIMENT_MIN_COMPARISON} analysed {item} on each of two platforms are needed.")},
        {"title": "Business comparison",
         "text": comparison(
             [row for row in businesses if row["is_named"]],
             f"Compare all businesses with at least {SENTIMENT_MIN_COMPARISON} analysed {item} each for {current_main_business()} and a competitor.",
             main_business=True,
         )},
    ))
    change = f"At least {SENTIMENT_MIN_COMPARISON} dated, analysed {item} in each of two consecutive periods are needed."
    if filters["sentiment"]:
        change = "Clear the sentiment filter to compare changes in sentiment share."
    elif len(timeline) >= 2:
        earlier, later = timeline[-2:]
        days = [date.fromisoformat(row["date"]) for row in (earlier, later)]
        adjacent = (days[1] - days[0]).days <= {"day": 1, "week": 7, "month": 31}[filters["period"]]
        totals = [sum(row[key] for key in SENTIMENT_ORDER) for row in (earlier, later)]
        if adjacent and min(totals) >= SENTIMENT_MIN_COMPARISON:
            shares = [100 * row["positive"] / count for row, count in zip((earlier, later), totals)]
            change = (f"Positive share was {shares[0]:.1f}% in the period starting {earlier['date']} (n={totals[0]:,}) "
                      f"and {shares[1]:.1f}% in the period starting {later['date']} (n={totals[1]:,}).")
    findings.append({"title": "Change over time", "text": change})

    main = next((row for row in businesses if row["is_main"]), None)
    focus = max(themes, key=lambda theme: theme["main_negative"], default=None)
    recommendation = "There is insufficient evidence in this view for a business recommendation."
    if main and main["total"] >= 10 and focus and focus["main_negative"] >= 3 and not filters["sentiment"]:
        recommendation = (f"Review the {focus['main_negative']:,} negative comments that mention "
                          f"{focus['label'].lower()} out of {main['total']:,} analysed comments for "
                          f"{current_main_business()}. Check the supporting comments for repeated details before acting.")
    findings.append({"title": "Recommended follow-up", "text": recommendation})
    return findings


def _sentiment_provider(evidence):
    endpoint = os.environ.get("SOCIALBENCH_INSIGHTS_URL", "").strip()
    if not endpoint.startswith("https://") or evidence["summary"]["total"] < 10:
        if request.method == "POST":
            abort(400)
        return False, None, None
    if request.method == "POST":
        token = session.get("sentiment_action_token", "")
        if not token or not secrets.compare_digest(request.form.get("csrf_token", "").encode(), token.encode()):
            abort(400)
    digest = hashlib.sha256(json.dumps([endpoint, evidence], sort_keys=True).encode()).hexdigest()
    cached = session.get("sentiment_insights_cache", {})
    now = datetime.now(timezone.utc).timestamp()
    if cached.get("digest") == digest and now - cached["at"] < 900:
        return True, cached["text"], None
    if request.method == "POST":
        try:
            insight = _dashboard_insights_provider(endpoint, os.environ.get("SOCIALBENCH_INSIGHTS_KEY", ""), evidence)
            session["sentiment_insights_cache"] = {"digest": digest, "at": now, "text": insight}
            return True, insight, None
        except (OSError, ValueError):
            app.logger.warning("Sentiment insights provider request failed")
            return True, None, "The insights service could not respond. Local findings are available below."
    return True, None, None


@app.route("/sentiment-analysis", methods=["GET", "POST"])
@login_required
def sentiment_analysis():
    db = get_db()
    user_id = session["user_id"]
    businesses = _workspace_businesses(db, user_id, include_website=request.args.get("kind", "").strip() == "post")
    filters, filter_error = _sentiment_filters(request.args, businesses)
    if filter_error and request.method == "POST":
        abort(400)
    rows = [] if filter_error else _sentiment_scope_rows(db, user_id, filters)
    from workspace_improvements import EXCLUDED_SQL
    kind_available = db.execute(
        f"""SELECT 1 FROM social_media_data sm WHERE sm.user_id=?
            AND sm.record_type=? AND {SENTIMENT_CONTENT_MATCH_SQL}
            AND {EXCLUDED_SQL} LIMIT 1""", (user_id, filters["kind"]),
    ).fetchone() is not None
    summary = _sentiment_breakdown(Counter(row["sentiment"] for row in rows))
    pending = len(rows) - summary["total"]
    platform_keys = [filters["platform"]] if filters["platform"] else list(SOCIAL_PLATFORM_ORDER)
    if not filters["platform"] and any(row["platform"] == "website" for row in rows):
        platform_keys.append("website")
    platform_counts = defaultdict(Counter)
    business_counts = defaultdict(Counter)
    for row in rows:
        platform_counts[row["platform"]][row["sentiment"]] += 1
        business_counts[(row["business_name"] or "").casefold()][row["sentiment"]] += 1
    labels = {**PLATFORM_LABELS, "website": "Website"}
    platforms = [{"key": key, "label": labels[key], **_sentiment_breakdown(platform_counts[key])}
                 for key in platform_keys]
    business_rows = [filters["business"]] if filters["business"] else businesses
    comparison = [
        {"label": business_label(name), "is_main": name == current_main_business(), "is_named": True,
         **_sentiment_breakdown(business_counts[name.casefold()])} for name in business_rows
    ]
    if business_counts[""]:
        comparison.append({"label": "Unassigned business", "is_main": False, "is_named": False,
                           **_sentiment_breakdown(business_counts[""])})
    filters["period"] = filters["period"] or _sentiment_default_period(
        row for row in rows if row["sentiment"] in SENTIMENT_LABELS
    )
    timeline = _sentiment_timeline(rows, filters["period"])
    dated = sum(sum(point[key] for key in SENTIMENT_ORDER) for point in timeline)
    comment_patterns = _sentiment_comment_patterns(rows) if filters["kind"] == "comment" else None
    feedback, themes = _sentiment_feedback(rows, filters)
    query = request.args.get("q", "")[:200].strip()
    drill = {key: request.args.get(key, "").strip() for key in ("feedback_platform", "feedback_sentiment", "theme")}
    drill["feedback_platform"] = drill["feedback_platform"] if drill["feedback_platform"] in platform_keys else ""
    drill["feedback_sentiment"] = drill["feedback_sentiment"] if drill["feedback_sentiment"] in SENTIMENT_LABELS else ""
    theme = next((item for item in themes if item["label"] == drill["theme"]), None)
    drill["theme"] = theme["label"] if theme else ""
    matching_feedback = [
        row for row in feedback
        if (not drill["feedback_platform"] or row["platform"] == drill["feedback_platform"])
        and (not drill["feedback_sentiment"] or row["sentiment"] == drill["feedback_sentiment"])
        and (not theme or row["id"] in theme["ids"])
        and query.casefold() in row["text"].casefold()
    ]
    page_size = request.args.get("size", 10, type=int)
    page_size = page_size if page_size in (10, 25, 50) else 10
    pages = max(1, math.ceil(len(matching_feedback) / page_size))
    page = max(1, min(request.args.get("page", 1, type=int), pages))
    offset = (page - 1) * page_size
    if not session.get("sentiment_action_token"):
        session["sentiment_action_token"] = secrets.token_urlsafe(32)
    findings = _sentiment_insights(summary, platforms, comparison, timeline, themes, filters)
    evidence = {
        "filters": filters, "summary": summary, "platforms": platforms, "businesses": comparison,
        "timeline": timeline[-12:], "undated_analysed": summary["total"] - dated,
        "themes": [{k: v for k, v in item.items() if k != "ids"} for item in themes],
        "findings": findings,
    }
    provider_ready, generated_insight, provider_error = _sentiment_provider(evidence)
    metrics = load_evaluation_metrics(BASE_DIR)
    return render_template(
        "dashboard.html", active_page="sentiment", page_title="Sentiment Analysis",
        sentiment_filters=filters, sentiment_filter_error=filter_error, sentiment_businesses=businesses,
        sentiment_kind_available=kind_available,
        main_business=current_main_business(), platform_labels=labels, platform_options=SOCIAL_PLATFORM_ORDER,
        sentiment_labels=SENTIMENT_ORDER, summary=summary, pending=pending,
        sentiment_timeline=timeline, undated=summary["total"] - dated, sentiment_comparison=comparison,
        comment_patterns=comment_patterns,
        platform_breakdowns=platforms, themes=themes, findings=findings,
        sentiment_model_metrics=metrics, model_names=MODEL_LABELS,
        provider_ready=provider_ready, generated_insight=generated_insight, provider_error=provider_error,
        sentiment_action_token=session["sentiment_action_token"],
        feedback_rows=matching_feedback[offset:offset + page_size], feedback_count=len(matching_feedback),
        feedback_drill=drill, feedback_query=query, feedback_page=page, feedback_size=page_size, feedback_pages=pages,
        feedback_offset=offset,
        language_review_count=sum(bool(row['needs_review']) for row in feedback),
        refreshable_count=sum(row['has_model_prediction'] and not row['human_reviewed'] for row in rows),
    )


@app.route("/sentiment-analysis/analyze", methods=["POST"])
@login_required
def analyze_sentiment():
    db = get_db()
    user_id = session["user_id"]
    token = session.get("sentiment_action_token", "")
    if not token or not secrets.compare_digest(request.form.get("csrf_token", "").encode(), token.encode()):
        abort(400)
    businesses = _workspace_businesses(db, user_id, include_website=request.form.get("kind", "").strip() == "post")
    filters, filter_error = _sentiment_filters(request.form, businesses)
    if filter_error:
        return redirect(url_for("sentiment_analysis", **filters))
    refreshing=request.form.get('refresh')=='1'
    if refreshing:
        # Lock before selecting eligible rows so a concurrent human review
        # cannot be overwritten between the selection and recalculation.
        db.execute('BEGIN IMMEDIATE')
    scope=_sentiment_scope_rows(db,user_id,filters)
    ids = [row["id"] for row in scope if not row['human_reviewed'] and
           (row["sentiment"] is None or refreshing and row['has_model_prediction'])]
    if refreshing and ids:
        db.executemany('DELETE FROM sentiment_analysis WHERE social_media_data_id=?',[(rid,) for rid in ids])
    analyzed, error = _analyse_comment_ids(db, user_id, ids) if ids else (0, None)
    if refreshing and db.in_transaction:db.rollback()
    synced, _ = refresh_master_dataset(db) if ids else (True, None)
    if error:
        flash((f'Updated {analyzed} text item(s). ' if analyzed else '')+error, "info" if analyzed else "error")
    elif analyzed:
        message = f"Sentiment analysis completed for {analyzed:,} text item(s)."
        if not synced:
            message += " The master CSV needs a refresh."
        flash(message, "success" if synced else "info")
    else:
        flash("No pending text items were found in this view.", "info")
    return redirect(url_for("sentiment_analysis", **filters))


BENCHMARK_METRICS = {
    "posts": "Posts", "comments": "Comments", "likes": "Likes", "shares": "Shares",
    "views": "Views", "interactions": "Total interactions",
}


def _benchmark_summary(rows):
    def total(key):
        return sum(row[key] for row in rows)

    records = total("total_records")
    coverage = {key: total(f"{key}_metric_count") for key in ("likes", "shares", "views")}
    values = {key: total(f"total_{key}") if records else None for key in ("posts", "comments")}
    values.update({key: total(f"total_{key}") if count else None for key, count in coverage.items()})
    values["interactions"] = (
        (values["likes"] or 0) + (values["shares"] or 0)
        if coverage["likes"] or coverage["shares"] else None
    )
    measured_posts = total("measured_posts")
    return {
        "records": records,
        "values": values,
        "coverage": coverage,
        "complete_interactions": bool(records and coverage["likes"] == coverage["shares"] == records),
        "average": total("post_interactions") / measured_posts if measured_posts else None,
        "measured_posts": measured_posts,
        "pending": total("total_text_items") - sum(total(key) for key in SENTIMENT_ORDER),
        "sentiment": _sentiment_breakdown({key: total(f"comment_{key}") for key in SENTIMENT_ORDER}),
    }


def _comparable_post_engagement(rows, businesses):
    """Compare fully measured post samples over matching platform coverage."""
    profiles = {}
    for name in businesses:
        posts = [row for row in rows if row["business_name"].casefold() == name.casefold() and row["total_posts"]]
        sample = sum(row["measured_posts"] for row in posts)
        if sample >= 5 and all(row["measured_posts"] == row["total_posts"] for row in posts):
            profiles[name] = {
                "label": business_label(name), "sample": sample,
                "average": sum(row["post_interactions"] for row in posts) / sample,
                "platforms": {row["platform"] for row in posts},
            }

    main = profiles.get(current_main_business())
    if not main:
        return []
    return [
        {"main": main["average"], "main_sample": main["sample"], "other": profile["average"],
         "other_sample": profile["sample"], "label": profile["label"], "name": name,
         "platforms": ", ".join(PLATFORM_LABELS.get(key, key.title()) for key in sorted(main["platforms"]))}
        for name, profile in profiles.items() if name != current_main_business() and profile["platforms"] == main["platforms"]
    ]


def _post_engagement_distribution(db, conditions, params, comparison, business_options):
    if not comparison:
        return []
    names = {name.casefold(): name for name in (current_main_business(), *(row["name"] for row in comparison))}
    samples = defaultdict(list)
    for row in db.execute(
        f"""SELECT {SOCIAL_BUSINESS_SQL} AS business, sm.likes + sm.shares AS interactions
            FROM social_media_data sm WHERE {' AND '.join(conditions)}
            AND sm.record_type = 'post' AND sm.likes IS NOT NULL AND sm.shares IS NOT NULL""", params,
    ):
        name = names.get((row["business"] or "").casefold())
        if name:
            samples[name].append(row["interactions"])
    distributions = []
    for name in names.values():
        values = samples[name]
        if len(values) >= 10:
            lower, _, upper = quantiles(values, n=4, method="inclusive")
            distributions.append({
                "label": business_label(name), "color": business_options.index(name), "sample": len(values),
                "min": min(values), "lower": lower, "median": median(values), "upper": upper, "max": max(values),
            })
    return distributions if len(distributions) >= 2 and len(samples[current_main_business()]) >= 10 else []


def _benchmark_insights(businesses, platforms):
    def leader(rows, metric, eligible, unit):
        coverage = {tuple(row["observed"]) for row in rows}
        if len(rows) < 2 or len(coverage) != 1 or not all(eligible(row) for row in rows):
            return None
        maximum = max(metric(row) for row in rows)
        winners = [row for row in rows if metric(row) == maximum]
        return ", ".join(row["label"] for row in winners) + f" · {unit(maximum)}"

    def interactions(row):
        return row["values"]["interactions"]

    def complete(row):
        return row["complete_interactions"]

    count = lambda value: f"{value:,} recorded likes and shares"
    totals = leader(businesses, interactions, complete, count)
    average = leader(
        businesses, lambda row: row["average"],
        lambda row: row["measured_posts"] > 0 and row["measured_posts"] == row["values"]["posts"],
        lambda value: f"{value:,.1f} likes and shares per measured post",
    )
    platform = leader(platforms, interactions, complete, count)
    eligible = [row for row in businesses if row["sentiment"]["total"] >= SENTIMENT_MIN_COMPARISON]
    sample = f"At least {SENTIMENT_MIN_COMPARISON} analysed comments per business are needed for this comparison."
    sentiment = sample
    if len(eligible) >= 2:
        sentiment = "; ".join(
            f"{row['label']}: {row['sentiment']['counts']['positive']:,} positive and "
            f"{row['sentiment']['counts']['negative']:,} negative out of {row['sentiment']['total']:,} analysed"
            for row in eligible[:3]
        ) + "."
    return [
        ("Highest recorded business interactions" if totals else "Recorded interactions",
         totals or "Comparing totals requires matching platform coverage and complete likes and shares for each business."),
        ("Highest interactions per post" if average else "Interactions per post",
         average or "Comparing averages requires matching platform coverage and likes and shares for every included post."),
        ("Highest recorded platform engagement" if platform else "Platform engagement",
         platform or "Comparing platform totals requires the same businesses and complete likes and shares on each platform."),
        ("Positive and negative feedback", sentiment),
    ]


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
    filters, filter_error = _view_publication_filters(keep_invalid=True)
    requested = _canonical_business_name(request.args.get("business", ""))
    filters["business"] = next((name for name in business_options if name.casefold() == requested.casefold()), "")
    names = list(dict.fromkeys((current_main_business(), filters["business"]))) if filters["business"] else business_options
    platforms = [filters["platform"]] if filters["platform"] else SOCIAL_PLATFORM_ORDER
    conditions, params = _publication_scope(user_id, {**filters, "business": ""})
    if filters["start"] or filters["end"]:
        day = "SUBSTR(sm.published_at, 1, 10)"
        conditions.append(f"DATE({day}, '+0 days') = {day}")
    rows = _performance_rows(db, conditions, params, benchmark=True) if not filter_error else []
    indexed = {(row["business_name"].casefold(), row["platform"]): row for row in rows if row["business_name"]}
    selected = [indexed[name.casefold(), platform] for name in names for platform in platforms
                if (name.casefold(), platform) in indexed]
    engagement_comparison = _comparable_post_engagement(selected, names)
    for comparison in engagement_comparison:
        comparison["color"] = business_options.index(comparison["name"])
    engagement_distribution = _post_engagement_distribution(db, conditions, params, engagement_comparison, business_options)

    summaries = []
    for name in names:
        parts = [row for row in selected if row["business_name"].casefold() == name.casefold()]
        summaries.append({
            "name": name, "label": business_label(name), "main": name == current_main_business(),
            "color": business_options.index(name), "observed": sorted({row["platform"] for row in parts}),
            **_benchmark_summary(parts),
            "platforms": {
                platform: _benchmark_summary([row for row in parts if row["platform"] == platform])
                for platform in platforms
            },
        })

    platform_summaries = []
    for platform in platforms:
        parts = [row for row in selected if row["platform"] == platform]
        platform_summaries.append({
            "key": platform, "label": PLATFORM_LABELS[platform],
            "observed": sorted(row["business_name"].casefold() for row in parts),
            **_benchmark_summary(parts),
        })

    return render_template(
        "dashboard.html", active_page="competitors", page_title="Competitor Benchmarking", **management,
        competitor_filters=filters, competitor_filter_error=filter_error,
        competitor_businesses=business_options, competitor_summaries=summaries,
        competitor_platforms=platform_summaries, competitor_overview=_benchmark_summary(selected),
        engagement_comparison=engagement_comparison, engagement_distribution=engagement_distribution,
        competitor_insights=_benchmark_insights(summaries, platform_summaries),
        competitor_metrics=BENCHMARK_METRICS, sentiment_labels=SENTIMENT_ORDER,
    )


REPORT_SECTIONS = {
    "coverage": "Data coverage and activity",
    "engagement": "Engagement and platform performance",
    "sentiment": "Sentiment analysis",
    "feedback": "Customer feedback and recommendations",
}
REPORT_LINK_FIELDS = (
    "platform", "start", "end", "competitor_mode", "competitor", "report_type",
    "range", "sections_mode", "section", "charts", "ai",
)


def _report_filter_fingerprint(values):
    parameters = [values.getlist(field) for field in REPORT_LINK_FIELDS]
    return hashlib.sha256(json.dumps(parameters).encode()).hexdigest()


def _report_generation():
    generation_id = request.args.get("generated")
    if not generation_id:
        return {}
    fingerprint = _report_filter_fingerprint(request.args)
    return next(
        (item for item in session.get("report_generations", [])
         if item["id"] == generation_id and item["filters"] == fingerprint),
        {},
    )


def get_report_data(user_id, values=None, *, metadata_only=False):
    """Use one publication scope for the preview, print, PDF and CSV."""
    db = get_db()
    generation = _report_generation() if values is None else {}
    values = request.args if values is None else values
    selected_type = "benchmark" if values.get("report_type") == "benchmark" else "main"
    title = "Competitor Benchmarking Report" if selected_type == "benchmark" else "Main Business Performance Report"
    business_options = _workspace_businesses(db, user_id)
    competitors = [name for name in business_options if name != current_main_business()]
    known = {name.casefold(): name for name in competitors}
    requested = [_canonical_business_name(name) for name in values.getlist("competitor") if name.strip()]
    selected = list(dict.fromkeys(known[name.casefold()] for name in requested if name.casefold() in known))
    selection = values.get("competitor_mode") or ("selected" if requested else "all")
    selection = "selected" if selection == "selected" else "all"
    scope = [current_main_business()]
    error = None
    if selected_type == "benchmark":
        if selection == "selected" and (not selected or any(name.casefold() not in known for name in requested)):
            error = "Select at least one registered competitor."
        scope += selected if selection == "selected" else competitors

    filters, date_error = _view_publication_filters(values)
    platform = values.get("platform", get_user_preferences(user_id)["default_platform"]).strip().lower()
    filters["platform"] = platform if platform in {*SOCIAL_PLATFORMS, "website"} else ""
    report_platforms = list(SOCIAL_PLATFORM_ORDER)
    website_names = [row[0] for row in db.execute(
        f"""SELECT {SOCIAL_BUSINESS_SQL} FROM social_media_data AS sm
            WHERE sm.user_id = ? AND LOWER(TRIM(sm.platform)) = 'website'
            GROUP BY LOWER({SOCIAL_BUSINESS_SQL}) ORDER BY MIN(sm.id)""", (user_id,)
    ) if row[0]]
    if website_names and selected_type == "main":
        report_platforms.append("website")
    if filters["platform"] == "website":
        if selected_type == "benchmark":
            error = "Choose a social media platform for competitor benchmarking."
        else:
            title = "Website Performance Report"
            scope = website_names

    selected_range = values.get("range", "all")
    today = date.fromisoformat(generation["date"]) if generation else datetime.now().astimezone().date()
    if selected_range not in {"all", "today", "7", "30", "90", "custom"}:
        selected_range = "all"
        error = "Choose a valid reporting period."
    if selected_range == "custom":
        if date_error or not (filters["start"] and filters["end"]):
            error = "Choose a valid start and end date. The start must be on or before the end."
    else:
        filters["start"] = filters["end"] = ""
        if selected_range != "all":
            days = 1 if selected_range == "today" else int(selected_range)
            filters["start"] = (today - timedelta(days=days - 1)).isoformat()
            filters["end"] = today.isoformat()
    period = "All publication dates"
    if filters["start"] and filters["end"]:
        period = (filters["start"] if filters["start"] == filters["end"]
                  else f"{filters['start']} to {filters['end']}")

    show_sections = list(REPORT_SECTIONS)
    if values.get("sections_mode") == "custom":
        show_sections = [section for section in REPORT_SECTIONS if section in values.getlist("section")]
    show_charts = (values.get("charts") == "1" if values.get("sections_mode") == "custom"
                   else values.get("charts", "1") == "1")
    include_ai = values.get("ai") == "1"
    report_filters = {
        **filters, "competitor_mode": selection, "competitor": selected, "report_type": selected_type,
        "range": selected_range, "sections_mode": "custom", "section": show_sections,
        "charts": "1" if show_charts else "0", "ai": "1" if include_ai else "0",
    }
    conditions, params = _publication_scope(user_id, filters, include_website=True)
    conditions.append(f"LOWER({SOCIAL_BUSINESS_SQL}) IN ({', '.join('LOWER(?)' for _ in scope)})" if scope else "0")
    params.extend(scope)
    pub_day = "SUBSTR(sm.published_at, 1, 10)"
    valid_day = f"DATE({pub_day}, '+0 days') = {pub_day}"
    if filters["start"] or filters["end"]:
        conditions.append(valid_day)

    metadata = {
        "title": title, "period": period, "generated": today.isoformat(),
        "generation_id": generation.get("id"), "main_business": current_main_business(),
        "scope": [business_label(name) for name in scope], "error": error,
        "filters": report_filters, "report_platforms": report_platforms, "platform_labels": PLATFORM_LABELS,
        "competitors": competitors, "sections": REPORT_SECTIONS, "show_sections": show_sections,
        "show_charts": show_charts, "include_ai": include_ai,
        "date_inputs": {name: values.get(name, "") if selected_range == "custom" else ""
                        for name in ("start", "end")},
        "platform_label": (PLATFORM_LABELS.get(filters["platform"], filters["platform"].title())
                           if filters["platform"] else "Facebook, Instagram and TikTok"),
    }
    if metadata_only:
        records = db.execute(
            f"SELECT COUNT(*) FROM social_media_data AS sm WHERE {' AND '.join(conditions)}", params,
        ).fetchone()[0] if not error else 0
        return {**metadata, "totals": {"records": records}}

    report_rows = _performance_rows(db, conditions, params, benchmark=selected_type == "benchmark") if not error else []
    for row in report_rows:
        row["display_name"] = business_label(row["business_name"])
    coverage = db.execute(
        f"""SELECT COUNT(CASE WHEN {valid_day} THEN 1 END) AS dated,
                   MIN(SUBSTR(sm.collected_at, 1, 10)) AS collected_from,
                   MAX(SUBSTR(sm.collected_at, 1, 10)) AS collected_to
            FROM social_media_data sm WHERE {' AND '.join(conditions)}""",
        params,
    ).fetchone() if report_rows else {"dated": 0, "collected_from": None, "collected_to": None}
    feedback_rows = db.execute(
        f"""SELECT sm.id, {SOCIAL_BUSINESS_SQL} AS business_name, sm.record_type,
                   {SENTIMENT_TEXT_SQL} AS text, sm.published_at, LOWER(TRIM(sa.sentiment)) AS sentiment
            FROM social_media_data AS sm
            JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
            WHERE {' AND '.join(conditions)} AND {SENTIMENT_CONTENT_MATCH_SQL}
              AND LOWER(TRIM(sa.sentiment)) IN ('positive', 'negative', 'neutral')""",
        params,
    ).fetchall() if report_rows else []
    dated = [day for row in feedback_rows if (day := _sentiment_publication_day(row["published_at"]))]
    span = (max(dated) - min(dated)).days if dated else 0
    trend_period = "month" if span > 84 else "week" if span > 24 else "day"
    timeline = _sentiment_timeline(feedback_rows, trend_period)
    comment_rows = [row for row in feedback_rows if row["record_type"] == "comment"]
    _, themes = _sentiment_feedback(comment_rows, {"kind": "comment"})
    comment_counts = defaultdict(Counter)
    for row in comment_rows:
        comment_counts[(row["business_name"] or "").casefold()][row["sentiment"]] += 1

    def aggregate(rows):
        counts = {key: sum(row[key] for row in rows) for key in SENTIMENT_ORDER}
        metrics = {}
        for name in ("likes", "shares", "views"):
            n = sum(row[f"{name}_metric_count"] for row in rows)
            metrics[name] = sum(row[f"total_{name}"] for row in rows) if n else None
            metrics[f"{name}_recorded"] = n
        metrics["interactions"] = ((metrics["likes"] or 0) + (metrics["shares"] or 0)
                                   if metrics["likes"] is not None or metrics["shares"] is not None else None)
        return {
            **_sentiment_breakdown(counts), **metrics,
            "records": sum(row["total_records"] for row in rows),
            "text_items": sum(row["total_text_items"] for row in rows),
            "posts": sum(row["total_posts"] for row in rows),
            "comments": sum(row["total_comments"] for row in rows),
        }

    platform_keys = [filters["platform"]] if filters["platform"] else SOCIAL_PLATFORM_ORDER
    platforms = [{"label": PLATFORM_LABELS.get(key, key.title()),
                  **aggregate([row for row in report_rows if row["platform"] == key])}
                 for key in platform_keys]
    businesses = [{"label": business_label(name), "is_main": name == current_main_business(),
                   "feedback": _sentiment_breakdown(comment_counts[name.casefold()]),
                   **aggregate([row for row in report_rows if row["business_name"].casefold() == name.casefold()])}
                  for name in scope]
    totals = aggregate(report_rows)
    return {
        **metadata, "totals": totals, "platforms": platforms, "businesses": businesses,
        "engagement_comparison": _comparable_post_engagement(report_rows, scope) if selected_type == "benchmark" else [],
        "rows": report_rows, "dated_records": coverage["dated"], "analysed_dated": len(dated),
        "collected_from": coverage["collected_from"], "collected_to": coverage["collected_to"],
        "timeline": timeline, "trend_period": trend_period, "analysed_comments": len(comment_rows),
        "themes": [{key: value for key, value in theme.items() if key != "ids"} for theme in themes],
    }


def _report_insights_endpoint():
    endpoint = os.environ.get("SOCIALBENCH_INSIGHTS_URL", "").strip()
    return endpoint if endpoint.startswith("https://") else ""


def _report_provider(report, generate=False):
    endpoint = _report_insights_endpoint()
    if not endpoint:
        return False, None, "The insights provider is unavailable." if report["include_ai"] else None
    if not report["include_ai"]:
        return True, None, None
    if report["totals"]["total"] < 10:
        return True, None, "At least 10 analysed text items are needed for a generated summary."
    evidence = {key: report[key] for key in (
        "title", "period", "scope", "platform_label", "totals", "platforms", "businesses", "themes",
        "analysed_comments", "analysed_dated",
    )}
    digest = hashlib.sha256(json.dumps([endpoint, evidence], sort_keys=True).encode()).hexdigest()
    now = datetime.now(timezone.utc).timestamp()
    cached = session.get("report_ai", {})
    if cached.get("digest") == digest and now - cached["at"] < (60 if cached.get("error") else 900):
        return True, cached.get("text"), cached.get("error")
    if generate:
        try:
            insight = _dashboard_insights_provider(endpoint, os.environ.get("SOCIALBENCH_INSIGHTS_KEY", ""), evidence)
            session["report_ai"] = {"digest": digest, "at": now, "text": insight}
            return True, insight, None
        except (OSError, ValueError):
            app.logger.warning("Report insights provider request failed")
            error = "The insights service could not respond. The report includes findings calculated locally."
            session["report_ai"] = {"digest": digest, "at": now, "error": error}
            return True, None, error
    return True, None, "Generate this report with AI insights enabled to add a summary."


@app.route("/reports", methods=["GET", "POST"])
@login_required
def reports():
    token = session.get("report_generation_token")
    if not token:
        token = session["report_generation_token"] = secrets.token_urlsafe(32)
    submitting = request.method == "POST"
    if submitting and not secrets.compare_digest(token.encode(), request.form.get("csrf_token", "").encode()):
        abort(400)
    report_ai_ready = bool(_report_insights_endpoint())
    request_insights = submitting and report_ai_ready and request.form.get("ai") == "1"
    report = get_report_data(session["user_id"], request.form if submitting else None,
                             metadata_only=not request_insights)
    ready = not report["error"] and report["totals"]["records"] > 0
    if submitting and ready:
        if request_insights:
            _report_provider(report, generate=True)
        receipt = {
            "id": secrets.token_urlsafe(12), "date": report["generated"],
            "filters": _report_filter_fingerprint(MultiDict(report["filters"])),
        }
        session["report_generations"] = [*session.get("report_generations", [])[-3:], receipt]
        return redirect(url_for("reports", generated=receipt["id"], **report["filters"], _anchor="report-summary"), code=303)
    error = report["error"]
    if not error and (submitting or report["generation_id"]) and not ready:
        error = "No saved records match these settings. Change the filters or add records in Data Collection."
    return render_template(
        "dashboard.html", active_page="reports", page_title="Reports", report=report,
        report_token=token, report_ai_ready=report_ai_ready, report_error=error,
        generated=ready and bool(report["generation_id"]),
    ), 400 if submitting and report["error"] else 200


@app.route("/reports/print")
@login_required
def print_report():
    from report_document import build_document, chart_image

    report = get_report_data(session["user_id"])
    _, insight, notice = _report_provider(report) if not report["error"] else (False, None, None)
    document = build_document(report, insight, notice) if not report["error"] and report["totals"]["records"] else None
    return render_template("report_print.html", document=document, report=report, report_chart_image=chart_image,
                           auto_print=request.args.get("print") == "1"), (
                               200 if document else 400 if report["error"] else 422
                           )


@app.route("/reports/export-pdf")
@login_required
def export_report_pdf():
    from report_document import build_document, render_pdf

    report = get_report_data(session["user_id"])
    if report["error"] or not report["totals"]["records"]:
        return render_template("report_print.html", document=None, report=report), 400 if report["error"] else 422
    _, insight, notice = _report_provider(report)
    try:
        pdf = render_pdf(build_document(report, insight, notice))
    except (ImportError, OSError, ValueError):
        app.logger.exception("Report PDF generation failed")
        return render_template("report_print.html", document=None, report=report, export_failed=True), 503
    filename = ("Competitor_Benchmarking" if report["filters"]["report_type"] == "benchmark" else
                "Website" if report["filters"]["platform"] == "website" else "MainBusiness")
    response = send_file(pdf, mimetype="application/pdf", as_attachment=True,
                         download_name=f"SocialBenchAI_{filename}_Report_{report['generated']}.pdf")
    response.cache_control.no_store = True
    return response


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

    for row in report_data["rows"]:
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
    ("account", "Account", "fa-user"),
    ("appearance", "Appearance", "fa-circle-half-stroke"),
    ("notifications", "Notifications", "fa-bell"),
    ("security", "Privacy & Security", "fa-shield-halved"),
    ("data", "Data Management", "fa-database"),
    ("analysis", "Analysis Preferences", "fa-sliders"),
    ("about", "About SocialBench AI", "fa-circle-info"),
)
PROFILE_AVATAR_COLOURS = {
    "#7A263A": ("Blue", "blue"),
    "#687344": ("Purple", "purple"),
    "#A65D45": ("Pink", "pink"),
    "#3F4852": ("Indigo", "indigo"),
    "#B58A45": ("Sky blue", "sky"),
}
PROFILE_PHOTO_LIMIT = 2 * 1024 * 1024
PROFILE_PHOTO_TYPES = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}


def _profile_form_token():
    token = session.get("profile_csrf_token")
    if not token:
        token = session["profile_csrf_token"] = secrets.token_urlsafe(32)
    return token


def _settings_form_token():
    token = session.get("settings_csrf_token")
    if not token:
        token = session["settings_csrf_token"] = secrets.token_urlsafe(32)
    return token


def _delete_account_form_token():
    token = session.get("delete_account_csrf_token")
    if not token:
        token = session["delete_account_csrf_token"] = secrets.token_urlsafe(32)
    return token


def _settings_data_snapshot(db, user_id):
    rows = db.execute(
        f"""SELECT {SOCIAL_BUSINESS_SQL} AS business, LOWER(TRIM(sm.platform)) AS platform,
                   COUNT(*) AS records,
                   COUNT(CASE WHEN sm.record_type = 'post' THEN 1 END) AS posts,
                   COUNT(CASE WHEN sm.record_type = 'comment' THEN 1 END) AS comments,
                   COUNT(CASE WHEN sm.record_type = 'comment' AND {SENTIMENT_CONTENT_MATCH_SQL}
                        AND LOWER(TRIM(sa.sentiment)) IN ('positive', 'negative', 'neutral')
                        THEN 1 END) AS analysed
            FROM social_media_data AS sm
            LEFT JOIN sentiment_analysis AS sa ON sa.social_media_data_id = sm.id
            WHERE sm.user_id = ?
            GROUP BY LOWER({SOCIAL_BUSINESS_SQL}), LOWER(TRIM(sm.platform))""",
        (user_id,),
    ).fetchall()
    metrics = ("records", "posts", "comments", "analysed")
    groups = {}
    for row in rows:
        business = row["business"] or ""
        group = groups.setdefault(business.casefold(), {
            "business": business_label(business) if business else "Unassigned business",
            "role": "Main business" if business == current_main_business() else "Competitor" if business else "Unassigned",
            "platforms": set(),
            **dict.fromkeys(metrics, 0),
        })
        if row["platform"]:
            group["platforms"].add(PLATFORM_LABELS.get(row["platform"], row["platform"].title()))
        for key in metrics:
            group[key] += row[key]
    coverage = sorted(groups.values(), key=lambda row: (row["role"] != "Main business", row["business"].casefold()))
    return {key: sum(row[key] for row in rows) for key in metrics}, coverage


def _account_signins(db, user_id):
    return db.execute(
        """SELECT logged_in_at, device, browser FROM login_activity
           WHERE user_id = ? ORDER BY id DESC LIMIT 10""",
        (user_id,),
    ).fetchall()


def _encode_profile_photo(upload):
    """Store a small re-encoded raster, with the original file and metadata discarded."""
    from PIL import Image, ImageOps

    expected = PROFILE_PHOTO_TYPES.get(Path(upload.filename).suffix.lower())
    if expected is None:
        raise ValueError("Choose a JPG, PNG, or WebP photo.")
    raw = upload.stream.read(PROFILE_PHOTO_LIMIT + 1)
    if len(raw) > PROFILE_PHOTO_LIMIT:
        raise ValueError("Profile photos must be 2 MB or smaller.")
    try:
        with Image.open(io.BytesIO(raw), formats=[expected]) as image:
            if max(image.size) > 4096:
                raise ValueError("Choose a photo up to 4,096 pixels on each side.")
            if getattr(image, "is_animated", False):
                raise ValueError("Choose a still image for your profile photo.")
            portrait = ImageOps.fit(
                ImageOps.exif_transpose(image).convert("RGBA"), (384, 384), Image.Resampling.LANCZOS,
            )
            background = Image.new("RGB", portrait.size, "#E8EAF8")
            background.paste(portrait, mask=portrait.getchannel("A"))
            output = io.BytesIO()
            background.save(output, "JPEG", quality=88, optimize=True)
            return output.getvalue()
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError("This file is not a readable JPG, PNG, or WebP photo.") from error


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    user_id = session["user_id"]
    section = request.args.get("section", "account")
    if section == "general":
        section = "analysis"
    if section not in {key for key, _, _ in ACCOUNT_SETTINGS_SECTIONS}:
        section = "account"

    user = db.execute(
        """SELECT name, email, created_at, avatar_color, avatar_image IS NOT NULL AS has_avatar
           FROM users WHERE id = ?""", (user_id,)
    ).fetchone()
    if user is None:
        session.clear()
        flash("Your account could not be found. Please sign in again.", "error")
        return redirect(url_for("login"))

    businesses = _workspace_businesses(db, user_id) if section == "analysis" or request.method == "POST" else ()
    csrf_token = _settings_form_token()

    if request.method == "POST":
        if request.form.get("return_to") == "profile":
            notice = "notifications" if section == "notifications" else "preferences"
            settings_url = url_for("profile", notice=notice, _anchor=f"profile-{notice}")
        else:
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
            "theme_mode": {"light"},
            "theme_color": {"pastel"},
            "sidebar_density": {"comfortable", "compact"},
            "default_platform": {"", *SOCIAL_PLATFORMS},
            "default_business": {"", *businesses},
            "default_sentiment": {"", *SENTIMENT_LABELS, "unanalysed"},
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
    totals, coverage = _settings_data_snapshot(db, user_id) if section == "data" else ({}, ())
    partial = request.headers.get("X-SocialBench-Partial") == "settings"
    response = Response(render_template(
        "settings_panel.html" if partial else "dashboard.html",
        active_page="settings",
        page_title="Settings",
        settings=preferences,
        settings_section=section,
        settings_sections=ACCOUNT_SETTINGS_SECTIONS,
        settings_user=user,
        businesses=businesses,
        settings_csrf_token=csrf_token,
        profile_csrf_token=_profile_form_token() if section == "security" else None,
        delete_account_csrf_token=_delete_account_form_token() if section == "security" else None,
        settings_totals=totals,
        settings_coverage=coverage,
        settings_avatar_colour=PROFILE_AVATAR_COLOURS.get(user["avatar_color"], ("Blue", "blue"))[1],
        login_activities=_account_signins(db, user_id) if section == "security" else (),
    ))
    response.headers["Cache-Control"] = "private, no-store"
    response.vary.add("X-SocialBench-Partial")
    if partial:
        response.headers["X-SocialBench-Panel"] = "settings"
    return response


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    db = get_db()
    user_id = session["user_id"]
    user = db.execute(
        """SELECT name, email, created_at, avatar_color,
                  avatar_image IS NOT NULL AS has_avatar FROM users WHERE id = ?""",
        (user_id,),
    ).fetchone()
    if user is None:
        session.clear()
        flash("Your account could not be found. Please sign in again.", "error")
        return redirect(url_for("login"))

    csrf_token = _profile_form_token()
    edit_values = dict(user)
    show_editor = request.args.get("edit") == "1"
    from_settings = request.args.get("source") == "settings"

    if request.method == "POST":
        upload_budget = PROFILE_PHOTO_LIMIT + 65536
        request.max_content_length = min(request.max_content_length or upload_budget, upload_budget)
        try:
            action = request.form.get("action", "")
        except RequestEntityTooLarge:
            flash("Profile photos must be 2 MB or smaller.", "error")
            return redirect(url_for("profile", edit=1, source="settings" if from_settings else None))
        destination = url_for("profile")
        if action == "update_profile" and request.form.get("return_to") == "settings":
            from_settings = True
            destination = url_for("settings", section="account")
        if action == "change_password":
            destination = (url_for("profile", notice="security", _anchor="profile-password")
                           if request.form.get("return_to") == "profile" else url_for("settings", section="security"))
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
                        """UPDATE users SET password_hash = ?, password_updated_at = ?
                           WHERE id = ? AND password_hash = ?""",
                        (generate_password_hash(new_password), datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         user_id, password_hash),
                    )
                    if updated.rowcount:
                        db.execute("UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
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
                updates = {"avatar_color": avatar_color}
                if show_editor:
                    updates.update(name=name, email=email)
                upload = request.files.get("avatar_image")
                remove_photo = request.form.get("remove_avatar") == "1"
                if upload and remove_photo:
                    raise ValueError("Choose a new photo or remove the current photo.")
                if upload:
                    updates["avatar_image"] = _encode_profile_photo(upload)
                elif remove_photo:
                    updates["avatar_image"] = None
                if show_editor:
                    # Recovery links issued to a previous sign-in address must expire.
                    db.execute(
                        """UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0
                           AND EXISTS (SELECT 1 FROM users WHERE id = ? AND email <> ?)""",
                        (user_id, user_id, email),
                    )
                assignments = ", ".join(f"{field} = ?" for field in updates)
                db.execute(f"UPDATE users SET {assignments} WHERE id = ?", (*updates.values(), user_id))
                db.commit()
                if show_editor:
                    session.update(user_name=name, user_email=email)
                flash("Your profile has been updated.", "success")
                return redirect(destination)
            except ValueError as error:
                show_editor = True
                flash(str(error), "error")
            except sqlite3.IntegrityError:
                db.rollback()
                flash("This email address is already in use.", "error")
            except sqlite3.Error:
                db.rollback()
                app.logger.exception("Could not save the account profile")
                flash("Your profile could not be updated. Please try again.", "error")

    businesses = _workspace_businesses(db, user_id)
    preferences = get_user_preferences(user_id)
    if preferences["default_business"] not in businesses:
        preferences["default_business"] = ""
    return render_template(
        "dashboard.html",
        active_page="profile",
        page_title="My Profile",
        profile_user=user,
        profile_csrf_token=csrf_token,
        avatar_colours=PROFILE_AVATAR_COLOURS,
        profile_edit_values=edit_values,
        show_profile_editor=show_editor,
        delete_account_csrf_token=_delete_account_form_token(),
        profile_from_settings=from_settings,
        profile_settings=preferences,
        profile_businesses=businesses,
        profile_settings_token=_settings_form_token(),
        profile_main_business=current_main_business(),
        profile_notice=request.args.get("notice", ""),
    )


@app.get("/profile/photo")
@login_required
def profile_photo():
    photo = get_db().execute("SELECT avatar_image FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    if not photo or not photo["avatar_image"]:
        abort(404)
    response = Response(photo["avatar_image"], mimetype="image/jpeg")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/profile/export")
@login_required
def export_profile():
    db = get_db()
    user_id = session["user_id"]
    user = db.execute(
        """SELECT name, email, created_at, avatar_color, password_updated_at,
                  avatar_image IS NOT NULL AS has_avatar FROM users WHERE id = ?""", (user_id,),
    ).fetchone()
    if not user:
        abort(404)
    response = jsonify(account=dict(user), preferences=get_user_preferences(user_id),
                       recent_sign_ins=[dict(item) for item in _account_signins(db, user_id)])
    response.headers["Content-Disposition"] = 'attachment; filename="socialbench-account.json"'
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/delete-account", methods=["POST"])
@login_required
def delete_account():
    """Delete only the authenticated account after CSRF and password checks."""

    db = get_db()
    user_id = session["user_id"]
    destination = (url_for("settings", section="security")
                   if request.form.get("return_to") == "settings" else url_for("profile"))
    csrf_token = session.get("delete_account_csrf_token", "")
    submitted_token = request.form.get("csrf_token", "")
    if not csrf_token or not secrets.compare_digest(
        submitted_token.encode("utf-8"), csrf_token.encode("utf-8")
    ):
        flash("Your deletion form expired. Reload the page and try again.", "error")
        return redirect(destination)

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
            return redirect(destination)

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
        return redirect(destination)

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
                "recovery-requested",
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
                "recovery-requested",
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
                    "recovery-requested",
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
            SET password_hash = ?, password_updated_at = ?
            WHERE id = ?
            """,
            (
                generate_password_hash(password),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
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


import sys as _sys
from strategy_lab import register_strategy
register_strategy(app, _sys.modules[__name__])
from strategy_tools import register_tools
register_tools(app, _sys.modules[__name__])
from workspace_improvements import register_improvements
register_improvements(app, _sys.modules[__name__])

if __name__ == "__main__":
    app.run(debug=DEBUG)
