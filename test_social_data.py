
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

db_path = Path(__file__).resolve().parent / "socialbench.db"
connection = sqlite3.connect(db_path)

try:
    # Find an existing user to associate with the test record.
    user = connection.execute(
        "SELECT id FROM users LIMIT 1"
    ).fetchone()

    if user is None:
        print("No user found. Register an account first.")
    else:
        cursor = connection.execute(
            """
            INSERT INTO social_media_data (
                user_id, platform, competitor_name,
                comment_text, likes, shares, views, collected_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user[0],
                "instagram",
                "Suwarin Jinda Cafe",
                "Test comment - database verification only",
                5,
                1,
                100,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

        record_id = cursor.lastrowid

        connection.execute(
            """
            INSERT INTO sentiment_analysis (
                social_media_data_id, sentiment
            )
            VALUES (?, ?)
            """,
            (record_id, "positive"),
        )

        connection.commit()
        print("Test record inserted successfully.")
        print("Record ID:", record_id)

except sqlite3.Error as error:
    connection.rollback()
    print("Database test failed:", error)

finally:
    connection.close()
