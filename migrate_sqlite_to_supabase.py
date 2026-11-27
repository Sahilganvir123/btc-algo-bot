"""One-time copy of local bot.db rows into Supabase PostgreSQL.

Set DATABASE_URL to the Supabase Session Pooler connection string, then run:
    python migrate_sqlite_to_supabase.py
The script is safe to re-run: existing row IDs are not duplicated.
"""
import sqlite3

import database as db


def _copy_rows(source, destination, table):
    rows = source.execute(f'SELECT * FROM "{table}"').fetchall()
    if not rows:
        return 0
    columns = [column[1] for column in source.execute(f'PRAGMA table_info("{table}")')]
    quoted_columns = ",".join(f'"{column}"' for column in columns)
    placeholders = ",".join("?" for _ in columns)
    sql = (
        f'INSERT INTO "{table}" ({quoted_columns}) VALUES ({placeholders}) '
        'ON CONFLICT(id) DO NOTHING'
    )
    for row in rows:
        destination.execute(sql, tuple(row[column] for column in columns))
    return len(rows)


def migrate():
    if not db.is_postgres():
        raise RuntimeError("Set DATABASE_URL to your Supabase PostgreSQL connection string first.")
    db.init_db()
    source_uri = db.DB_PATH.resolve().as_uri() + "?mode=ro"
    source = sqlite3.connect(source_uri, uri=True)
    source.row_factory = sqlite3.Row
    try:
        with db.connect() as destination:
            settings = source.execute("SELECT * FROM settings WHERE id=1").fetchone()
            if settings:
                columns = list(settings.keys())
                quoted = ",".join(f'"{column}"' for column in columns)
                placeholders = ",".join("?" for _ in columns)
                updates = ",".join(
                    f'"{column}"=EXCLUDED."{column}"'
                    for column in columns if column != "id"
                )
                destination.execute(
                    f'INSERT INTO settings ({quoted}) VALUES ({placeholders}) '
                    f'ON CONFLICT(id) DO UPDATE SET {updates}',
                    tuple(settings[column] for column in columns),
                )

            counter_rows = source.execute("SELECT * FROM counters").fetchall()
            for row in counter_rows:
                destination.execute(
                    "INSERT INTO counters(name,value) VALUES(?,?) "
                    "ON CONFLICT(name) DO UPDATE SET value=EXCLUDED.value",
                    (row["name"], row["value"]),
                )

            copied = {}
            for table in ("trades", "wallet_snapshots", "bot_logs"):
                copied[table] = _copy_rows(source, destination, table)

            for table in ("trades", "wallet_snapshots", "bot_logs"):
                destination.execute(
                    "SELECT setval(pg_get_serial_sequence(?, 'id'), "
                    f"COALESCE(MAX(id),1), MAX(id) IS NOT NULL) FROM {table}",
                    (table,),
                )
        for table, count in copied.items():
            print(f"{table}: copied {count} rows")
        print("settings and counters: copied")
    finally:
        source.close()


if __name__ == "__main__":
    migrate()
