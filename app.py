import os
import re
import sqlite3
import secrets
import hashlib
import joblib
import csv
import io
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
)
from werkzeug.security import (
    generate_password_hash,
    check_password_hash,
)
from dotenv import load_dotenv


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

        CREATE TABLE IF NOT EXISTS social_media_data (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            competitor_name TEXT NOT NULL,
            business_name TEXT,
            business_type TEXT,
            account_name TEXT,
            post_url TEXT,
            source_type TEXT NOT NULL DEFAULT 'manual',
            comment_text TEXT,
            likes INTEGER NOT NULL DEFAULT 0,
            shares INTEGER NOT NULL DEFAULT 0,
            views INTEGER NOT NULL DEFAULT 0,
            collected_at TEXT NOT NULL,
            FOREIGN KEY (user_id)
                REFERENCES users(id)
                ON DELETE CASCADE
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
        "post_url": "TEXT",
        "source_type": "TEXT NOT NULL DEFAULT 'manual'",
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

    db.commit()


# The database file is local and gitignored. Initialize its schema when the
# application is imported so WSGI servers receive the same setup as `python app.py`.
with app.app_context():
    init_db()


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

    totals = db.execute(
        """
        SELECT
            COUNT(*) AS total_comments,
            COALESCE(SUM(likes), 0) AS total_likes,
            COALESCE(SUM(shares), 0) AS total_shares,
            COALESCE(SUM(views), 0) AS total_views
        FROM social_media_data
        WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()

    sentiment_rows = db.execute(
        """
        SELECT
            sa.sentiment,
            COUNT(*) AS total
        FROM social_media_data AS sm
        JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
        GROUP BY sa.sentiment
        """,
        (user_id,),
    ).fetchall()

    sentiment_counts = {
        "positive": 0,
        "negative": 0,
        "neutral": 0,
    }

    for row in sentiment_rows:
        sentiment_counts[row["sentiment"]] = row["total"]

    analysed_total = sum(sentiment_counts.values())

    sentiment_percentages = {
        sentiment: round(count / analysed_total * 100, 1)
        if analysed_total else 0
        for sentiment, count in sentiment_counts.items()
    }

    platform_rows = db.execute(
        """
        SELECT platform, COUNT(*) AS total
        FROM social_media_data
        WHERE user_id = ?
        GROUP BY platform
        """,
        (user_id,),
    ).fetchall()

    platform_counts = {
        row["platform"]: row["total"]
        for row in platform_rows
    }

    
    # Get real sentiment trends grouped by collection date.
    trend_rows = db.execute(
        """
        SELECT
            DATE(sm.collected_at) AS trend_date,
            LOWER(sa.sentiment) AS sentiment,
            COUNT(*) AS total
        FROM social_media_data AS sm
        JOIN sentiment_analysis AS sa
            ON sa.social_media_data_id = sm.id
        WHERE sm.user_id = ?
        GROUP BY DATE(sm.collected_at), LOWER(sa.sentiment)
        ORDER BY trend_date
        """,
        (user_id,),
    ).fetchall()

    trend_data = {}

    for row in trend_rows:
        date = row["trend_date"]

        if not date:
            continue

        if date not in trend_data:
            trend_data[date] = {
                "positive": 0,
                "neutral": 0,
                "negative": 0,
            }

        sentiment = row["sentiment"]

        if sentiment in trend_data[date]:
            trend_data[date][sentiment] = row["total"]

    trend_labels = list(trend_data.keys())
    trend_positive = [
        trend_data[date]["positive"] for date in trend_labels
    ]
    trend_neutral = [
        trend_data[date]["neutral"] for date in trend_labels
    ]
    trend_negative = [
        trend_data[date]["negative"] for date in trend_labels
    ]
    

    return render_template(
        "dashboard.html",
        active_page="dashboard",
        page_title="Dashboard",
        total_comments=totals["total_comments"],
        total_likes=totals["total_likes"],
        total_shares=totals["total_shares"],
        total_views=totals["total_views"],
        sentiment_counts=sentiment_counts,
        sentiment_percentages=sentiment_percentages,
        platform_counts=platform_counts,
        trend_labels=trend_labels,
        trend_positive=trend_positive,
        trend_neutral=trend_neutral,
        trend_negative=trend_negative,
    )


@app.route("/data-collection", methods=["GET", "POST"])
@login_required
def data_collection():
    db = get_db()

    if request.method == "POST":
        
        
        # ==========================================
        # CSV IMPORT - NEW AND LEGACY FORMAT
        # ==========================================
        if request.form.get("action") == "import_csv":
            uploaded_file = request.files.get("csv_file")

            if not uploaded_file or not uploaded_file.filename:
                flash("Please select a CSV file.", "error")
                return redirect(url_for("data_collection"))

            if not uploaded_file.filename.lower().endswith(".csv"):
                flash("Only CSV files are supported.", "error")
                return redirect(url_for("data_collection"))

            try:
                content = uploaded_file.read(5 * 1024 * 1024 + 1)

                if len(content) > 5 * 1024 * 1024:
                    flash("The CSV file must be 5 MB or smaller.", "error")
                    return redirect(url_for("data_collection"))

                text = content.decode("utf-8-sig")
                reader = csv.DictReader(io.StringIO(text))

                if not reader.fieldnames:
                    flash("The CSV file must contain a header row.", "error")
                    return redirect(url_for("data_collection"))

                # Normalize CSV headers.
                reader.fieldnames = [
                    (name or "").strip().lower()
                    for name in reader.fieldnames
                ]

                headers = set(reader.fieldnames)

                required_columns = {"platform", "comment_text"}

                missing = required_columns - headers

                if missing:
                    raise ValueError(
                        "Missing CSV columns: " + ", ".join(sorted(missing))
                    )

                if not ({"business_name", "competitor_name"} & headers):
                    raise ValueError(
                        "CSV must contain either business_name or competitor_name."
                    )

                allowed_platforms = {"instagram", "tiktok", "facebook"}
                allowed_sentiments = {"positive", "negative", "neutral"}

                records = []

                # Validate all rows before inserting anything.
                for line_number, row in enumerate(reader, start=2):

                    if not any(
                        str(value or "").strip()
                        for value in row.values()
                    ):
                        continue

                    platform = (
                        row.get("platform") or ""
                    ).strip().lower()

                    business_name = (
                        row.get("business_name")
                        or row.get("competitor_name")
                        or ""
                    ).strip()

                    comment_text = (
                        row.get("comment_text") or ""
                    ).strip()

                    business_type = (
                        row.get("business_type") or ""
                    ).strip()

                    account_name = (
                        row.get("account_name") or ""
                    ).strip()

                    post_url = (
                        row.get("post_url") or ""
                    ).strip()

                    source_type = (
                        row.get("source_type") or "csv"
                    ).strip().lower()

                    sentiment = (
                        row.get("sentiment") or ""
                    ).strip().lower()

                    collected_at = (
                        row.get("collected_at") or ""
                    ).strip()

                    if platform not in allowed_platforms:
                        raise ValueError(
                            f"Row {line_number}: platform must be Instagram, TikTok, or Facebook."
                        )

                    if not business_name or len(business_name) > 150:
                        raise ValueError(
                            f"Row {line_number}: business_name is required and must not exceed 150 characters."
                        )

                    if not comment_text or len(comment_text) > 5000:
                        raise ValueError(
                            f"Row {line_number}: comment_text is required and must not exceed 5000 characters."
                        )

                    if len(business_type) > 100:
                        raise ValueError(
                            f"Row {line_number}: business_type must not exceed 100 characters."
                        )

                    if len(account_name) > 150:
                        raise ValueError(
                            f"Row {line_number}: account_name must not exceed 150 characters."
                        )

                    if len(post_url) > 1000:
                        raise ValueError(
                            f"Row {line_number}: post_url is too long."
                        )

                    if not source_type:
                        source_type = "csv"

                    if len(source_type) > 50:
                        raise ValueError(
                            f"Row {line_number}: source_type must not exceed 50 characters."
                        )

                    if sentiment and sentiment not in allowed_sentiments:
                        raise ValueError(
                            f"Row {line_number}: sentiment must be positive, negative, neutral, or blank."
                        )

                    try:
                        likes = int((row.get("likes") or "0").strip())
                        shares = int((row.get("shares") or "0").strip())
                        views = int((row.get("views") or "0").strip())
                    except (ValueError, TypeError):
                        raise ValueError(
                            f"Row {line_number}: likes, shares, and views must be whole numbers."
                        )

                    if min(likes, shares, views) < 0:
                        raise ValueError(
                            f"Row {line_number}: engagement values cannot be negative."
                        )

                    if not collected_at:
                        collected_at = datetime.now(
                            timezone.utc
                        ).isoformat()

                    records.append({
                        "platform": platform,
                        "business_name": business_name,
                        "business_type": business_type,
                        "account_name": account_name,
                        "post_url": post_url,
                        "comment_text": comment_text,
                        "source_type": source_type,
                        "sentiment": sentiment,
                        "likes": likes,
                        "shares": shares,
                        "views": views,
                        "collected_at": collected_at,
                    })

                if not records:
                    raise ValueError(
                        "No valid comment rows were found in the CSV."
                    )

                imported_count = 0
                duplicate_count = 0

                # Insert records safely in one transaction.
                for record in records:

                    # Avoid importing the same comment more than once.
                    duplicate_query = """
                        SELECT id
                        FROM social_media_data
                        WHERE user_id = ?
                          AND LOWER(platform) = ?
                          AND LOWER(TRIM(COALESCE(
                              business_name, competitor_name
                          ))) = LOWER(TRIM(?))
                          AND comment_text = ?
                    """

                    duplicate_params = [
                        session["user_id"],
                        record["platform"],
                        record["business_name"],
                        record["comment_text"],
                    ]

                    if record["post_url"]:
                        duplicate_query += """
                            AND COALESCE(post_url, '') = ?
                        """
                        duplicate_params.append(record["post_url"])

                    existing = db.execute(
                        duplicate_query,
                        duplicate_params
                    ).fetchone()

                    if existing:
                        duplicate_count += 1

                        # Update sentiment if the duplicate has a label.
                        if record["sentiment"]:
                            db.execute(
                                """
                                INSERT INTO sentiment_analysis (
                                    social_media_data_id,
                                    sentiment
                                )
                                VALUES (?, ?)
                                ON CONFLICT(social_media_data_id)
                                DO UPDATE SET
                                    sentiment = excluded.sentiment
                                """,
                                (
                                    existing["id"],
                                    record["sentiment"],
                                ),
                            )

                        continue

                    cursor = db.execute(
                        """
                        INSERT INTO social_media_data (
                            user_id,
                            platform,
                            competitor_name,
                            business_name,
                            business_type,
                            account_name,
                            post_url,
                            source_type,
                            comment_text,
                            likes,
                            shares,
                            views,
                            collected_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session["user_id"],
                            record["platform"],
                            record["business_name"],
                            record["business_name"],
                            record["business_type"],
                            record["account_name"],
                            record["post_url"],
                            record["source_type"],
                            record["comment_text"],
                            record["likes"],
                            record["shares"],
                            record["views"],
                            record["collected_at"],
                        ),
                    )

                    new_comment_id = cursor.lastrowid

                    # Save sentiment supplied in the CSV.
                    if record["sentiment"]:
                        db.execute(
                            """
                            INSERT INTO sentiment_analysis (
                                social_media_data_id,
                                sentiment
                            )
                            VALUES (?, ?)
                            """,
                            (
                                new_comment_id,
                                record["sentiment"],
                            ),
                        )

                    imported_count += 1

                db.commit()

                flash(
                    f"Successfully imported {imported_count} comments. "
                    f"Skipped {duplicate_count} duplicate comments.",
                    "success",
                )

            except (UnicodeDecodeError, csv.Error):
                db.rollback()
                flash(
                    "The CSV file could not be read. Save it as UTF-8 CSV and try again.",
                    "error",
                )

            except ValueError as error:
                db.rollback()
                flash(str(error), "error")

            except sqlite3.Error:
                db.rollback()
                app.logger.exception("CSV import failed")
                flash(
                    "The CSV could not be saved. Please try again.",
                    "error",
                )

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
            likes = int(request.form.get("likes", "0"))
            shares = int(request.form.get("shares", "0"))
            views = int(request.form.get("views", "0"))

            if min(likes, shares, views) < 0:
                raise ValueError

        except (ValueError, TypeError):
            flash("Engagement metrics must be non-negative whole numbers.", "error")
            return redirect(url_for("data_collection"))

        db.execute(
            """
            INSERT INTO social_media_data (
                user_id,
                platform,
                competitor_name,
                comment_text,
                likes,
                shares,
                views,
                collected_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                platform,
                competitor_name,
                comment_text,
                likes,
                shares,
                views,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

        db.commit()

        flash("Comment saved successfully!", "success")
        return redirect(url_for("data_collection"))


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
            sm.post_url,
            sm.comment_text,
            sm.source_type,
            sm.likes,
            sm.shares,
            sm.views,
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
            COUNT(*) AS total_comments,
            COUNT(DISTINCT platform) AS platforms_covered,
            COUNT(DISTINCT LOWER(TRIM(competitor_name)))
                AS competitors_tracked,
            SUM(
                CASE
                    WHEN sa.social_media_data_id IS NULL THEN 1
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
        likes = int(request.form.get("likes", "0"))
        shares = int(request.form.get("shares", "0"))
        views = int(request.form.get("views", "0"))

        if min(likes, shares, views) < 0:
            raise ValueError

    except (ValueError, TypeError):
        flash("Engagement metrics must be non-negative whole numbers.", "error")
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
    flash("Comment updated successfully.", "success")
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
            platform,
            competitor_name,
            comment_text,
            likes,
            shares,
            views,
            collected_at
        FROM social_media_data
        WHERE user_id = ?
        ORDER BY id DESC
        """,
        (session["user_id"],),
    ).fetchall()

    output = io.StringIO(newline="")
    writer = csv.writer(output)

    writer.writerow([
        "platform",
        "competitor_name",
        "comment_text",
        "likes",
        "shares",
        "views",
        "collected_at",
    ])

    for comment in comments:
        writer.writerow([
            comment["platform"],
            comment["competitor_name"],
            comment["comment_text"],
            comment["likes"],
            comment["shares"],
            comment["views"],
            comment["collected_at"],
        ])

    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = (
        'attachment; filename="socialbench_comments.csv"'
    )

    return response


@app.route("/data-collection/template")
@login_required
def download_csv_template():
    output = io.StringIO(newline="")
    writer = csv.writer(output)

    writer.writerow([
        "platform",
        "competitor_name",
        "comment_text",
        "likes",
        "shares",
        "views",
    ])

    writer.writerow([
        "instagram",
        "Example Cafe",
        "Great food and friendly service",
        25,
        5,
        1200,
    ])

    response = Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
    )
    response.headers["Content-Disposition"] = (
        'attachment; filename="socialbench_csv_template.csv"'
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

    model_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "sentiment_model_cafe.joblib",
    )

    if not os.path.exists(model_path):
        flash(
            "Sentiment model not found. Please train the model first.",
            "error",
        )
        return redirect(url_for("sentiment_analysis"))

    try:
        model = joblib.load(model_path)

        rows = db.execute(
            """
            SELECT sm.id, sm.comment_text
            FROM social_media_data AS sm
            LEFT JOIN sentiment_analysis AS sa
                ON sa.social_media_data_id = sm.id
            WHERE sm.user_id = ?
              AND sa.id IS NULL
              AND sm.comment_text IS NOT NULL
              AND TRIM(sm.comment_text) != ''
            ORDER BY sm.id
            """,
            (user_id,),
        ).fetchall()

        if not rows:
            flash(
                "No unanalyzed comments found. "
                "Collect or save new comments first.",
                "info",
            )
            return redirect(url_for("sentiment_analysis"))

        comment_texts = [row["comment_text"] for row in rows]
        predictions = model.predict(comment_texts)

        for row, prediction in zip(rows, predictions):
            sentiment = str(prediction).strip().lower()

            if sentiment not in ("positive", "negative", "neutral"):
                continue

            db.execute(
                """
                INSERT INTO sentiment_analysis
                    (social_media_data_id, sentiment)
                VALUES (?, ?)
                ON CONFLICT(social_media_data_id)
                DO UPDATE SET sentiment = excluded.sentiment
                """,
                (row["id"], sentiment),
            )

        db.commit()

        flash(
            f"Sentiment analysis completed for {len(rows)} comments.",
            "success",
        )

    except Exception as error:
        db.rollback()
        app.logger.exception("Sentiment analysis failed")
        flash(
            "Sentiment analysis failed. Check the terminal for details.",
            "error",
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
            COUNT(*) AS total_comments,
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
    selected_platform = request.args.get("platform", "").strip().lower()
    selected_business = request.args.get("business", "").strip()

    allowed_ranges = {"all", "7", "30", "90", "custom"}
    allowed_platforms = {"", "instagram", "tiktok", "facebook"}

    if selected_range not in allowed_ranges:
        selected_range = "all"

    if selected_platform not in allowed_platforms:
        selected_platform = ""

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

        except ValueError:
            selected_start = ""
            selected_end = ""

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
            COUNT(sm.id) AS total_comments,
            SUM(COALESCE(sm.likes, 0)) AS total_likes,
            SUM(COALESCE(sm.shares, 0)) AS total_shares,
            SUM(COALESCE(sm.views, 0)) AS total_views,
            SUM(
                CASE WHEN LOWER(COALESCE(sa.sentiment, '')) = 'positive'
                THEN 1 ELSE 0 END
            ) AS positive,
            SUM(
                CASE WHEN LOWER(COALESCE(sa.sentiment, '')) = 'negative'
                THEN 1 ELSE 0 END
            ) AS negative,
            SUM(
                CASE WHEN LOWER(COALESCE(sa.sentiment, '')) = 'neutral'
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
        "business_names": business_names,
        "business_options": business_names,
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

@app.route("/settings")
@login_required
def settings():
    return render_template(
        "dashboard.html",
        active_page="settings",
        page_title="Settings"
    )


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
