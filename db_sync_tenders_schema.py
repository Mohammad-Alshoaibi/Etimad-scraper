import os
import re
import sys
import pymysql

SCRIPT_PATH = os.getenv("SCRAPER_PATH", "scrape_tenders.py")
TABLE_NAME = os.getenv("TENDERS_TABLE", "tenders")

def get_mysql_connection() -> pymysql.Connection:
    host = os.getenv("MYSQL_HOST", "127.0.0.1")
    port = int(os.getenv("MYSQL_PORT", "3306"))
    user = os.getenv("MYSQL_USER", "root")
    password = os.getenv("MYSQL_PASSWORD", "")
    database = os.getenv("MYSQL_DATABASE", "etimad")
    return pymysql.connect(
        host=host,
        user=user,
        password=password,
        database=database,
        port=port,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )

def extract_insert_columns(py_text: str) -> list[str]:
    # Grab the first INSERT INTO tenders ( ... ) block
    # This regex is intentionally tolerant of whitespace/newlines.
    m = re.search(
        r"INSERT\s+INTO\s+tenders\s*\(\s*(?P<cols>.*?)\s*\)\s*VALUES",
        py_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        raise RuntimeError("Could not find `INSERT INTO tenders (...) VALUES` in scrape_tenders.py")

    cols_block = m.group("cols")
    # Remove SQL comments and normalize
    cols_block = re.sub(r"--.*?$", "", cols_block, flags=re.MULTILINE)

    cols = []
    for line in cols_block.splitlines():
        line = line.strip()
        if not line:
            continue
        # remove trailing commas
        line = line.rstrip(",")
        # column names are simple identifiers in your script
        # ignore anything weird
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", line):
            cols.append(line)

    if not cols:
        raise RuntimeError("Found INSERT block but extracted 0 column names (unexpected formatting).")

    return cols

def get_existing_columns(conn, table_name: str) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = %s
        """, (table_name,))
        return {row["COLUMN_NAME"] for row in cur.fetchall()}

def add_missing_columns(conn, table_name: str, missing: list[str]) -> None:
    # Add columns one by one to avoid one failure blocking the rest
    with conn.cursor() as cur:
        for col in missing:
            sql = f"ALTER TABLE `{table_name}` ADD COLUMN `{col}` TEXT NULL"
            print("Applying:", sql)
            cur.execute(sql)

def main():
    if not os.path.exists(SCRIPT_PATH):
        print(f"ERROR: cannot find {SCRIPT_PATH}. Set SCRAPER_PATH env var if needed.")
        sys.exit(1)

    py_text = open(SCRIPT_PATH, "r", encoding="utf-8").read()
    insert_cols = extract_insert_columns(py_text)

    conn = get_mysql_connection()
    try:
        existing = get_existing_columns(conn, TABLE_NAME)
        missing = [c for c in insert_cols if c not in existing]

        print(f"Table: {TABLE_NAME}")
        print(f"Columns in INSERT: {len(insert_cols)}")
        print(f"Existing columns : {len(existing)}")
        print(f"Missing columns  : {len(missing)}")

        if not missing:
            print("✅ Schema already matches INSERT columns. Nothing to do.")
            return

        add_missing_columns(conn, TABLE_NAME, missing)
        print("✅ Added missing columns successfully.")
    finally:
        conn.close()

if __name__ == "__main__":
    main()
