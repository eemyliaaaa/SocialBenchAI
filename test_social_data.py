"""Inspect saved social media records without inserting a demonstration row."""

import sqlite3
from contextlib import closing
from pathlib import Path


def main():
    database = Path(__file__).resolve().with_name("socialbench.db")
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        total = connection.execute("SELECT COUNT(*) FROM social_media_data").fetchone()[0]
        print(f"Saved social media records: {total:,}")
        for platform, kind, count in connection.execute(
            """SELECT platform, record_type, COUNT(*) FROM social_media_data
               GROUP BY platform, record_type ORDER BY platform, record_type"""
        ):
            print(f"{platform} {kind}: {count:,}")


if __name__ == "__main__":
    main()
