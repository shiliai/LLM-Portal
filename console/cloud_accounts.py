"""Encrypted cloud account records used by the console and internal forwarder."""
import json
import os
import sqlite3
from pathlib import Path


class CloudStore:
    def __init__(self, path: Path, cipher):
        self.path, self.cipher = path, cipher
        if cipher is None:
            raise RuntimeError("cloud account encryption unavailable")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, data BLOB NOT NULL)")
        os.chmod(path, 0o600)

    def put(self, account):
        encrypted = self.cipher.encrypt(json.dumps(account, ensure_ascii=False).encode())
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT OR REPLACE INTO accounts VALUES (?, ?)", (account["id"], encrypted))

    def get(self, ident):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT data FROM accounts WHERE id = ?", (ident,)).fetchone()
        return json.loads(self.cipher.decrypt(row[0])) if row else None

    def all(self):
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT data FROM accounts ORDER BY id").fetchall()
        return [json.loads(self.cipher.decrypt(row[0])) for row in rows]

    def delete(self, ident):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM accounts WHERE id = ?", (ident,))
