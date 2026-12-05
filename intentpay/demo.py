"""Browser sessions and durable resource limits for the public sandbox."""

import hashlib
import re
import secrets
from time import time

from .models import DomainError
from .store import DEMO

COOKIE = "intentpay_demo"
TTL = 8 * 60 * 60
PUBLIC_BUYER = "visitor"
PREFIX = "demo-"
SESSION_RE = re.compile(r"[A-Za-z0-9_-]{43}")


class Demo:
    def __init__(self, store, payment_limit=0):
        self.store = store
        self.payment_limit = payment_limit
        with store.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS demo_sessions (id TEXT PRIMARY KEY, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS demo_limits (
                    scope TEXT NOT NULL, period INTEGER NOT NULL, hits INTEGER NOT NULL,
                    PRIMARY KEY(scope, period)
                );
            """)

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()[:32]

    @staticmethod
    def charge(db, key, period, limit, code="demo_quota_exceeded"):
        changed = db.execute("""
            INSERT INTO demo_limits VALUES (?, ?, 1)
            ON CONFLICT(scope, period) DO UPDATE SET hits=hits+1 WHERE hits < ?
        """, (key, period, limit)).rowcount
        if changed != 1:
            raise DomainError(code, 429)

    @staticmethod
    def store_id(session, alias):
        return f"{PREFIX}{session}-{alias}"

    def resolve(self, token):
        if not token or not SESSION_RE.fullmatch(token):
            return None
        session = self.digest(token)
        with self.store.transaction() as db:
            exists = db.execute("SELECT 1 FROM demo_sessions WHERE id=? AND expires>?",
                                (session, int(time()))).fetchone()
        return session if exists else None

    def open(self, token, ip):
        if self.resolve(token):
            return None
        token = secrets.token_urlsafe(32)
        session = self.digest(token)
        now = int(time())
        with self.store.transaction(write=True) as db:
            self.charge(db, "new:" + self.digest(ip), now // 3600, 10)
            self.charge(db, "sessions", now // 86400, 120)
            db.execute("INSERT INTO demo_sessions VALUES (?, ?)", (session, now + TTL))
            for alias, (name, products) in DEMO.items():
                store_id = self.store_id(session, alias)
                db.execute("INSERT INTO stores VALUES (?, ?, 'RUB')", (store_id, name))
                db.execute("INSERT INTO catalogs(store_id) VALUES (?)", (store_id,))
                db.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               [(store_id, *product) for product in products])
        return token

    def request(self, session, ip, *, chat=False):
        now = int(time())
        with self.store.transaction(write=True) as db:
            self.charge(db, "http:" + session, now // 60, 120)
            self.charge(db, "http-ip:" + self.digest(ip), now // 60, 240)
            if chat:
                self.charge(db, "chat:" + session, 0, 8, "demo_chat_session_limit")
                self.charge(db, "chat-global", now // 86400, 80, "demo_chat_daily_limit")

    def charge_payment(self, db, session, amount_minor):
        if not self.payment_limit or amount_minor > 2_500_000:
            raise DomainError("demo_payment_disabled", 403)
        self.charge(db, "payment:" + session, 0, 1, "demo_payment_session_limit")
        self.charge(db, "payment-global", int(time()) // 86400, self.payment_limit, "demo_payment_daily_limit")
