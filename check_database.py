
import sqlite3
from pathlib import Path

db_path = Path(__file__).resolve().parent / "socialbench.db"

if not db_path.exists():
    print("Database not found:", db_path)
else:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row

    print("DATABASE:", db_path)

    print("\nDATA SUMMARY:")
    total_comments = connection.execute(
        "SELECT COUNT(*) FROM social_media_data"
    ).fetchone()[0]

    labelled_comments = connection.execute(
        "SELECT COUNT(*) FROM sentiment_analysis"
    ).fetchone()[0]

    print("Total comments:", total_comments)
    print("Existing sentiment labels:", labelled_comments)

    print("\nSAVED COMMENTS:")
    rows = connection.execute("""
        SELECT
            id,
            user_id,
            platform,
            competitor_name,
            comment_text,
            collected_at
        FROM social_media_data
        ORDER BY id DESC
    """).fetchall()

    if rows:
        for row in rows:
            print(dict(row))
    else:
        print("No saved comments found.")

    connection.close()
