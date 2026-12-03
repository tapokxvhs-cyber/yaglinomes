import sqlite3
import time
from uuid import uuid4

from market import format_amount, market_link


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id BIGINT PRIMARY KEY,
    started INTEGER NOT NULL DEFAULT 0,
    general INTEGER NOT NULL DEFAULT 1,
    black INTEGER NOT NULL DEFAULT 1,
    access_override INTEGER,
    trial_until BIGINT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS invoices (
    payload TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL,
    stars INTEGER NOT NULL,
    issued BIGINT NOT NULL,
    checkout_id TEXT,
    checkout_until BIGINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS invoice_user ON invoices(user_id);
CREATE TABLE IF NOT EXISTS payments (
    charge TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL,
    stars INTEGER NOT NULL,
    refunded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS payment_user ON payments(user_id, refunded);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL,
    message TEXT NOT NULL,
    url TEXT NOT NULL,
    expires BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    event_id BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_id BIGINT NOT NULL,
    PRIMARY KEY (event_id, user_id)
);
"""

PAID = "EXISTS (SELECT 1 FROM payments WHERE user_id=users.id AND refunded=0)"
PERMANENT = f"(access_override=1 OR (access_override IS NULL AND {PAID}))"
ENTITLED = (
    f"({PERMANENT} OR (access_override IS NULL AND trial_until > CURRENT_EPOCH))"
)


class Database:
    def __init__(self, path, database_url):
        self.cloud = bool(database_url)
        if self.cloud:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError:
                raise RuntimeError("Установите зависимости из requirements.txt.") from None
            try:
                self.connection = psycopg.connect(database_url, autocommit=True,
                                                  row_factory=dict_row, connect_timeout=10)
            except psycopg.OperationalError:
                raise RuntimeError("PostgreSQL недоступен. Проверьте DATABASE_URL и сеть.") from None
            try:
                # The direct session keeps old and new deployments from polling simultaneously.
                self.execute("SET statement_timeout = '35s'")
                self.execute("SELECT pg_advisory_lock(59274338617701326)")
                self.execute("RESET statement_timeout")
            except psycopg.errors.QueryCanceled:
                self.connection.close()
                raise RuntimeError("Эта база уже используется экземпляром бота.") from None
            with self.transaction():
                schema = SCHEMA.replace("id INTEGER PRIMARY KEY", "id BIGSERIAL PRIMARY KEY")
                for statement in schema.split(";"):
                    if statement.strip():
                        self.execute(statement)
        else:
            self.connection = sqlite3.connect(path)
            self.connection.row_factory = sqlite3.Row
            self.execute("PRAGMA journal_mode=WAL")
            self.execute("PRAGMA foreign_keys=ON")
            self.connection.executescript(SCHEMA)

    def transaction(self):
        return self.connection.transaction() if self.cloud else self.connection

    def execute(self, sql, args=()):
        if self.cloud:
            sql = sql.replace("?", "%s").replace(
                "CURRENT_EPOCH", "FLOOR(EXTRACT(EPOCH FROM CURRENT_TIMESTAMP))")
        else:
            sql = sql.replace("CURRENT_EPOCH", "CAST(strftime('%s','now') AS INTEGER)")
        return self.connection.execute(sql, args)

    def close(self):
        self.connection.close()



class Storage:
    def __init__(self, path, admins, database_url=""):
        self.db = Database(path, database_url)
        self.admins = sorted(admins)

    def user(self, user_id):
        return self.db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

    def start(self, user_id):
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO users(id, started) VALUES (?,1) "
                "ON CONFLICT(id) DO UPDATE SET started=1", (user_id,))

    def allow(self, user_id, *, permanent=False):
        if user_id in self.admins:
            return True
        rule = PERMANENT if permanent else ENTITLED
        row = self.db.execute(f"SELECT {rule} AS allowed FROM users WHERE id=?", (user_id,)).fetchone()
        return bool(row and row["allowed"])

    def start_trial(self, user_id):
        if self.allow(user_id, permanent=True):
            return False
        with self.db.transaction():
            return bool(self.db.execute(
                "UPDATE users SET trial_until=CURRENT_EPOCH + 86400 "
                "WHERE id=? AND trial_until=0 AND access_override IS NULL", (user_id,)).rowcount)

    def set_access(self, user_id, value):
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO users(id, access_override) VALUES (?,?) "
                "ON CONFLICT(id) DO UPDATE SET access_override=excluded.access_override",
                (user_id, value))

    def toggle(self, user_id, mode):
        if mode not in ("general", "black"):
            raise ValueError("Invalid notification mode")
        with self.db.transaction():
            self.db.execute(f"UPDATE users SET {mode}=1-{mode} WHERE id=?", (user_id,))
        return self.user(user_id)[mode]

    def invoice(self, user_id, stars):
        payload = uuid4().hex
        with self.db.transaction():
            self.db.execute("INSERT INTO invoices(payload, user_id, stars, issued) VALUES (?,?,?,?)",
                            (payload, user_id, stars, int(time.time())))
        return payload

    def valid_invoice(self, user_id, payment):
        if payment["currency"] != "XTR":
            return None
        return self.db.execute(
            "SELECT * FROM invoices WHERE payload=? AND user_id=? AND stars=?",
            (payment["invoice_payload"], user_id, payment["total_amount"])).fetchone()

    def checkout(self, user_id, query):
        invoice = self.valid_invoice(user_id, query)
        now = int(time.time())
        user = self.user(user_id)
        if (not invoice or not user or user["access_override"] == 0
                or self.allow(user_id, permanent=True) or invoice["issued"] < now - 86400):
            return False
        with self.db.transaction():
            busy = self.db.execute(
                "SELECT 1 FROM invoices WHERE user_id=? AND checkout_until>? AND checkout_id<>?",
                (user_id, now, query["id"])).fetchone()
            if busy:
                return False
            self.db.execute("UPDATE invoices SET checkout_id=?, checkout_until=? WHERE payload=?",
                            (query["id"], now + 300, invoice["payload"]))
        return True

    def pay(self, user_id, payment):
        invoice = self.valid_invoice(user_id, payment)
        if not invoice:
            return None
        with self.db.transaction():
            inserted = self.db.execute(
                "INSERT INTO payments(charge,user_id,stars) VALUES (?,?,?) ON CONFLICT(charge) DO NOTHING",
                (payment["telegram_payment_charge_id"], user_id, invoice["stars"])).rowcount
            if inserted:
                self.db.execute("UPDATE invoices SET checkout_until=0 WHERE user_id=?", (user_id,))
        return bool(inserted)

    def payment(self, charge):
        return self.db.execute("SELECT * FROM payments WHERE charge=?", (charge,)).fetchone()

    def refunded(self, user_id, charge):
        with self.db.transaction():
            self.db.execute("UPDATE payments SET refunded=1 WHERE charge=? AND user_id=?", (charge, user_id))

    def stat(self):
        placeholders = ",".join("?" for _ in self.admins)
        users = self.db.execute(
            f"SELECT COUNT(*) AS total, COALESCE(SUM(CASE WHEN "
            f"id IN ({placeholders}) OR {ENTITLED} THEN 1 ELSE 0 END),0) AS active "
            "FROM users WHERE started=1", self.admins).fetchone()
        payments = self.db.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(stars),0) AS stars FROM payments WHERE refunded=0"
        ).fetchone()
        return users["total"], users["active"], payments["total"], payments["stars"]

    def get(self, key):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set(self, key, value):
        with self.db.transaction():
            self.db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, value))

    def save_page(self, after, deals):
        now = int(time.time())
        placeholders = ",".join("?" for _ in self.admins)
        with self.db.transaction():
            self.db.execute("DELETE FROM events WHERE expires<=?", (now,))
            for listed_at, deal in deals:
                gift_id = deal.gift["id"]
                key = f"{listed_at}|{gift_id}|{deal.mode}|{format_amount(deal.price)}"
                row = self.db.execute(
                    "INSERT INTO events(event_key,mode,message,url,expires) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(event_key) DO NOTHING RETURNING id",
                    (key, deal.mode, deal.message(), market_link(gift_id), now + 900)).fetchone()
                if row:
                    self.db.execute(
                        f"INSERT INTO outbox SELECT ?, id FROM users WHERE started=1 "
                        f"AND {deal.mode}=1 AND (id IN ({placeholders}) OR {ENTITLED})",
                        (row["id"], *self.admins))
            self.db.execute("INSERT INTO settings VALUES ('cursor',?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (after,))

    def pending(self):
        return self.db.execute(
            "SELECT events.*, outbox.user_id FROM outbox JOIN events ON events.id=event_id "
            "WHERE expires>? ORDER BY event_id, user_id LIMIT 1", (int(time.time()),)).fetchone()

    def done(self, event_id, user_id):
        with self.db.transaction():
            self.db.execute("DELETE FROM outbox WHERE event_id=? AND user_id=?", (event_id, user_id))
