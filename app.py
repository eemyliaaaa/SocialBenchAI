import os
import re
import sqlite3
import secrets
import hashlib
import joblib
import csv
import json
import io
import tempfile
import smtplib
import ssl
from email.message import EmailMessage

from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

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
from collectors import (
    CollectionBatch,
    CollectorError,
    CollectorUnavailable,
    get_collector,
    platform_capabilities,
)


# ==========================================
# 1. APPLICATION CONFIGURATION
# ==========================================

BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "socialbench.db"
load_dotenv(BASE_DIR / ".env")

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
    "dashboard_date_range": "7",
    "theme_mode": "light",
    "theme_color": "maroon",
    "notify_data_collection": 1,
    "notify_sentiment": 1,
    "notify_reports": 1,
    "notify_system": 1,
    "default_platform": "facebook",
    "default_business": "",
    "report_export_format": "csv",
}


# ==========================================
# 2. DATABASE CONNECTION
# ==========================================

def get_db():
    """Open one SQLite connection per application request."""

    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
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
            post_caption TEXT,
            published_at TEXT,
            comment_text TEXT,
            likes INTEGER CHECK (likes IS NULL OR likes >= 0),
            shares INTEGER CHECK (shares IS NULL OR shares >= 0),
            views INTEGER CHECK (views IS NULL OR views >= 0),
            comment_count INTEGER CHECK (comment_count IS NULL OR comment_count >= 0),
            collected_at TEXT NOT NULL,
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
        """
    )

    # Safely add new columns to an existing database.
    existing_columns = {
        row["name"]
        for row in db.execute(
            "PRAGMA table_info(social_media_data)"
        ).fetchall()
    }

    new_columns = {
        "business_name": "TEXT",
        "business_type": "TEXT",
        "account_name": "TEXT",
        "account_url": "TEXT",
        "post_url": "TEXT",
        "source_type": "TEXT NOT NULL DEFAULT 'manual'",
        "record_type": "TEXT NOT NULL DEFAULT 'comment'",
        "external_id": "TEXT",
        "post_caption": "TEXT",
        "published_at": "TEXT",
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
            dashboard_date_range TEXT NOT NULL DEFAULT '7',
            theme_mode TEXT NOT NULL DEFAULT 'light',
            theme_color TEXT NOT NULL DEFAULT 'maroon',
            notify_data_collection INTEGER NOT NULL DEFAULT 1
                CHECK (notify_data_collection IN (0, 1)),
            notify_sentiment INTEGER NOT NULL DEFAULT 1
                CHECK (notify_sentiment IN (0, 1)),
            notify_reports INTEGER NOT NULL DEFAULT 1
                CHECK (notify_reports IN (0, 1)),
            notify_system INTEGER NOT NULL DEFAULT 1
                CHECK (notify_system IN (0, 1)),
            default_platform TEXT NOT NULL DEFAULT 'facebook',
            default_business TEXT NOT NULL DEFAULT '',
            report_export_format TEXT NOT NULL DEFAULT 'csv',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
        )
    """)

    # Older versions stored missing engagement as zero and declared the
    # columns NOT NULL. Rebuild only when needed so future unknown metrics can
    # be represented faithfully as NULL while sentiment foreign keys survive.
    metric_columns = {
        row["name"]: row
        for row in db.execute(
            "PRAGMA table_info(social_media_data)"
        ).fetchall()
    }
    rebuild_metrics = any(
        metric_columns[name]["notnull"]
        for name in ("likes", "shares", "views")
    )
    db.commit()
    if rebuild_metrics:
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
                    post_caption TEXT,
                    published_at TEXT,
                    comment_text TEXT,
                    likes INTEGER CHECK (likes IS NULL OR likes >= 0),
                    shares INTEGER CHECK (shares IS NULL OR shares >= 0),
                    views INTEGER CHECK (views IS NULL OR views >= 0),
                    comment_count INTEGER CHECK (
                        comment_count IS NULL OR comment_count >= 0
                    ),
                    collected_at TEXT NOT NULL,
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
                "source_type, record_type, external_id, post_caption, "
                "published_at, comment_text, likes, shares, views, "
                "comment_count, collected_at, collection_run_id"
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
        CREATE UNIQUE INDEX IF NOT EXISTS idx_social_external_record
        ON social_media_data(user_id, platform, record_type, external_id)
        WHERE external_id IS NOT NULL AND TRIM(external_id) <> ''
    """)

    db.commit()


# The database file is local and gitignored. Initialize its schema when the
# application is imported so WSGI servers receive the same setup as `python app.py`.
with app.app_context():
    init_db()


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
    return preferences


@app.context_processor
def inject_user_preferences():
    """Make the signed-in user's display settings available on app pages."""

    return {
        "user_preferences": get_user_preferences(session.get("user_id"))
    }


