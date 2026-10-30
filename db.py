"""SQLite storage for the skin tracker."""

import os
import sqlite3
from datetime import date
from pathlib import Path

# On Railway set DATA_DIR to your volume's mount path (e.g. /data) so the database survives redeploys
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).parent))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "tracker.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    store_date  TEXT    NOT NULL,          -- YYYY-MM-DD, the store "day" (see STORE_RESET_UTC_HOUR)
    message_id  INTEGER,                   -- NULL when logged manually with /log
    UNIQUE (user_id, store_date)
);

CREATE TABLE IF NOT EXISTS store_skins (
    store_id  INTEGER NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    skin      TEXT    NOT NULL,
    price     INTEGER,
    position  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS wishlist (
    user_id   INTEGER NOT NULL,
    skin      TEXT    NOT NULL,
    added_on  TEXT    NOT NULL,            -- store date when they started waiting
    found_on  TEXT,                        -- store date it finally appeared, NULL while still waiting
    PRIMARY KEY (user_id, skin)
);

CREATE INDEX IF NOT EXISTS idx_store_skins_skin ON store_skins(skin);
"""


class Database:
    def __init__(self, path=DB_FILE):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    # ---------- stores ----------

    def save_store(self, user_id, store_date, skins, message_id=None):
        """Save (or replace) a user's store for a day. skins = [(name, price), ...] in order."""
        with self.conn:
            self.conn.execute("DELETE FROM stores WHERE user_id = ? AND store_date = ?",
                              (user_id, store_date.isoformat()))
            cur = self.conn.execute(
                "INSERT INTO stores (user_id, store_date, message_id) VALUES (?, ?, ?)",
                (user_id, store_date.isoformat(), message_id))
            self.conn.executemany(
                "INSERT INTO store_skins (store_id, skin, price, position) VALUES (?, ?, ?, ?)",
                [(cur.lastrowid, name, price, i) for i, (name, price) in enumerate(skins)])

    def latest_store(self, user_id):
        row = self.conn.execute(
            "SELECT id, store_date FROM stores WHERE user_id = ? ORDER BY store_date DESC LIMIT 1",
            (user_id,)).fetchone()
        if not row:
            return None, []
        skins = self.conn.execute(
            "SELECT skin, price FROM store_skins WHERE store_id = ? ORDER BY position",
            (row["id"],)).fetchall()
        return date.fromisoformat(row["store_date"]), [(s["skin"], s["price"]) for s in skins]

    def skin_history(self, skin):
        """Every time a skin appeared: [(user_id, store_date), ...] newest first."""
        rows = self.conn.execute("""
            SELECT s.user_id, s.store_date FROM store_skins k
            JOIN stores s ON s.id = k.store_id
            WHERE k.skin = ? ORDER BY s.store_date DESC""", (skin,)).fetchall()
        return [(r["user_id"], date.fromisoformat(r["store_date"])) for r in rows]

    def stats(self):
        top_skins = self.conn.execute("""
            SELECT skin, COUNT(*) AS n FROM store_skins
            GROUP BY skin ORDER BY n DESC, skin LIMIT 5""").fetchall()
        per_user = self.conn.execute("""
            SELECT user_id, COUNT(*) AS n FROM stores
            GROUP BY user_id ORDER BY n DESC""").fetchall()
        total = self.conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0]
        return total, [(r["skin"], r["n"]) for r in top_skins], [(r["user_id"], r["n"]) for r in per_user]

    # ---------- wishlist ----------

    def add_want(self, user_id, skin, today):
        """Returns False if they were already waiting on it."""
        with self.conn:
            existing = self.conn.execute(
                "SELECT found_on FROM wishlist WHERE user_id = ? AND skin = ?", (user_id, skin)).fetchone()
            if existing and existing["found_on"] is None:
                return False
            # New want, or re-wanting a skin they found before: start the clock again
            self.conn.execute(
                "INSERT OR REPLACE INTO wishlist (user_id, skin, added_on, found_on) VALUES (?, ?, ?, NULL)",
                (user_id, skin, today.isoformat()))
            return True

    def remove_want(self, user_id, skin):
        with self.conn:
            return self.conn.execute(
                "DELETE FROM wishlist WHERE user_id = ? AND skin = ?", (user_id, skin)).rowcount > 0

    def wishlist(self, user_id):
        rows = self.conn.execute("""
            SELECT skin, added_on, found_on FROM wishlist WHERE user_id = ?
            ORDER BY found_on IS NOT NULL, added_on""", (user_id,)).fetchall()
        return [(r["skin"], date.fromisoformat(r["added_on"]),
                 date.fromisoformat(r["found_on"]) if r["found_on"] else None) for r in rows]

    def check_wishlist_hits(self, user_id, store_date, skin_names):
        """Mark any wanted skins in this store as found. Returns [(skin, days_waited), ...]."""
        hits = []
        with self.conn:
            for skin in skin_names:
                row = self.conn.execute("""
                    SELECT added_on FROM wishlist
                    WHERE user_id = ? AND skin = ? AND found_on IS NULL""", (user_id, skin)).fetchone()
                if row:
                    added = date.fromisoformat(row["added_on"])
                    self.conn.execute(
                        "UPDATE wishlist SET found_on = ? WHERE user_id = ? AND skin = ?",
                        (store_date.isoformat(), user_id, skin))
                    hits.append((skin, (store_date - added).days))
        return hits
