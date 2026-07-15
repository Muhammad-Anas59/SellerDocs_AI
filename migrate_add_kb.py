import sqlite3
from config import Config

# Adjust this if your DB lives somewhere else — check config.py's
# SQLALCHEMY_DATABASE_URI to confirm the actual file path
db_path = Config.SQLALCHEMY_DATABASE_URI.replace("sqlite:///", "")

conn = sqlite3.connect(db_path)
cur = conn.cursor()

existing_cols = [row[1] for row in cur.execute("PRAGMA table_info(documents)").fetchall()]

if "version" not in existing_cols:
    cur.execute("ALTER TABLE documents ADD COLUMN version INTEGER DEFAULT 1 NOT NULL")
    print("Added 'version' column.")

if "is_current" not in existing_cols:
    cur.execute("ALTER TABLE documents ADD COLUMN is_current BOOLEAN DEFAULT 1 NOT NULL")
    print("Added 'is_current' column.")

if "replaces_document_id" not in existing_cols:
    cur.execute("ALTER TABLE documents ADD COLUMN replaces_document_id INTEGER")
    print("Added 'replaces_document_id' column.")

conn.commit()
conn.close()
print("Migration complete.")