SOCIAL_PLATFORMS = {"facebook", "instagram", "tiktok"}
MAX_COLLECTION_LIMIT = 100
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MASTER_DATASET_PATH = BASE_DIR / "socialbench_master_dataset.csv"
MASTER_DATASET_COLUMNS = (
    "record_id", "user_id", "platform", "business_name", "competitor_name",
    "account_name", "post_url", "post_caption", "comment_text",
    "published_at", "likes", "shares", "views", "comment_count",
    "sentiment", "collection_method", "collected_at",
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
                           sm.account_name, sm.post_url, sm.post_caption,
                           sm.comment_text, sm.published_at, sm.likes, sm.shares,
                           sm.views, sm.comment_count, sa.sentiment,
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
                  sm.account_name, sm.post_url, sm.post_caption,
                  sm.comment_text, sm.published_at, sm.likes, sm.shares,
                  sm.views, sm.comment_count, sa.sentiment,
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
        if tuple(reader.fieldnames or ()) != MASTER_DATASET_COLUMNS:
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
            rows.append({column: row.get(column) or "" for column in MASTER_DATASET_COLUMNS})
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


def get_user_master_stats(db, user_id):
    row = db.execute(
        """SELECT COUNT(*) AS total_records,
                  SUM(CASE WHEN LOWER(platform) = 'facebook' THEN 1 ELSE 0 END) AS facebook_records,
                  SUM(CASE WHEN LOWER(platform) = 'instagram' THEN 1 ELSE 0 END) AS instagram_records,
                  SUM(CASE WHEN LOWER(platform) = 'tiktok' THEN 1 ELSE 0 END) AS tiktok_records,
                  SUM(CASE WHEN record_type = 'comment'
                                AND TRIM(COALESCE(comment_text, '')) <> ''
                           THEN 1 ELSE 0 END) AS total_comments,
                  MAX(collected_at) AS last_updated
           FROM social_media_data WHERE user_id = ?""",
        (user_id,),
    ).fetchone()
    return {key: row[key] or 0 for key in (
        "total_records", "facebook_records", "instagram_records",
        "tiktok_records", "total_comments",
    )} | {"last_updated": row["last_updated"]}


def _parse_optional_metric(value, label, row_label="Record"):
    raw = "" if value is None else str(value).strip()
    if raw.lower() in {"", "null", "none", "na", "n/a"}:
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


def _parse_optional_datetime(value, label, row_label="Record"):
    raw = str(value or "").strip()
    if raw.lower() in {"", "null", "none", "na", "n/a"}:
        return None
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError as error:
        raise ValueError(
            f"{row_label}: {label} must be an ISO 8601 date or datetime."
        ) from error


def _normalise_import_record(raw, row_label, source_type):
    if not isinstance(raw, dict):
        raise ValueError(f"{row_label}: each record must be a JSON object or CSV row.")

    values = {
        str(key).strip().lower().replace(" ", "_"): value
        for key, value in raw.items()
        if key is not None
    }
    aliases = {
        "caption": "post_caption",
        "publication_date": "published_at",
        "published_date": "published_at",
        "post_id": "post_external_id",
        "comment_id": "external_id",
        "competitor": "business_name",
        "competitor_name": "business_name",
        "username": "account_name",
    }
    for alias, canonical in aliases.items():
        if alias in values and canonical not in values:
            values[canonical] = values[alias]

    platform = str(values.get("platform") or "").strip().lower()
    if platform not in SOCIAL_PLATFORMS:
        raise ValueError(f"{row_label}: platform must be Facebook, Instagram, or TikTok.")

    business_name = str(
        values.get("business_name") or values.get("competitor_name") or ""
    ).strip()
    if not business_name or len(business_name) > 150:
        raise ValueError(f"{row_label}: business_name is required and limited to 150 characters.")

    comment_text = str(values.get("comment_text") or values.get("text") or "").strip()
    if len(comment_text) > 5000:
        raise ValueError(f"{row_label}: comment_text cannot exceed 5,000 characters.")

    post_url = str(values.get("post_url") or "").strip()
    if len(post_url) > 1000:
        raise ValueError(f"{row_label}: post_url cannot exceed 1,000 characters.")
    if post_url:
        from collectors.base import validate_social_url
        validate_social_url(platform, post_url)
    account_url = str(values.get("account_url") or "").strip()
    if len(account_url) > 1000:
        raise ValueError(f"{row_label}: account_url cannot exceed 1,000 characters.")
    if account_url:
        from collectors.base import validate_social_url
        validate_social_url(platform, account_url)
    account_name = str(values.get("account_name") or "").strip()
    if len(account_name) > 150:
        raise ValueError(f"{row_label}: account_name cannot exceed 150 characters.")
    if not post_url and not comment_text:
        raise ValueError(f"{row_label}: provide a post_url or a comment_text.")

    post_caption = str(values.get("post_caption") or "").strip()
    if len(post_caption) > 10000:
        raise ValueError(f"{row_label}: post_caption cannot exceed 10,000 characters.")

    sentiment = str(values.get("sentiment") or "").strip().lower()
    if sentiment and sentiment not in {"positive", "negative", "neutral"}:
        raise ValueError(f"{row_label}: sentiment must be positive, negative, neutral, or blank.")

    return {
        "platform": platform,
        "business_name": business_name,
        "business_type": str(values.get("business_type") or "").strip()[:100] or None,
        "account_name": account_name or None,
        "account_url": account_url or None,
        "post_url": post_url or None,
        "post_external_id": str(values.get("post_external_id") or "").strip()[:255] or None,
        "external_id": str(values.get("external_id") or "").strip()[:255] or None,
        "post_caption": post_caption or None,
        "published_at": _parse_optional_datetime(
            values.get("published_at"), "published_at", row_label
        ),
        "comment_text": comment_text or None,
        "likes": _parse_optional_metric(values.get("likes"), "likes", row_label),
        "shares": _parse_optional_metric(values.get("shares"), "shares", row_label),
        "views": _parse_optional_metric(values.get("views"), "views", row_label),
        "comment_count": _parse_optional_metric(
            values.get("comment_count"), "comment_count", row_label
        ),
        "collected_at": _parse_optional_datetime(
            values.get("collected_at"), "collected_at", row_label
        ) or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sentiment": sentiment or None,
        "source_type": source_type,
        "row_label": row_label,
    }


def _read_import_records(content, extension, source_type):
    if len(content) > MAX_IMPORT_BYTES:
        raise ValueError("The import file must be 5 MB or smaller.")
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("Save the import file as UTF-8 and try again.") from error

    if extension == ".csv":
        reader = csv.DictReader(io.StringIO(decoded))
        if not reader.fieldnames:
            raise ValueError("The CSV file must have a header row.")
        reader.fieldnames = [
            (name or "").strip().lower().replace(" ", "_")
            for name in reader.fieldnames
        ]
        headers = set(reader.fieldnames)
        if len(headers) != len(reader.fieldnames):
            raise ValueError("The CSV header contains duplicate column names.")
        if "platform" not in headers:
            raise ValueError("The CSV needs a platform column.")
        if not ({"business_name", "competitor_name"} & headers):
            raise ValueError("The CSV needs a business_name or competitor_name column.")
        if not ({"post_url", "comment_text", "text"} & headers):
            raise ValueError("The CSV needs a post_url, comment_text, or text column.")
        raw_rows = [
            (row, f"Row {line_number}")
            for line_number, row in enumerate(reader, start=2)
            if any(str(value or "").strip() for value in row.values())
        ]
    elif extension == ".json":
        try:
            payload = json.loads(decoded)
        except json.JSONDecodeError as error:
            raise ValueError(f"JSON could not be parsed: {error.msg} (line {error.lineno}).") from error
        if isinstance(payload, list):
            raw_rows = [(row, f"Record {index}") for index, row in enumerate(payload, start=1)]
        elif isinstance(payload, dict):
            rows = payload.get("records", payload.get("posts", payload.get("data")))
            if not isinstance(rows, list):
                raise ValueError("JSON must be a list or an object containing a records, posts, or data list.")
            raw_rows = [(row, f"Record {index}") for index, row in enumerate(rows, start=1)]
        else:
            raise ValueError("JSON must contain an array of records or posts.")
    else:
        raise ValueError("Choose a CSV or JSON file.")

    records = []
    errors = []
    for raw, row_label in raw_rows:
        if isinstance(raw, dict) and isinstance(raw.get("comments"), list):
            comments = raw.get("comments") or []
            post_data = {key: value for key, value in raw.items() if key != "comments"}
            if comments:
                expanded = []
                for comment_index, comment in enumerate(comments, start=1):
                    if isinstance(comment, dict):
                        combined = {**post_data, **comment}
                        combined.setdefault("post_external_id", raw.get("external_id") or raw.get("post_id"))
                    else:
                        combined = {**post_data, "comment_text": comment}
                    expanded.append((combined, f"{row_label}, comment {comment_index}"))
            else:
                expanded = [(post_data, row_label)]
        else:
            expanded = [(raw, row_label)]

        for item, item_label in expanded:
            try:
                records.append(_normalise_import_record(item, item_label, source_type))
            except (ValueError, TypeError) as error:
                errors.append(str(error))

    if not raw_rows:
        errors.append("The file contains no data records.")
    return records, errors


def _find_post_record(db, user_id, platform, post_url, external_id, account_name=None):
    if external_id:
        row = db.execute(
            """SELECT id FROM social_media_data
               WHERE user_id = ? AND platform = ? AND record_type = 'post'
                 AND external_id = ? LIMIT 1""",
            (user_id, platform, external_id),
        ).fetchone()
        if row:
            return row["id"]
    if post_url:
        row = db.execute(
            """SELECT id FROM social_media_data
               WHERE user_id = ? AND platform = ? AND record_type = 'post'
                 AND LOWER(RTRIM(COALESCE(post_url, ''), '/')) = LOWER(RTRIM(?, '/'))
                 AND (? IS NULL OR LOWER(TRIM(COALESCE(account_name, ''))) = LOWER(TRIM(?)))
               LIMIT 1""",
            (user_id, platform, post_url, account_name, account_name),
        ).fetchone()
        if row:
            return row["id"]
    return None


def _save_post_record(db, *, user_id, run_id, platform, business_name,
                      post, source_type, business_type=None, account_url=None):
    external_id = str(post.get("external_id") or post.get("post_external_id") or "").strip() or None
    post_url = str(post.get("post_url") or "").strip() or None
    account_name = str(post.get("account_name") or "").strip() or None
    existing_id = _find_post_record(
        db, user_id, platform, post_url, external_id, account_name
    )
    fields = (
        post.get("post_caption"), post.get("published_at"), post.get("likes"),
        post.get("shares"), post.get("views"), post.get("comment_count"),
    )
    if existing_id:
        db.execute(
            """UPDATE social_media_data SET
                   post_caption = COALESCE(?, post_caption),
                   published_at = COALESCE(?, published_at),
                   likes = COALESCE(?, likes),
                   shares = COALESCE(?, shares),
                   views = COALESCE(?, views),
                   comment_count = COALESCE(?, comment_count),
                   collected_at = COALESCE(?, collected_at)
               WHERE id = ? AND user_id = ?""",
            (*fields, post.get("collected_at"), existing_id, user_id),
        )
        return existing_id, False

    cursor = db.execute(
        """INSERT INTO social_media_data (
               user_id, platform, competitor_name, business_name, business_type,
               account_name, account_url, post_url, source_type, record_type,
               external_id, post_caption, published_at, comment_text, likes,
               shares, views, comment_count, collected_at, collection_run_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'post', ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)""",
        (
            user_id, platform, business_name, business_name, business_type,
            account_name, account_url or post.get("account_url"),
            post_url, source_type, external_id,
            post.get("post_caption") or post.get("caption"),
            post.get("published_at"), post.get("likes"), post.get("shares"),
            post.get("views"), post.get("comment_count"),
            post.get("collected_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            run_id,
        ),
    )
    return cursor.lastrowid, True


def _find_comment_record(db, user_id, platform, post_url, comment_text,
                         external_id, account_name=None):
    if external_id:
        row = db.execute(
            """SELECT id FROM social_media_data
               WHERE user_id = ? AND platform = ? AND record_type = 'comment'
                 AND external_id = ? LIMIT 1""",
            (user_id, platform, external_id),
        ).fetchone()
        if row:
            return row["id"]
    if post_url and comment_text:
        row = db.execute(
            """SELECT id FROM social_media_data
               WHERE user_id = ? AND platform = ? AND record_type = 'comment'
                 AND LOWER(RTRIM(COALESCE(post_url, ''), '/')) = LOWER(RTRIM(?, '/'))
                 AND comment_text = ?
                 AND (? IS NULL OR LOWER(TRIM(COALESCE(account_name, ''))) = LOWER(TRIM(?)))
               LIMIT 1""",
            (user_id, platform, post_url, comment_text, account_name, account_name),
        ).fetchone()
        if row:
            return row["id"]
    return None


def _save_comment_record(db, *, user_id, run_id, platform, business_name,
                         comment, post_url=None, source_type="manual",
                         business_type=None, account_name=None, account_url=None,
                         attach_metrics=False):
    text = str(comment.get("comment_text") or comment.get("text") or "").strip()
    if not text:
        return None, False
    external_id = str(comment.get("external_id") or "").strip() or None
    account_name = account_name or comment.get("account_name")
    existing_id = _find_comment_record(
        db, user_id, platform, post_url, text, external_id, account_name
    )
    if existing_id:
        db.execute(
            """UPDATE social_media_data
               SET collected_at = COALESCE(?, collected_at),
                   post_caption = COALESCE(?, post_caption),
                   published_at = COALESCE(?, published_at)
               WHERE id = ? AND user_id = ?""",
            (
                comment.get("collected_at"), comment.get("post_caption"),
                comment.get("published_at"), existing_id, user_id,
            ),
        )
        sentiment = comment.get("sentiment")
        if sentiment in {"positive", "negative", "neutral"}:
            db.execute(
                """INSERT INTO sentiment_analysis (social_media_data_id, sentiment)
                   VALUES (?, ?) ON CONFLICT(social_media_data_id)
                   DO UPDATE SET sentiment = excluded.sentiment""",
                (existing_id, sentiment),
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
               external_id, post_caption, published_at, comment_text, likes,
               shares, views, comment_count, collected_at, collection_run_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'comment', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
        (
            user_id, platform, business_name, business_name, business_type,
            account_name or comment.get("account_name"), account_url,
            post_url, source_type, external_id, comment.get("post_caption"),
            comment.get("published_at"), text, *metrics,
            comment.get("collected_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            run_id,
        ),
    )
    record_id = cursor.lastrowid
    sentiment = comment.get("sentiment")
    if sentiment in {"positive", "negative", "neutral"}:
        db.execute(
            "INSERT INTO sentiment_analysis (social_media_data_id, sentiment) VALUES (?, ?)",
            (record_id, sentiment),
        )
    return record_id, True


def _save_import_record(db, *, user_id, run_id, record, source_type):
    """Insert one normalized import record atomically and report dedupes."""

    posts_added = comments_added = duplicates = 0
    comment_id = None
    record_ids = []
    db.execute("SAVEPOINT import_record")
    try:
        post_url = record["post_url"]
        if post_url:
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
                    "post_url": post_url,
                    "account_name": record["account_name"],
                    "post_caption": record["post_caption"],
                    "published_at": record["published_at"],
                    "likes": record["likes"],
                    "shares": record["shares"],
                    "views": record["views"],
                    "comment_count": record["comment_count"],
                    "collected_at": record["collected_at"],
                },
            )
            if post_id:
                record_ids.append(post_id)
            posts_added += int(inserted)
            duplicates += int(not inserted)

        if record["comment_text"]:
            comment_id, inserted = _save_comment_record(
                db,
                user_id=user_id,
                run_id=run_id,
                platform=record["platform"],
                business_name=record["business_name"],
                business_type=record["business_type"],
                account_name=record["account_name"],
                account_url=record["account_url"],
                post_url=post_url,
                source_type=source_type,
                attach_metrics=not bool(post_url),
                comment={
                    "external_id": record["external_id"],
                    "comment_text": record["comment_text"],
                    "published_at": record["published_at"],
                    "collected_at": record["collected_at"],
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
    if not os.path.exists(BASE_DIR / "sentiment_model_cafe.joblib"):
        return 0, "The sentiment model file is missing; saved comments remain pending analysis."
    parameters = [user_id, ""]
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
            """SELECT sm.id, sm.comment_text
               FROM social_media_data AS sm
               LEFT JOIN sentiment_analysis AS sa
                 ON sa.social_media_data_id = sm.id
               WHERE sm.user_id = ? AND sa.id IS NULL
                 AND sm.record_type = 'comment'
                 AND sm.comment_text IS NOT NULL
                 AND TRIM(sm.comment_text) <> ?""" + filter_clause + " ORDER BY sm.id",
            parameters,
        ).fetchall()
        if not rows:
            return 0, None
        model = joblib.load(BASE_DIR / "sentiment_model_cafe.joblib")
        predictions = model.predict([row["comment_text"] for row in rows])
        analyzed = 0
        for row, prediction in zip(rows, predictions):
            sentiment = str(prediction).strip().lower()
            if sentiment not in {"positive", "negative", "neutral"}:
                continue
            db.execute(
                """INSERT INTO sentiment_analysis (social_media_data_id, sentiment)
                   VALUES (?, ?) ON CONFLICT(social_media_data_id)
                   DO UPDATE SET sentiment = excluded.sentiment""",
                (row["id"], sentiment),
            )
            analyzed += 1
        db.commit()
        return analyzed, None
    except Exception:
        db.rollback()
        app.logger.exception("Automatic sentiment analysis failed")
        return 0, "Comments were saved, but automatic sentiment analysis failed."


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
                           platform=None, business_name=None):
    db.execute(
        """UPDATE collection_runs
           SET status = ?, posts_collected = ?, comments_collected = ?,
               successful_records = ?, failed_records = ?, error_summary = ?,
               completed_at = ?, platform = COALESCE(?, platform),
               business_name = COALESCE(?, business_name)
           WHERE id = ?""",
        (
            status, posts, comments, successful, failed,
            (error_summary or "")[:3000] or None,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            platform, business_name, run_id,
        ),
    )
    db.commit()


def _import_collection_file(db, user_id, uploaded_file):
    filename = (uploaded_file.filename or "").strip()
    extension = Path(filename).suffix.lower()
    source_type = "csv_import" if extension == ".csv" else "json_import" if extension == ".json" else "file_import"
    content = uploaded_file.read(MAX_IMPORT_BYTES + 1)
    run_id, _ = _create_collection_run(
        db, user_id=user_id, platform="multiple", business_name="",
        account_name=None, account_url=None, post_url=None,
        source_type=source_type,
    )

    try:
        records, errors = _read_import_records(content, extension, source_type)
    except ValueError as error:
        _finish_collection_run(
            db, run_id, status="failed", failed=1, error_summary=str(error)
        )
        flash(str(error), "error")
        return

    if not records:
        message = "; ".join(errors[:8]) or "No valid records were found in the file."
        _finish_collection_run(
            db, run_id, status="failed", failed=max(1, len(errors)),
            error_summary=message,
        )
        flash("Import failed: " + message, "error")
        return

    platforms = sorted({record["platform"] for record in records})
    businesses = sorted({record["business_name"] for record in records}, key=str.casefold)
    run_platform = platforms[0] if len(platforms) == 1 else "multiple"
    run_business = businesses[0] if len(businesses) == 1 else "Multiple businesses"
    db.execute(
        "UPDATE collection_runs SET platform = ?, business_name = ? WHERE id = ?",
        (run_platform, run_business, run_id),
    )

    posts_added = comments_added = duplicates = 0
    comment_ids = []
    record_ids = []
    for record in records:
        try:
            post_count, comment_count, duplicate_count, saved_ids, comment_id = _save_import_record(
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
        if comment_id:
            comment_ids.append(comment_id)

    db.commit()
    _, analysis_warning = _analyse_comment_ids(db, user_id, comment_ids)
    if analysis_warning:
        errors.append(analysis_warning)
    synced, sync_error = append_master_records(db, record_ids)
    if not synced:
        errors.append(
            "SQLite saved the records, but the master CSV could not be updated. "
            "Use Refresh Dataset to retry."
        )
    status = "completed" if not errors else "partial" if (posts_added + comments_added) else "failed"
    summary = "; ".join(errors[:8]) or None
    _finish_collection_run(
        db, run_id, status=status, posts=posts_added, comments=comments_added,
        successful=posts_added + comments_added, failed=len(errors),
        error_summary=summary, platform=run_platform, business_name=run_business,
    )
    message = (
        f"Imported {posts_added} posts and {comments_added} comments; "
        f"skipped {duplicates} duplicate records."
    )
    if errors:
        message += f" {len(errors)} row or processing issue(s): " + "; ".join(errors[:3])
        flash(message, "error" if not (posts_added + comments_added) else "info")
    else:
        flash(message, "success")


def _validate_public_posts(platform, posts, limit):
    """Clean provider output and discard records that do not meet storage rules."""

    from collectors.base import validate_social_url

    valid_posts = []
    warnings = []
    for index, post in enumerate(posts[:limit], start=1):
        try:
            post_url = str(post.post_url or "").strip()
            if not post_url or len(post_url) > 1000:
                raise ValueError("post URL is missing or too long")
            validate_social_url(platform, post_url, required=True)
            account_name = str(post.account_name or "").strip() or None
            if account_name and len(account_name) > 150:
                raise ValueError("account name exceeds 150 characters")
            caption = str(post.caption or "").strip() or None
            if caption and len(caption) > 10000:
                raise ValueError("caption exceeds 10,000 characters")
            post.external_id = str(post.external_id or "").strip()[:255] or None
            post.post_url = post_url
            post.account_name = account_name
            post.caption = caption
            post.published_at = _parse_optional_datetime(
                post.published_at, "published_at", f"Post {index}"
            )
            post.likes = _parse_optional_metric(post.likes, "likes", f"Post {index}")
            post.shares = _parse_optional_metric(post.shares, "shares", f"Post {index}")
            post.views = _parse_optional_metric(post.views, "views", f"Post {index}")
            post.comment_count = _parse_optional_metric(
                post.comment_count, "comment_count", f"Post {index}"
            )
            clean_comments = []
            for comment_index, comment in enumerate(post.comments or [], start=1):
                text = str(comment.text or "").strip()
                if not text:
                    continue
                if len(text) > 5000:
                    warnings.append(f"Post {index}, comment {comment_index}: comment text was too long and skipped.")
                    continue
                comment_id = str(comment.external_id or "").strip()
                if len(comment_id) > 255:
                    comment_id = ""
                try:
                    published_at = _parse_optional_datetime(
                        comment.published_at,
                        "published_at",
                        f"Post {index}, comment {comment_index}",
                    )
                except ValueError as error:
                    warnings.append(str(error) + " Comment skipped.")
                    continue
                comment.text = text
                comment.external_id = comment_id or None
                comment.published_at = published_at
                clean_comments.append(comment)
            post.comments = clean_comments
            valid_posts.append(post)
        except (AttributeError, TypeError, ValueError, CollectorError) as error:
            warnings.append(f"Post {index}: invalid provider record skipped ({error}).")
    if len(posts) > limit:
        warnings.append(f"The provider returned more than {limit} posts; extra posts were skipped.")
    return valid_posts, warnings


def _collect_public_data(db, user_id, form):
    platform = form.get("platform", "").strip().lower()
    business_name = form.get("business_name", "").strip()
    account_name = form.get("account_name", "").strip().lstrip("@")
    account_url = form.get("account_url", "").strip()
    post_url = form.get("post_url", "").strip()
    try:
        limit = int(form.get("collection_limit", "10"))
    except (TypeError, ValueError):
        limit = 0

    if platform not in SOCIAL_PLATFORMS:
        flash("Choose Facebook, Instagram, or TikTok.", "error")
        return
    if not business_name or len(business_name) > 150:
        flash("Enter a business or competitor name of up to 150 characters.", "error")
        return
    if len(account_name) > 150:
        flash("Enter a public username of up to 150 characters.", "error")
        return
    if len(account_url) > 1000 or len(post_url) > 1000:
        flash("Account and post URLs must be 1,000 characters or shorter.", "error")
        return

    source_type = f"{platform}_api"
    run_id, _ = _create_collection_run(
        db, user_id=user_id, platform=platform, business_name=business_name,
        account_name=account_name, account_url=account_url, post_url=post_url,
        source_type=source_type,
        collection_limit=limit if 1 <= limit <= MAX_COLLECTION_LIMIT else None,
    )
    try:
        if limit < 1 or limit > MAX_COLLECTION_LIMIT:
            raise CollectorError(
                f"Collection limit must be between 1 and {MAX_COLLECTION_LIMIT}."
            )
        if not account_url and not post_url:
            raise CollectorError("Enter a public account URL or public post URL.")
        from collectors.base import validate_social_url
        if account_url:
            validate_social_url(platform, account_url)
        if post_url:
            validate_social_url(platform, post_url)

        collector = get_collector(platform)
        batch = collector.collect(
            business_name=business_name,
            account_name=account_name,
            account_url=account_url,
            post_url=post_url,
            limit=limit,
        )
        valid_posts, validation_warnings = _validate_public_posts(
            platform, batch.posts, limit
        )
        batch.posts = valid_posts
        batch.warnings.extend(validation_warnings)
        posts_added = comments_added = duplicates = 0
        comment_ids = []
        record_ids = []
        collection_timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for post in batch.posts:
            post_id, inserted = _save_post_record(
                db,
                user_id=user_id,
                run_id=run_id,
                platform=platform,
                business_name=business_name,
                account_url=account_url,
                source_type=source_type,
                post={
                    "external_id": post.external_id,
                    "post_url": post.post_url,
                    "account_name": post.account_name or account_name,
                    "post_caption": post.caption,
                    "published_at": post.published_at,
                    "likes": post.likes,
                    "shares": post.shares,
                    "views": post.views,
                    "comment_count": post.comment_count,
                    "collected_at": collection_timestamp,
                },
            )
            if post_id:
                record_ids.append(post_id)
            posts_added += int(inserted)
            duplicates += int(not inserted)
            for public_comment in post.comments:
                comment_id, inserted_comment = _save_comment_record(
                    db,
                    user_id=user_id,
                    run_id=run_id,
                    platform=platform,
                    business_name=business_name,
                    account_name=post.account_name or account_name,
                    account_url=account_url,
                    post_url=post.post_url,
                    source_type=source_type,
                    comment={
                        "external_id": public_comment.external_id,
                        "comment_text": public_comment.text,
                        "published_at": public_comment.published_at,
                        "post_caption": post.caption,
                        "collected_at": collection_timestamp,
                    },
                )
                comments_added += int(inserted_comment)
                duplicates += int(not inserted_comment)
                if comment_id:
                    record_ids.append(comment_id)
                if comment_id:
                    comment_ids.append(comment_id)
        db.commit()
        _, analysis_warning = _analyse_comment_ids(db, user_id, comment_ids)
        warnings = list(batch.warnings)
        if analysis_warning:
            warnings.append(analysis_warning)
        if record_ids:
            synced, sync_error = append_master_records(db, record_ids)
            if not synced:
                warnings.append(
                    "Records were saved to SQLite, but the master CSV could not be updated. "
                    "Use Refresh Dataset to retry."
                )
        successful = posts_added + comments_added
        if not batch.posts:
            status = "failed"
            failures = 1
            warnings = warnings or ["The provider returned no posts."]
        elif warnings:
            status = "partial"
            failures = max(1, len(warnings))
        else:
            status = "completed"
            failures = 0
        _finish_collection_run(
            db, run_id, status=status, posts=posts_added,
            comments=comments_added, successful=successful, failed=failures,
            error_summary="; ".join(warnings),
        )
        if status == "failed":
            flash("Collection did not retrieve usable data: " + "; ".join(warnings[:3]), "error")
        elif status == "partial":
            flash(
                f"Saved {posts_added} posts and {comments_added} comments; "
                f"skipped {duplicates} duplicates. " + "; ".join(warnings[:3]),
                "info",
            )
        else:
            flash(
                f"Saved {posts_added} posts and {comments_added} comments; "
                f"skipped {duplicates} duplicates.",
                "success",
            )
    except CollectorUnavailable as error:
        db.rollback()
        _finish_collection_run(
            db, run_id, status="unavailable", failed=1,
            error_summary=str(error),
        )
        flash(str(error), "error")
    except CollectorError as error:
        db.rollback()
        _finish_collection_run(
            db, run_id, status="failed", failed=1,
            error_summary=str(error),
        )
        flash(str(error), "error")
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Public social collection could not be saved")
        _finish_collection_run(
            db, run_id, status="failed", failed=1,
            error_summary="Data could not be saved to the database.",
        )
        flash("Collection could not be saved. Please try again.", "error")
    except Exception:
        db.rollback()
        app.logger.exception("Unexpected public collection error")
        _finish_collection_run(
            db, run_id, status="failed", failed=1,
            error_summary="An unexpected collector error occurred.",
        )
        flash("Collection failed unexpectedly. Check the server log for details.", "error")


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
    terms_accepted = request.form.get("terms") == "on"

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

    if not terms_accepted:
        flash(
            "Please accept the Terms and Conditions.",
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

    business_rows = db.execute(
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
    business_options = [row["business_name"] for row in business_rows]
    businesses_by_key = {name.casefold(): name for name in business_options}

    valid_ranges = {"today", "7", "30", "all", "custom"}
    default_range = preferences.get("dashboard_date_range", "7")
    if default_range not in valid_ranges:
        default_range = "7"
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
    if selected_platform not in {"", "facebook", "instagram", "tiktok"}:
        selected_platform = ""

    raw_business = request.args.get("business", "").strip()
    selected_business = businesses_by_key.get(raw_business.casefold(), "")

    selected_sentiment = request.args.get("sentiment", "").strip().lower()
    if selected_sentiment not in {
        "", "positive", "negative", "neutral", "unanalysed"
    }:
        selected_sentiment = ""

    conditions = ["sm.user_id = ?"]
    params = [user_id]
    if filter_start:
        conditions.append("DATE(sm.collected_at) >= DATE(?)")
        params.append(filter_start.isoformat())
    if filter_end:
        conditions.append("DATE(sm.collected_at) <= DATE(?)")
        params.append(filter_end.isoformat())
    if selected_platform:
        conditions.append("LOWER(TRIM(sm.platform)) = ?")
        params.append(selected_platform)
    if selected_business:
        conditions.append(
            """LOWER(TRIM(COALESCE(
                NULLIF(TRIM(sm.business_name), ''),
                NULLIF(TRIM(sm.competitor_name), '')
            ))) = LOWER(TRIM(?))"""
        )
        params.append(selected_business)
    if selected_sentiment == "unanalysed":
        conditions.append("sa.social_media_data_id IS NULL")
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
            COALESCE(
                NULLIF(TRIM(sm.business_name), ''),
                NULLIF(TRIM(sm.competitor_name), '')
            ) AS business_name,
            sm.account_name,
            sm.comment_text,
            sm.post_url,
            COALESCE(sm.likes, 0) AS likes,
            COALESCE(sm.shares, 0) AS shares,
            COALESCE(sm.views, 0) AS views,
            DATE(sm.collected_at) AS collected_date,
            LOWER(TRIM(sa.sentiment)) AS sentiment
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE {' AND '.join(conditions)}
        ORDER BY DATE(sm.collected_at), sm.id
        """,
        params,
    ).fetchall()

    def metric_int(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    sentiment_names = ("positive", "negative", "neutral")
    sentiment_counts = {name: 0 for name in sentiment_names}
    platform_labels = {
        "facebook": "Facebook",
        "instagram": "Instagram",
        "tiktok": "TikTok",
    }
    platform_groups = {}
    business_groups = {}
    business_sentiment = {}
    sentiment_platform = {
        name: {sentiment: 0 for sentiment in sentiment_names}
        for name in platform_labels
    }
    distinct_posts = set()
    filtered_businesses = set()
    total_comments = total_likes = total_shares = total_views = 0
    timeline = {}
    content_groups = {}

    def group_metrics(group):
        return group.setdefault("metrics", {
            "comments": 0, "likes": 0, "shares": 0, "views": 0,
        })

    for row in records:
        platform = row["platform"] or ""
        business = (row["business_name"] or "").strip()
        comment = (row["comment_text"] or "").strip()
        post_url = (row["post_url"] or "").strip()
        likes = metric_int(row["likes"])
        shares = metric_int(row["shares"])
        views = metric_int(row["views"])
        sentiment = row["sentiment"]
        comment_count = int(bool(comment))

        total_comments += comment_count
        total_likes += likes
        total_shares += shares
        total_views += views
        if post_url:
            distinct_posts.add(post_url)
        if business:
            filtered_businesses.add(business)

        if sentiment in sentiment_counts:
            sentiment_counts[sentiment] += 1
            if platform in sentiment_platform:
                sentiment_platform[platform][sentiment] += 1

        platform_group = platform_groups.setdefault(platform, {
            "business_name": platform_labels.get(platform, platform.title()),
            "metrics": {"comments": 0, "likes": 0, "shares": 0, "views": 0},
        })
        business_label = business or "Unassigned"
        business_group = business_groups.setdefault(business_label, {
            "business_name": business_label,
            "metrics": {"comments": 0, "likes": 0, "shares": 0, "views": 0},
        })
        for group in (platform_group, business_group):
            metrics = group_metrics(group)
            metrics["comments"] += comment_count
            metrics["likes"] += likes
            metrics["shares"] += shares
            metrics["views"] += views

        if sentiment in sentiment_names:
            business_sentiment.setdefault(
                business_label,
                {name: 0 for name in sentiment_names},
            )[sentiment] += 1

        collected_date = row["collected_date"]
        try:
            date_value = datetime.strptime(collected_date, "%Y-%m-%d").date()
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

        content_key = (
            (post_url, platform, business_label)
            if post_url else (f"record:{row['id']}", platform, business_label)
        )
        content = content_groups.setdefault(content_key, {
            "platform": platform_labels.get(platform, platform.title() or "—"),
            "business_name": business_label,
            "post_url": post_url,
            "post_info": (row["account_name"] or "").strip()
                or comment[:160]
                or "No post details recorded",
            "comments": 0,
            "likes": 0,
            "shares": 0,
            "views": 0,
            "sentiments": {name: 0 for name in sentiment_names},
        })
        content["comments"] += comment_count
        content["likes"] += likes
        content["shares"] += shares
        content["views"] += views
        if sentiment in sentiment_names:
            content["sentiments"][sentiment] += 1

    total_sentiment = sum(sentiment_counts.values())
    sentiment_percentages = {
        name: round(count / total_sentiment * 100, 1) if total_sentiment else 0
        for name, count in sentiment_counts.items()
    }

    platform_order = ("facebook", "instagram", "tiktok")
    platform_performance = [
        {
            "platform": platform_labels[platform],
            **platform_groups.get(platform, {"metrics": {
                "comments": 0, "likes": 0, "shares": 0, "views": 0,
            }})["metrics"],
        }
        for platform in platform_order
    ]
    engagement_by_platform = [
        {
            "platform": platform_labels[platform],
            "engagement": (
                platform_groups.get(platform, {"metrics": {}})["metrics"].get("likes", 0)
                + platform_groups.get(platform, {"metrics": {}})["metrics"].get("shares", 0)
                + platform_groups.get(platform, {"metrics": {}})["metrics"].get("comments", 0)
            ),
        }
        for platform in platform_order
    ]

    trend_labels = sorted(timeline)
    engagement_trend = [timeline[label]["engagement"] for label in trend_labels]
    sentiment_trend = {
        sentiment: [timeline[label][sentiment] for label in trend_labels]
        for sentiment in sentiment_names
    }
    sentiment_trend_by_platform = {
        platform: {
            sentiment: [
                timeline[label]["platforms"].get(
                    platform, {name: 0 for name in sentiment_names}
                )[sentiment]
                for label in trend_labels
            ]
            for sentiment in sentiment_names
        }
        for platform in platform_labels
    }
    sentiment_trend_points = sum(
        1 for label in trend_labels
        if sum(timeline[label][sentiment] for sentiment in sentiment_names) > 0
    )

    competitor_rows = sorted(
        business_groups.values(),
        key=lambda group: (
            group["metrics"]["likes"] + group["metrics"]["shares"]
            + group["metrics"]["comments"]
        ),
        reverse=True,
    )
    competitor_names = [
        row["business_name"] for row in competitor_rows
        if row["business_name"] != "Unassigned"
    ]
    competitor_engagement = [
        row["metrics"]["likes"] + row["metrics"]["shares"]
        + row["metrics"]["comments"]
        for row in competitor_rows
        if row["business_name"] != "Unassigned"
    ]
    competitor_comments = [
        row["metrics"]["comments"] for row in competitor_rows
        if row["business_name"] != "Unassigned"
    ]
    competitor_likes = [
        row["metrics"]["likes"] for row in competitor_rows
        if row["business_name"] != "Unassigned"
    ]
    competitor_shares = [
        row["metrics"]["shares"] for row in competitor_rows
        if row["business_name"] != "Unassigned"
    ]
    competitor_sentiment = [
        {
            "business": name,
            **business_sentiment.get(name, {value: 0 for value in sentiment_names}),
        }
        for name in competitor_names
    ]
    competitor_data = []
    for row in competitor_rows:
        business_name = row["business_name"]
        if business_name == "Unassigned":
            continue
        metrics = row["metrics"]
        sentiment_values = business_sentiment.get(
            business_name, {name: 0 for name in sentiment_names}
        )
        competitor_data.append({
            "business": business_name,
            "engagement": (
                metrics["likes"] + metrics["shares"] + metrics["comments"]
            ),
            "comments": metrics["comments"],
            "likes": metrics["likes"],
            "shares": metrics["shares"],
            "positive": sentiment_values["positive"],
            "negative": sentiment_values["negative"],
            "neutral": sentiment_values["neutral"],
        })

    top_content = []
    for item in content_groups.values():
        item["engagement"] = item["likes"] + item["shares"] + item["comments"]
        scored_sentiments = sorted(
            item["sentiments"].items(), key=lambda pair: pair[1], reverse=True
        )
        if not scored_sentiments or scored_sentiments[0][1] == 0:
            item["sentiment"] = "Not analysed"
        elif (len(scored_sentiments) > 1
                and scored_sentiments[0][1] == scored_sentiments[1][1]):
            item["sentiment"] = "Mixed"
        else:
            item["sentiment"] = scored_sentiments[0][0].title()
        top_content.append(item)
    top_content.sort(key=lambda item: item["engagement"], reverse=True)
    top_content = top_content[:10]

    dashboard_insights = []
    platform_with_data = [
        (row["platform"], row["engagement"])
        for row in engagement_by_platform
        if row["engagement"] > 0
    ]
    if platform_with_data:
        leader, value = max(platform_with_data, key=lambda item: item[1])
        dashboard_insights.append({
            "title": "Leading platform",
            "text": f"{leader} has the highest recorded engagement ({value:,}).",
        })
    if competitor_names:
        named_competitors = [
            row for row in competitor_rows
            if row["business_name"] != "Unassigned"
        ]
        leader = named_competitors[0]
        value = (leader["metrics"]["likes"] + leader["metrics"]["shares"]
                 + leader["metrics"]["comments"])
        dashboard_insights.append({
            "title": "Business with highest engagement",
            "text": f"{leader['business_name']} leads the current comparison ({value:,}).",
        })
    if total_sentiment:
        common_count = max(sentiment_counts.values())
        common_names = [
            name for name, count in sentiment_counts.items()
            if count == common_count
        ]
        if len(common_names) == 1:
            dashboard_insights.append({
                "title": "Most common sentiment",
                "text": f"{common_names[0].title()} is most common ({common_count:,} comments).",
            })
        else:
            dashboard_insights.append({
                "title": "Most common sentiment",
                "text": f"{' and '.join(name.title() for name in common_names)} are tied at {common_count:,} each.",
            })
        platform_negative = [
            (platform_labels[name], values["negative"])
            for name, values in sentiment_platform.items()
            if values["negative"] > 0
        ]
        if platform_negative:
            name, count = max(platform_negative, key=lambda item: item[1])
            dashboard_insights.append({
                "title": "Most negative feedback",
                "text": f"{name} has the highest negative comment count ({count:,}).",
            })
    if len(engagement_trend) >= 2:
        first_value, last_value = engagement_trend[0], engagement_trend[-1]
        direction = (
            "increased" if last_value > first_value
            else "decreased" if last_value < first_value
            else "held steady"
        )
        dashboard_insights.append({
            "title": "Engagement over time",
            "text": f"Recorded engagement {direction} from {first_value:,} to {last_value:,} across the selected periods.",
        })
    if not dashboard_insights:
        dashboard_insights.append({
            "title": "More data needed",
            "text": "Collect more dated comments and engagement records to generate reliable comparisons.",
        })

    if selected_range == "all":
        date_bounds = db.execute(
            """SELECT MIN(DATE(collected_at)), MAX(DATE(collected_at))
               FROM social_media_data WHERE user_id = ?""",
            (user_id,),
        ).fetchone()
        if not selected_start:
            selected_start = date_bounds[0] or ""
        if not selected_end:
            selected_end = date_bounds[1] or ""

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
        total_posts_collected=len(distinct_posts),
        total_comments=total_comments,
        total_likes=total_likes,
        total_shares=total_shares,
        total_views=total_views,
        total_businesses=len(filtered_businesses),
        sentiment_counts=sentiment_counts,
        sentiment_percentages=sentiment_percentages,
        sentiment_total=total_sentiment,
        sentiment_by_platform=sentiment_platform,
        sentiment_trend=sentiment_trend,
        sentiment_trend_by_platform=sentiment_trend_by_platform,
        sentiment_trend_available=(
            sentiment_trend_points >= 2
        ),
        trend_labels=trend_labels,
        engagement_trend=engagement_trend,
        trend_period=period,
        platform_performance=platform_performance,
        engagement_by_platform=engagement_by_platform,
        competitor_names=competitor_names,
        competitor_engagement=competitor_engagement,
        competitor_comments=competitor_comments,
        competitor_likes=competitor_likes,
        competitor_shares=competitor_shares,
        competitor_sentiment=competitor_sentiment,
        competitor_data=competitor_data,
        top_content=top_content,
        dashboard_insights=dashboard_insights,
        dashboard_filters=dashboard_filters,
        business_options=business_options,
        has_dashboard_data=bool(records),
    )


@app.route("/data-collection", methods=["GET", "POST"])
@login_required
def data_collection():
    db = get_db()

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "refresh_master":
            records_refreshed, refresh_error = refresh_master_dataset(db)
            if refresh_error:
                flash("Master CSV refresh failed. SQLite data was preserved.", "error")
            else:
                flash(
                    f"Master CSV refreshed from SQLite ({records_refreshed} records).",
                    "success",
                )
            return redirect(url_for("data_collection"))

        if action in {"import_file", "import_csv"}:
            uploaded_file = request.files.get("data_file") or request.files.get("csv_file")
            if not uploaded_file or not uploaded_file.filename:
                flash("Choose a CSV or JSON file to import.", "error")
            else:
                _import_collection_file(db, session["user_id"], uploaded_file)
            return redirect(url_for("data_collection"))

        if action == "collect_public":
            _collect_public_data(db, session["user_id"], request.form)
            return redirect(url_for("data_collection"))

        platform = request.form.get("platform", "").strip().lower()
        competitor_name = request.form.get(
            "competitor_name", ""
        ).strip()
        comment_text = request.form.get("comment_text", "").strip()

        allowed_platforms = {"instagram", "tiktok", "facebook"}

        if platform not in allowed_platforms:
            flash("Please select a valid social media platform.", "error")
            return redirect(url_for("data_collection"))

        if not competitor_name or len(competitor_name) > 150:
            flash("Enter a valid competitor name.", "error")
            return redirect(url_for("data_collection"))

        if not comment_text or len(comment_text) > 5000:
            flash("Enter a comment of up to 5000 characters.", "error")
            return redirect(url_for("data_collection"))

        try:
            likes = _parse_optional_metric(request.form.get("likes"), "Likes")
            shares = _parse_optional_metric(request.form.get("shares"), "Shares")
            views = _parse_optional_metric(request.form.get("views"), "Views")
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("data_collection"))

        cursor = db.execute(
            """
            INSERT INTO social_media_data (
                user_id,
                platform,
                competitor_name,
                business_name,
                record_type,
                source_type,
                comment_text,
                likes,
                shares,
                views,
                collected_at
            )
            VALUES (?, ?, ?, ?, 'comment', 'manual', ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                platform,
                competitor_name,
                competitor_name,
                comment_text,
                likes,
                shares,
                views,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

        db.commit()

        _, analysis_warning = _analyse_comment_ids(
            db, session["user_id"], [cursor.lastrowid]
        )
        synced, sync_error = append_master_records(db, [cursor.lastrowid])

        if not synced:
            flash(
                "Comment was saved to SQLite, but the master CSV could not be updated. "
                "Use Refresh Dataset to retry.",
                "error",
            )
        else:
            flash(
                "Comment saved successfully."
                + (f" {analysis_warning}" if analysis_warning else " Sentiment was analyzed."),
                "info" if analysis_warning else "success",
            )
        return redirect(url_for("data_collection"))


    if not MASTER_DATASET_PATH.exists():
        _, initialization_error = refresh_master_dataset(db)
        if initialization_error:
            app.logger.error("Initial master CSV creation failed: %s", initialization_error)
    master_integrity, master_integrity_message = check_master_csv_integrity(db)
    master_stats = get_user_master_stats(db, session["user_id"])
    master_preview = [
        _serialize_master_row(row)
        for row in _master_csv_rows_from_db(db, user_id=session["user_id"])[-25:][::-1]
    ]

    comments = db.execute(
        """
        SELECT
            sm.id,
            sm.platform,
            COALESCE(
                NULLIF(TRIM(sm.business_name), ''),
                sm.competitor_name
            ) AS business_name,
            sm.competitor_name,
            sm.business_type,
            sm.account_name,
            sm.account_url,
            sm.post_url,
            sm.record_type,
            sm.external_id,
            sm.post_caption,
            sm.published_at,
            sm.comment_text,
            sm.source_type,
            sm.likes,
            sm.shares,
            sm.views,
            sm.comment_count,
            sm.collected_at,
            sa.sentiment
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
        ORDER BY sm.id DESC
        """,
        (session["user_id"],),
    ).fetchall()

    summary = db.execute(
        """
        SELECT
                COUNT(sm.comment_text) AS total_comments,
            COUNT(DISTINCT platform) AS platforms_covered,
                COUNT(DISTINCT LOWER(TRIM(COALESCE(
                    NULLIF(business_name, ''), competitor_name
                ))))
                AS competitors_tracked,
                COUNT(DISTINCT NULLIF(TRIM(post_url), '')) AS total_posts,
            SUM(
                CASE
                    WHEN sm.record_type = 'comment'
                         AND TRIM(COALESCE(sm.comment_text, '')) <> ''
                         AND sa.social_media_data_id IS NULL THEN 1
                    ELSE 0
                END
            ) AS pending_analysis
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
        """,
        (session["user_id"],),
    ).fetchone()

    collection_history = db.execute(
        """SELECT id, platform, business_name, source_type, started_at,
                  posts_collected, comments_collected, successful_records,
                  failed_records, status, error_summary
           FROM collection_runs
           WHERE user_id = ?
           ORDER BY id DESC
           LIMIT 30""",
        (session["user_id"],),
    ).fetchall()

    return render_template(
        "dashboard.html",
        active_page="collection",
        page_title="Data Collection",
        comments=comments,
        summary=summary,
        summary_total=summary["total_comments"],
        summary_platforms=summary["platforms_covered"],
        summary_competitors=summary["competitors_tracked"],
        summary_pending=summary["pending_analysis"] or 0,
        summary_posts=summary["total_posts"] or 0,
        collection_history=collection_history,
        collection_capabilities=platform_capabilities(),
        master_dataset_filename=MASTER_DATASET_PATH.name,
        master_integrity=master_integrity,
        master_integrity_message=master_integrity_message,
        master_stats=master_stats,
        master_preview=master_preview,
    )


# ==========================================
# EDIT A SAVED SOCIAL MEDIA COMMENT
# ==========================================

@app.route("/data-collection/<int:comment_id>/edit", methods=["POST"])
@login_required
def edit_collected_comment(comment_id):
    db = get_db()

    # Only allow editing a record owned by the logged-in user.
    comment = db.execute(
        """
        SELECT id
        FROM social_media_data
        WHERE id = ? AND user_id = ?
        """,
        (comment_id, session["user_id"]),
    ).fetchone()

    if comment is None:
        flash("Comment not found or access denied.", "error")
        return redirect(url_for("data_collection"))

    platform = request.form.get("platform", "").strip().lower()
    competitor_name = request.form.get("competitor_name", "").strip()
    comment_text = request.form.get("comment_text", "").strip()

    allowed_platforms = {"instagram", "tiktok", "facebook"}

    if platform not in allowed_platforms:
        flash("Please select a valid social media platform.", "error")
        return redirect(url_for("data_collection"))

    if not competitor_name or len(competitor_name) > 150:
        flash("Enter a valid competitor name.", "error")
        return redirect(url_for("data_collection"))

    if not comment_text or len(comment_text) > 5000:
        flash("Enter a comment of up to 5000 characters.", "error")
        return redirect(url_for("data_collection"))

    try:
        likes = _parse_optional_metric(request.form.get("likes"), "Likes")
        shares = _parse_optional_metric(request.form.get("shares"), "Shares")
        views = _parse_optional_metric(request.form.get("views"), "Views")
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("data_collection"))

    db.execute(
        """
        UPDATE social_media_data
        SET platform = ?,
            competitor_name = ?,
            business_name = ?,
            comment_text = ?,
            likes = ?,
            shares = ?,
            views = ?
        WHERE id = ? AND user_id = ?
        """,
        (
            platform,
            competitor_name,
            competitor_name,
            comment_text,
            likes,
            shares,
            views,
            comment_id,
            session["user_id"],
        ),
    )

    db.commit()
    synced, sync_error = append_master_records(db, [comment_id])
    if synced:
        flash("Comment updated successfully.", "success")
    else:
        flash(
            "Comment was updated in SQLite, but the master CSV could not be updated. "
            "Use Refresh Dataset to retry.",
            "error",
        )
    return redirect(url_for("data_collection"))


# ==========================================
# DELETE A SAVED SOCIAL MEDIA COMMENT
# ==========================================

@app.route("/data-collection/<int:comment_id>/delete", methods=["POST"])
@login_required
def delete_collected_comment(comment_id):
    db = get_db()

    cursor = db.execute(
        """
        DELETE FROM social_media_data
        WHERE id = ? AND user_id = ?
        """,
        (comment_id, session["user_id"]),
    )

    db.commit()

    if cursor.rowcount:
        _, refresh_error = refresh_master_dataset(db)
        if refresh_error:
            flash(
                "Comment was deleted from SQLite, but the master CSV could not be refreshed. "
                "Use Refresh Dataset to retry.",
                "error",
            )
        else:
            flash("Comment deleted successfully.", "success")
    else:
        flash("Comment not found or access denied.", "error")

    return redirect(url_for("data_collection"))


@app.route("/data-collection/export")
@login_required
def export_collected_comments():
    db = get_db()

    comments = db.execute(
        """
        SELECT
            sm.platform,
            COALESCE(NULLIF(TRIM(sm.business_name), ''), sm.competitor_name) AS business_name,
            sm.business_type,
            sm.account_name,
            sm.account_url,
            sm.post_url,
            sm.record_type,
            sm.external_id,
            sm.post_caption,
            sm.comment_text,
            sm.published_at,
            sm.likes,
            sm.shares,
            sm.views,
            sm.comment_count,
            sm.collected_at,
            sm.source_type,
            sa.sentiment
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
        ORDER BY sm.id DESC
        """,
        (session["user_id"],),
    ).fetchall()

    output = io.StringIO(newline="")
    writer = csv.writer(output)

    writer.writerow([
        "platform", "business_name", "business_type", "account_name",
        "account_url", "post_url", "record_type", "external_id",
        "post_caption", "comment_text", "published_at", "likes", "shares",
        "views", "comment_count", "collected_at", "source_type", "sentiment",
    ])

    for comment in comments:
        writer.writerow([
            comment[field]
            for field in (
                "platform", "business_name", "business_type", "account_name",
                "account_url", "post_url", "record_type", "external_id",
                "post_caption", "comment_text", "published_at", "likes",
                "shares", "views", "comment_count", "collected_at",
                "source_type", "sentiment",
            )
        ])

    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = (
        'attachment; filename="socialbench_collection_export.csv"'
    )

    return response


@app.route("/data-collection/master.csv")
@login_required
def download_master_dataset():
    """Download the signed-in user's view of the shared master dataset."""

    db = get_db()
    rows = _master_csv_rows_from_db(db, user_id=session["user_id"])
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=MASTER_DATASET_COLUMNS)
    writer.writeheader()
    writer.writerows(_serialize_master_row(row) for row in rows)
    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = (
        'attachment; filename="socialbench_master_dataset.csv"'
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/data-collection/import-preview", methods=["POST"])
@login_required
def preview_collection_import():
    uploaded_file = request.files.get("data_file")
    filename = (uploaded_file.filename or "").strip() if uploaded_file else ""
    if not filename:
        return jsonify({"error": "Choose a CSV or JSON file first."}), 400

    extension = Path(filename).suffix.lower()
    source_type = "csv_import" if extension == ".csv" else "json_import" if extension == ".json" else "file_import"
    try:
        records, errors = _read_import_records(
            uploaded_file.read(MAX_IMPORT_BYTES + 1), extension, source_type
        )
    except ValueError as error:
        return jsonify({"error": str(error), "valid_count": 0, "errors": []}), 400

    preview_fields = (
        "platform", "business_name", "account_name", "post_url",
        "post_caption", "comment_text", "published_at", "likes",
        "shares", "views", "comment_count",
    )
    return jsonify({
        "valid_count": len(records),
        "error_count": len(errors),
        "errors": errors[:20],
        "preview": [
            {field: record.get(field) for field in preview_fields}
            for record in records[:10]
        ],
    })


@app.route("/data-collection/template")
@login_required
def download_csv_template():
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    writer.writerow([
        "platform", "business_name", "business_type", "account_name",
        "account_url", "post_url", "post_external_id", "external_id",
        "post_caption", "comment_text", "published_at", "likes", "shares",
        "views", "comment_count", "collected_at", "sentiment",
    ])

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
        """
        SELECT
            sm.id,
            sm.platform,
            sm.competitor_name,
            sm.comment_text,
            sm.likes,
            sm.shares,
            sm.views,
            sm.collected_at,
            sa.sentiment
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
          AND sm.record_type = 'comment'
          AND TRIM(COALESCE(sm.comment_text, '')) <> ''
        ORDER BY sm.id DESC
        """,
        (user_id,),
    ).fetchall()

    # Calculate confidence scores when the model supports probabilities.
    confidence_by_id = {}

    model_path = BASE_DIR / "sentiment_model_cafe.joblib"

    if model_path.exists() and rows:
        try:
            model = joblib.load(model_path)

            if hasattr(model, "predict_proba"):
                comment_texts = [
                    row["comment_text"] or ""
                    for row in rows
                ]

                probabilities = model.predict_proba(comment_texts)
                model_classes = [
                    str(label).strip().lower()
                    for label in model.classes_
                ]

                for row, probability_row in zip(rows, probabilities):
                    saved_sentiment = (
                        row["sentiment"] or ""
                    ).strip().lower()

                    if saved_sentiment in model_classes:
                        class_index = model_classes.index(
                            saved_sentiment
                        )

                        confidence_by_id[row["id"]] = round(
                            float(probability_row[class_index]) * 100,
                            1,
                        )

        except Exception:
            app.logger.exception(
                "Could not calculate sentiment confidence scores"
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
    )


@app.route("/sentiment-analysis/analyze", methods=["POST"])
@login_required
def analyze_sentiment():
    db = get_db()
    user_id = session["user_id"]
    analyzed, error = _analyse_comment_ids(db, user_id)
    comment_ids = [
        row["id"] for row in db.execute(
            """SELECT sm.id FROM social_media_data AS sm
               INNER JOIN sentiment_analysis AS sa
                 ON sa.social_media_data_id = sm.id
               WHERE sm.user_id = ? AND sm.record_type = 'comment'""",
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
            f"Sentiment analysis completed for {analyzed} comments."
            + (" The master CSV needs a refresh." if not synced else ""),
            "info" if not synced else "success",
        )
    else:
        flash(
            "No unanalyzed comments found. Collect or save new comments first."
            + (" The master CSV needs a refresh." if not synced else ""),
            "info",
        )

    return redirect(url_for("sentiment_analysis"))



@app.route("/competitor-benchmarking")
@login_required
def competitor_benchmarking():
    db = get_db()
    user_id = session["user_id"]

    # Retrieve real engagement data from the database.
    rows = db.execute(
        """
        SELECT
            COALESCE(
                NULLIF(TRIM(business_name), ''),
                competitor_name
            ) AS business_name,
            LOWER(TRIM(platform)) AS platform,
            COUNT(CASE WHEN record_type = 'comment'
                       AND TRIM(COALESCE(comment_text, '')) <> ''
                       THEN 1 END) AS total_comments,
            COALESCE(SUM(likes), 0) AS total_likes,
            COALESCE(SUM(shares), 0) AS total_shares,
            COALESCE(SUM(views), 0) AS total_views
        FROM social_media_data
        WHERE user_id = ?
        GROUP BY
            COALESCE(
                NULLIF(TRIM(business_name), ''),
                competitor_name
            ),
            LOWER(TRIM(platform))
        ORDER BY business_name, platform
        """,
        (user_id,)
    ).fetchall()

    # Supported social media platforms.
    platforms = ["instagram", "tiktok", "facebook"]

    # Prepare business names.
    business_names = sorted({
        row["business_name"]
        for row in rows
        if row["business_name"]
    })

    # Prepare actual chart datasets.
    colors = [
        "#762633",
        "#718b5d",
        "#e5b66e",
        "#8c6575",
        "#657b8c"
    ]

    chart_datasets = []

    for index, business in enumerate(business_names):
        platform_values = {
            platform: 0 for platform in platforms
        }

        for row in rows:
            if row["business_name"] == business:
                if row["platform"] in platform_values:
                    platform_values[row["platform"]] += (
                        row["total_likes"] + row["total_shares"]
                    )

        chart_datasets.append({
            "label": business,
            "data": [
                platform_values[platform]
                for platform in platforms
            ],
            "backgroundColor": colors[index % len(colors)]
        })

    # Calculate overall summary figures.
    total_comments = sum(
        row["total_comments"] for row in rows
    )

    total_likes = sum(
        row["total_likes"] for row in rows
    )

    total_shares = sum(
        row["total_shares"] for row in rows
    )

    total_views = sum(
        row["total_views"] for row in rows
    )

    total_interactions = total_likes + total_shares

    # Calculate engagement totals for each social media platform.
    platform_summary = []

    platform_names = {
        "instagram": "Instagram",
        "tiktok": "TikTok",
        "facebook": "Facebook"
    }

    for platform, display_name in platform_names.items():
        platform_rows = [
            row for row in rows
            if row["platform"] == platform
        ]

        comments = sum(
            row["total_comments"] for row in platform_rows
        )

        likes = sum(
            row["total_likes"] for row in platform_rows
        )

        shares = sum(
            row["total_shares"] for row in platform_rows
        )

        platform_summary.append({
            "platform": platform,
            "name": display_name,
            "comments": comments,
            "likes": likes,
            "shares": shares,
            "interactions": likes + shares
        })

    platforms_covered = len({
        row["platform"] for row in rows
    })

    return render_template(
        "dashboard.html",
        active_page="competitors",
        page_title="Competitor Benchmarking",

        competitor_rows=rows,
        competitor_businesses=business_names,
        competitor_platforms=platforms,
        competitor_platform_summary=platform_summary,

        competitor_chart_datasets=chart_datasets,

        competitor_total_comments=total_comments,
        competitor_total_likes=total_likes,
        competitor_total_shares=total_shares,
        competitor_total_views=total_views,
        competitor_total_interactions=total_interactions,

        competitor_business_count=len(business_names),
        competitor_platform_count=platforms_covered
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
    selected_business = request.args.get(
        "business", defaults["default_business"]
    ).strip()

    allowed_ranges = {"all", "7", "30", "90", "custom"}
    allowed_platforms = {"", "instagram", "tiktok", "facebook"}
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

        filter_conditions.append("DATE(sm.collected_at) >= DATE(?)")
        filter_conditions.append("DATE(sm.collected_at) <= DATE(?)")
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
                "DATE(sm.collected_at) >= DATE(?)"
            )
            filter_params.append(selected_start)

        if selected_end:
            filter_conditions.append(
                "DATE(sm.collected_at) <= DATE(?)"
            )
            filter_params.append(selected_end)

    if selected_platform:
        filter_conditions.append("LOWER(sm.platform) = ?")
        filter_params.append(selected_platform)

    if selected_business:
        filter_conditions.append(
            """LOWER(TRIM(COALESCE(
                NULLIF(TRIM(sm.business_name), ''),
                sm.competitor_name
            ))) = LOWER(TRIM(?))"""
        )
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
            COALESCE(
                NULLIF(TRIM(sm.business_name), ''),
                sm.competitor_name
            ) AS business_name,
            LOWER(sm.platform) AS platform,
            COUNT(CASE WHEN sm.record_type = 'comment'
                       AND TRIM(COALESCE(sm.comment_text, '')) <> ''
                       THEN 1 END) AS total_comments,
            SUM(COALESCE(sm.likes, 0)) AS total_likes,
            SUM(COALESCE(sm.shares, 0)) AS total_shares,
            SUM(COALESCE(sm.views, 0)) AS total_views,
            SUM(
                CASE WHEN sm.record_type = 'comment'
                          AND LOWER(COALESCE(sa.sentiment, '')) = 'positive'
                THEN 1 ELSE 0 END
            ) AS positive,
            SUM(
                CASE WHEN sm.record_type = 'comment'
                          AND LOWER(COALESCE(sa.sentiment, '')) = 'negative'
                THEN 1 ELSE 0 END
            ) AS negative,
            SUM(
                CASE WHEN sm.record_type = 'comment'
                          AND LOWER(COALESCE(sa.sentiment, '')) = 'neutral'
                THEN 1 ELSE 0 END
            ) AS neutral
        FROM social_media_data AS sm
        LEFT JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE {" AND ".join(filter_conditions)}
        GROUP BY
            COALESCE(
                NULLIF(TRIM(sm.business_name), ''),
                sm.competitor_name
            ),
            LOWER(sm.platform)
        ORDER BY business_name, platform
        """,
        filter_params
    ).fetchall()

    report_rows = [dict(row) for row in rows]

    total_comments = sum(r["total_comments"] for r in report_rows)
    total_likes = sum(r["total_likes"] for r in report_rows)
    total_shares = sum(r["total_shares"] for r in report_rows)
    total_views = sum(r["total_views"] for r in report_rows)

    sentiment_totals = {
        "positive": sum(r["positive"] for r in report_rows),
        "negative": sum(r["negative"] for r in report_rows),
        "neutral": sum(r["neutral"] for r in report_rows),
    }

    analyzed_comments = sum(sentiment_totals.values())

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
    business_options = [row["business_name"] for row in business_option_rows]

    platform_names = ["instagram", "tiktok", "facebook"]

    platform_summary = []

    for platform in platform_names:
        platform_rows = [
            r for r in report_rows if r["platform"] == platform
        ]

        comments = sum(r["total_comments"] for r in platform_rows)
        likes = sum(r["total_likes"] for r in platform_rows)
        shares = sum(r["total_shares"] for r in platform_rows)
        views = sum(r["total_views"] for r in platform_rows)

        platform_summary.append({
            "platform": platform.title(),
            "comments": comments,
            "likes": likes,
            "shares": shares,
            "views": views,
            "interactions": likes + shares,
        })

    # ==========================================
    # SMART INSIGHTS
    # ==========================================

    insights = []

    if total_comments == 0:
        insights.append({
            "kind": "info",
            "title": "No data available yet",
            "text": "Collect social media comments to generate performance insights."
        })

    else:
        # Find the platform with the highest interactions.
        active_platforms = [
            item for item in platform_summary
            if item["comments"] > 0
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
                    f"{top_platform['platform']} has the highest "
                    f"engagement with {top_platform['interactions']:,} "
                    "total interactions."
                )
            })

        # Analyse sentiment distribution.
        if analyzed_comments > 0:
            positive_percentage = (
                sentiment_totals["positive"] / analyzed_comments
            ) * 100

            negative_percentage = (
                sentiment_totals["negative"] / analyzed_comments
            ) * 100

            if positive_percentage >= 50:
                insights.append({
                    "kind": "positive",
                    "title": "Positive customer feedback",
                    "text": (
                        f"{positive_percentage:.1f}% of analysed comments "
                        "are positive, indicating generally favourable feedback."
                    )
                })

            elif negative_percentage >= 30:
                insights.append({
                    "kind": "warning",
                    "title": "Negative feedback needs attention",
                    "text": (
                        f"{negative_percentage:.1f}% of analysed comments "
                        "are negative. Review customer concerns to identify "
                        "areas for improvement."
                    )
                })

            else:
                insights.append({
                    "kind": "info",
                    "title": "Sentiment overview",
                    "text": (
                        f"{positive_percentage:.1f}% of analysed comments "
                        "are positive. Continue monitoring customer feedback."
                    )
                })

        else:
            insights.append({
                "kind": "info",
                "title": "Sentiment analysis pending",
                "text": "Analyse collected comments to generate sentiment insights."
            })

        # Find the business with the highest interactions.
        business_totals = {}

        for row in report_rows:
            name = row["business_name"]

            if name:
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
        "total_comments": total_comments,
        "total_likes": total_likes,
        "total_shares": total_shares,
        "total_views": total_views,
        "total_interactions": total_likes + total_shares,
        "business_count": len(business_names),
        "platform_count": len({
            r["platform"] for r in report_rows
        }),
        "report_filter_error": report_filter_error,
        "business_names": business_names,
        "business_options": business_options,
        "report_filters": report_filters,
        "platform_summary": platform_summary,
        "sentiment_totals": sentiment_totals,
        "analyzed_comments": analyzed_comments,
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
            row["total_likes"],
            row["total_shares"],
            row["total_views"],
            row["total_likes"] + row["total_shares"],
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

@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    user_id = session["user_id"]
    allowed_values = {
        "language": {"en"},
        "date_format": {"DD/MM/YYYY", "MM/DD/YYYY", "YYYY-MM-DD"},
        "time_format": {"12-hour", "24-hour"},
        "dashboard_date_range": {"today", "7", "30", "all"},
        "theme_mode": {"light", "dark"},
        "theme_color": {"maroon", "olive", "cream"},
        "default_platform": {"facebook", "instagram", "tiktok"},
        "report_export_format": {"csv", "pdf"},
    }

    business_rows = db.execute(
        """
        SELECT DISTINCT
            COALESCE(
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
    businesses = [row["business_name"] for row in business_rows]

    csrf_token = session.get("settings_csrf_token")
    if not csrf_token:
        csrf_token = secrets.token_urlsafe(32)
        session["settings_csrf_token"] = csrf_token

    def render_settings(preferences):
        return render_template(
            "dashboard.html",
            active_page="settings",
            page_title="Settings",
            settings=preferences,
            businesses=businesses,
            settings_csrf_token=csrf_token,
        )

    if request.method == "POST":
        submitted_token = request.form.get("csrf_token", "")
        if not secrets.compare_digest(submitted_token, csrf_token):
            flash("Your settings form expired. Please try again.", "error")
            return redirect(url_for("settings"))

        action = request.form.get("action", "save")
        if action == "reset":
            try:
                db.execute(
                    "DELETE FROM user_settings WHERE user_id = ?",
                    (user_id,),
                )
                db.commit()
                flash("Your settings have been reset to the defaults.", "success")
                return redirect(url_for("settings"))
            except sqlite3.Error:
                db.rollback()
                flash("Settings could not be reset. Please try again.", "error")
                return render_settings(get_user_preferences(user_id))

        if action != "save":
            flash("Choose a valid settings action.", "error")
            return render_settings(get_user_preferences(user_id))

        preferences = {
            key: request.form.get(key, "")
            for key in allowed_values
        }
        preferences["default_business"] = request.form.get(
            "default_business", ""
        ).strip()
        for key in (
            "notify_data_collection",
            "notify_sentiment",
            "notify_reports",
            "notify_system",
        ):
            preferences[key] = int(request.form.get(key) == "1")

        invalid_fields = [
            key for key, allowed in allowed_values.items()
            if preferences[key] not in allowed
        ]
        if invalid_fields:
            flash("Select a valid option for each settings field.", "error")
            return render_settings(preferences)

        if (preferences["default_business"]
                and preferences["default_business"] not in businesses):
            flash(
                "Choose a business from your saved data, or leave it unset.",
                "error",
            )
            return render_settings(preferences)

        try:
            db.execute(
                """
                INSERT INTO user_settings (
                    user_id, language, date_format, time_format,
                    dashboard_date_range, theme_mode, theme_color,
                    notify_data_collection, notify_sentiment, notify_reports,
                    notify_system, default_platform, default_business,
                    report_export_format, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    language = excluded.language,
                    date_format = excluded.date_format,
                    time_format = excluded.time_format,
                    dashboard_date_range = excluded.dashboard_date_range,
                    theme_mode = excluded.theme_mode,
                    theme_color = excluded.theme_color,
                    notify_data_collection = excluded.notify_data_collection,
                    notify_sentiment = excluded.notify_sentiment,
                    notify_reports = excluded.notify_reports,
                    notify_system = excluded.notify_system,
                    default_platform = excluded.default_platform,
                    default_business = excluded.default_business,
                    report_export_format = excluded.report_export_format,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    preferences["language"],
                    preferences["date_format"],
                    preferences["time_format"],
                    preferences["dashboard_date_range"],
                    preferences["theme_mode"],
                    preferences["theme_color"],
                    preferences["notify_data_collection"],
                    preferences["notify_sentiment"],
                    preferences["notify_reports"],
                    preferences["notify_system"],
                    preferences["default_platform"],
                    preferences["default_business"],
                    preferences["report_export_format"],
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            db.commit()
            flash("Your settings have been saved.", "success")
            return redirect(url_for("settings"))
        except sqlite3.Error:
            db.rollback()
            flash("Settings could not be saved. Please try again.", "error")
            return render_settings(preferences)

    preferences = get_user_preferences(user_id)
    if preferences["default_business"] not in businesses:
        preferences["default_business"] = ""
    return render_settings(preferences)


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    db = get_db()
    user_id = session["user_id"]

    if request.method == "POST":
        action = request.form.get("action", "")

                # Update profile avatar colour
        if action == "update_avatar":
            allowed_colours = [
                "#7A263A",  # Maroon
                "#687344",  # Olive green
                "#A65D45",  # Terracotta
                "#3F4852",  # Charcoal
                "#B58A45",  # Muted gold
            ]

            avatar_color = request.form.get("avatar_color", "")

            if avatar_color not in allowed_colours:
                flash("Please select a valid avatar colour.", "error")
            else:
                db.execute(
                    """
                    UPDATE users
                    SET avatar_color = ?
                    WHERE id = ?
                    """,
                    (avatar_color, user_id),
                )
                db.commit()

                flash("Profile avatar colour updated successfully.", "success")

            return redirect(url_for("profile"))

        # Update personal information
        if action == "update_profile":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()

            if len(name) < 2 or len(name) > 100:
                flash("Name must be between 2 and 100 characters.", "error")

            elif not valid_email(email):
                flash("Please enter a valid email address.", "error")

            else:
                try:
                    db.execute(
                        """
                        UPDATE users
                        SET name = ?, email = ?
                        WHERE id = ?
                        """,
                        (name, email, user_id),
                    )
                    db.commit()

                    session["user_name"] = name
                    session["user_email"] = email

                    flash("Your profile has been updated successfully.", "success")

                except sqlite3.IntegrityError:
                    db.rollback()
                    flash("This email address is already in use.", "error")

        # Change password
        elif action == "change_password":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm_password = request.form.get("confirm_password", "")

            user = db.execute(
                "SELECT password_hash FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()

            if user is None:
                flash("Account not found. Please sign in again.", "error")

            elif not check_password_hash(
                user["password_hash"], current_password
            ):
                flash("Your current password is incorrect.", "error")

            elif len(new_password) < 8:
                flash("Your new password must contain at least 8 characters.", "error")

            elif not any(char.islower() for char in new_password):
                flash("Your password must contain at least one lowercase letter.", "error")

            elif not any(char.isupper() for char in new_password):
                flash("Your password must contain at least one uppercase letter.", "error")

            elif not any(char.isdigit() for char in new_password):
                flash("Your password must contain at least one number.", "error")

            elif not any(not char.isalnum() for char in new_password):
                flash("Your password must contain at least one special character.", "error")

            elif new_password == current_password:
                flash("Your new password must be different from your current password.", "error")

            elif new_password != confirm_password:
                flash("The new passwords do not match.", "error")

            else:
                db.execute(
                    """
                    UPDATE users
                    SET password_hash = ?
                    WHERE id = ?
                    """,
                    (generate_password_hash(new_password), user_id),
                )
                db.commit()

                flash("Your password has been changed successfully.", "success")

        return redirect(url_for("profile"))

    user = db.execute(
        """
        SELECT name, email, created_at, avatar_color
        FROM users
        WHERE id = ?
        """,
        (user_id,),
    ).fetchone()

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

    return render_template(
        "dashboard.html",
        active_page="profile",
        page_title="My Profile",
        profile_user=user,
        login_activities=login_activities,
    )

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


# ==========================================
# 11. RUN APPLICATION
# ==========================================

if __name__ == "__main__":
    app.run(debug=DEBUG)
