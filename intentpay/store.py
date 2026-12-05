import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .models import Criteria, DomainError, ProductInput

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, currency TEXT NOT NULL CHECK (currency = 'RUB')
);
CREATE TABLE IF NOT EXISTS catalogs (
    store_id TEXT PRIMARY KEY REFERENCES stores(id), revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS products (
    store_id TEXT NOT NULL REFERENCES catalogs(store_id), sku TEXT NOT NULL,
    name TEXT NOT NULL, role TEXT NOT NULL, family TEXT NOT NULL, capacity INTEGER NOT NULL,
    unit_price_minor INTEGER NOT NULL CHECK (unit_price_minor > 0),
    stock INTEGER NOT NULL CHECK (stock >= 0),
    PRIMARY KEY (store_id, sku)
);
CREATE TABLE IF NOT EXISTS intents (
    store_id TEXT NOT NULL REFERENCES stores(id), id TEXT NOT NULL, buyer TEXT NOT NULL,
    criteria TEXT NOT NULL, state TEXT NOT NULL, current_version INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (store_id, id)
);
CREATE TABLE IF NOT EXISTS offers (
    store_id TEXT NOT NULL, intent_id TEXT NOT NULL, version INTEGER NOT NULL,
    catalog_revision INTEGER NOT NULL, state TEXT NOT NULL, amount_minor INTEGER, lines TEXT NOT NULL,
    PRIMARY KEY (store_id, intent_id, version),
    FOREIGN KEY (store_id, intent_id) REFERENCES intents(store_id, id)
);
CREATE TABLE IF NOT EXISTS orders (
    store_id TEXT NOT NULL, id TEXT NOT NULL, intent_id TEXT NOT NULL, offer_version INTEGER NOT NULL,
    state TEXT NOT NULL, amount_minor INTEGER NOT NULL,
    provider_id TEXT, confirmation_url TEXT, provider_status TEXT,
    PRIMARY KEY (store_id, id),
    UNIQUE (store_id, intent_id, offer_version),
    UNIQUE (store_id, provider_id),
    FOREIGN KEY (store_id, intent_id, offer_version) REFERENCES offers(store_id, intent_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_order ON orders(store_id, intent_id)
    WHERE state IN ('dispatching', 'unknown', 'awaiting_payment', 'paid');
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY, store_id TEXT NOT NULL REFERENCES stores(id),
    buyer TEXT, kind TEXT NOT NULL, entity_id TEXT NOT NULL, detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS intent_store_buyer ON intents(store_id, buyer);
CREATE INDEX IF NOT EXISTS event_store_buyer ON events(store_id, buyer, sequence);
"""

DEMO = {
    "studio": ("Studio Sound", (
        ("mic-1", "Динамический микрофон XLR", "microphone", "xlr", 1, 650000, 10),
        ("interface-2", "Аудиоинтерфейс с двумя входами XLR и двумя выходами для наушников",
         "interface", "xlr", 2, 950000, 5),
        ("headphones-1", "Закрытые студийные наушники", "headphones", "xlr", 1, 250000, 12),
        ("usb-mic", "Микрофон USB", "microphone", "usb", 1, 350000, 8),
        ("interface-1", "Аудиоинтерфейс с одним входом XLR", "interface", "xlr", 1, 500000, 4),
    )),
    "brew": ("Brew Supply", (
        ("mic-1", "Бумажные фильтры для воронки", "filters", "cone", 1, 60000, 40),
        ("dripper-1", "Керамическая воронка", "dripper", "cone", 2, 150000, 20),
        ("grinder-1", "Ручная кофемолка", "grinder", "cone", 1, 420000, 12),
        ("flat-filter", "Плоские бумажные фильтры", "filters", "flat", 1, 50000, 30),
    )),
}


def event(db, store_id, kind, entity_id, *, buyer=None, **detail):
    db.execute(
        "INSERT INTO events(store_id, buyer, kind, entity_id, detail) VALUES (?, ?, ?, ?, ?)",
        (store_id, buyer, kind, entity_id, json.dumps(detail)),
    )


def evaluate(products, criteria: Criteria, *, include_alternatives=False):
    candidates = []
    for family in {product["family"] for product in products}:
        groups = [
            sorted((
                p for p in products
                if p["role"] == need.role and p["family"] == family
                and p["stock"] >= need.quantity and p["capacity"] >= need.min_capacity
            ), key=lambda p: (p["unit_price_minor"], p["sku"]))[:2]
            for need in criteria.needs
        ]
        if not all(groups):
            continue
        best = tuple(group[0] for group in groups)
        bundles = [best]
        if include_alternatives:
            bundles.extend(best[:index] + (group[1],) + best[index + 1:]
                           for index, group in enumerate(groups) if len(group) > 1)
        for bundle in bundles:
            lines = [
                {key: product[key] for key in ("sku", "name", "unit_price_minor")}
                | {"quantity": need.quantity}
                for product, need in zip(bundle, criteria.needs)
            ]
            amount = sum(line["unit_price_minor"] * line["quantity"] for line in lines)
            candidates.append((amount, family, tuple(line["sku"] for line in lines), lines))
    if not candidates:
        return {"state": "unavailable", "amount_minor": None, "lines": []}
    candidates.sort(key=lambda candidate: candidate[:3])
    amount, chosen_family, _, lines = candidates[0]
    result = {
        "state": "ready" if amount <= criteria.budget_minor else "over_budget",
        "amount_minor": amount,
        "lines": lines,
    }
    if include_alternatives:
        result["alternatives"] = [
            {"amount_minor": cost, "family": family, "lines": items}
            for cost, family, _, items in candidates[1:4]
        ]
        needs = {need.role: need for need in criteria.needs}
        excluded = []
        for product in products:
            need = needs.get(product["role"])
            if need is None:
                continue
            if product["capacity"] < need.min_capacity:
                reason = "capacity"
            elif product["stock"] < need.quantity:
                reason = "stock"
            elif product["family"] != chosen_family:
                reason = "family"
            else:
                continue
            excluded.append({"sku": product["sku"], "name": product["name"], "reason": reason})
        result["excluded"] = excluded[:6]
    return result


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        # Keep database files private even when the operator's umask is permissive.
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.transaction() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def seed_demo(self):
        with self.transaction(write=True) as db:
            for store_id, (name, products) in DEMO.items():
                created = db.execute(
                    "INSERT OR IGNORE INTO stores VALUES (?, ?, 'RUB')", (store_id, name)
                ).rowcount
                if created:
                    db.execute("INSERT INTO catalogs(store_id) VALUES (?)", (store_id,))
                    db.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                   [(store_id, *product) for product in products])

    def provision_stores(self, names):
        with self.transaction(write=True) as db:
            for store_id, name in names.items():
                db.execute("INSERT OR IGNORE INTO stores VALUES (?, ?, 'RUB')", (store_id, name))
                db.execute("INSERT OR IGNORE INTO catalogs(store_id) VALUES (?)", (store_id,))

    @staticmethod
    def products(db, store_id):
        return db.execute(
            "SELECT sku, name, role, family, capacity, unit_price_minor, stock "
            "FROM products WHERE store_id=? ORDER BY unit_price_minor, sku",
            (store_id,),
        ).fetchall()

    def search(self, store_id, query="", max_price=None, *, offset=0, limit=20):
        tokens = query.casefold().split()
        with self.transaction() as db:
            return [
                dict(p) for p in self.products(db, store_id)
                if (max_price is None or p["unit_price_minor"] <= max_price * 100)
                and all(term in f"{p['name']} {p['sku']} {p['role']}".casefold() for term in tokens)
            ][offset:offset + limit]

    def availability(self, store_id, sku, quantity):
        with self.transaction() as db:
            row = db.execute("SELECT stock FROM products WHERE store_id=? AND sku=?",
                             (store_id, sku)).fetchone()
        if row is None:
            raise DomainError("product_not_found", 404)
        return {"sku": sku, "quantity": quantity, "available": row["stock"] >= quantity}

    def quote(self, store_id, criteria):
        with self.transaction() as db:
            return evaluate(self.products(db, store_id), criteria, include_alternatives=True) | {"currency": "RUB"}

    @staticmethod
    def intent(db, store_id, buyer, intent_id):
        row = db.execute("SELECT * FROM intents WHERE store_id=? AND buyer=? AND id=?",
                         (store_id, buyer, intent_id)).fetchone()
        if row is None:
            raise DomainError("intent_not_found", 404)
        return row

    @staticmethod
    def offer(db, intent, version=None):
        version = intent["current_version"] if version is None else version
        row = db.execute("SELECT * FROM offers WHERE store_id=? AND intent_id=? AND version=?",
                         (intent["store_id"], intent["id"], version)).fetchone()
        if row is None:
            return None
        return dict(row) | {"lines": json.loads(row["lines"]), "currency": "RUB"}

    def assess(self, db, intent):
        store_id, intent_id = intent["store_id"], intent["id"]
        result = evaluate(self.products(db, store_id), Criteria.model_validate_json(intent["criteria"]))
        previous = self.offer(db, intent)
        if previous is not None and all(previous[key] == value for key, value in result.items()):
            return
        revision = db.execute("SELECT revision FROM catalogs WHERE store_id=?", (store_id,)).fetchone()[0]
        version = intent["current_version"] + 1
        db.execute("INSERT INTO offers VALUES (?, ?, ?, ?, ?, ?, ?)", (
            store_id, intent_id, version, revision, result["state"], result["amount_minor"],
            json.dumps(result["lines"], ensure_ascii=False),
        ))
        db.execute("UPDATE intents SET current_version=?, state=? WHERE store_id=? AND id=?",
                   (version, result["state"], store_id, intent_id))
        event(db, store_id, "intent_assessed", intent_id, buyer=intent["buyer"],
              version=version, state=result["state"], amount_minor=result["amount_minor"])

    def reassess_catalog(self, db, store_id):
        db.execute("UPDATE catalogs SET revision=revision+1 WHERE store_id=?", (store_id,))
        intents = db.execute(
            "SELECT * FROM intents WHERE store_id=? AND state IN ('ready', 'over_budget', 'unavailable')",
            (store_id,),
        ).fetchall()
        for intent in intents:
            self.assess(db, intent)
        return len(intents)

    def put_product(self, store_id, sku, product: ProductInput):
        with self.transaction(write=True) as db:
            product_data = product.model_dump()
            db.execute("""
                INSERT INTO products(store_id, sku, name, role, family, capacity, unit_price_minor, stock)
                VALUES (:store_id, :sku, :name, :role, :family, :capacity, :unit_price_minor, :stock)
                ON CONFLICT(store_id, sku) DO UPDATE SET name=excluded.name, role=excluded.role,
                family=excluded.family, capacity=excluded.capacity,
                unit_price_minor=excluded.unit_price_minor, stock=excluded.stock
                """, product_data | {
                    "store_id": store_id, "sku": sku,
                })
            event(db, store_id, "catalog_product_updated", sku)
            evaluated = self.reassess_catalog(db, store_id)
        return {"sku": sku, "reassessed": evaluated}

    def save_intent(self, store_id, buyer, criteria, *, reuse_active=False):
        with self.transaction(write=True) as db:
            if reuse_active:
                active = db.execute("""
                    SELECT * FROM intents WHERE store_id=? AND buyer=?
                    AND state IN ('ready', 'over_budget', 'unavailable', 'checkout')
                    AND json_extract(criteria, '$.budget_minor')=?
                    ORDER BY rowid DESC
                    """, (store_id, buyer, criteria.budget_minor))
                needs = {need.role: need for need in criteria.needs}
                for row in active:
                    prior = Criteria.model_validate_json(row["criteria"])
                    if {need.role: need for need in prior.needs} == needs:
                        return self.intent_view(db, row)
            intent_id = str(uuid4())
            db.execute("INSERT INTO intents VALUES (?, ?, ?, ?, 'unavailable', 0)",
                       (store_id, intent_id, buyer, criteria.model_dump_json()))
            event(db, store_id, "intent_saved", intent_id, buyer=buyer)
            self.assess(db, self.intent(db, store_id, buyer, intent_id))
            return self.intent_view(db, self.intent(db, store_id, buyer, intent_id))

    def intent_view(self, db, intent):
        previous = db.execute(
            "SELECT amount_minor FROM offers WHERE store_id=? AND intent_id=? AND version=?",
            (intent["store_id"], intent["id"], intent["current_version"] - 1),
        ).fetchone()
        return {
            "id": intent["id"], "state": intent["state"],
            "criteria": json.loads(intent["criteria"]), "offer": self.offer(db, intent),
            "previous_amount_minor": previous["amount_minor"] if previous else None,
        }

    def overview(self, store_id, buyer):
        scope = (store_id, buyer, buyer)
        with self.transaction() as db:
            tracked = db.execute("""
                SELECT count(*) AS tracked, count(o.amount_minor) AS priced,
                       coalesce(sum(o.amount_minor), 0) AS potential_minor
                FROM intents i JOIN offers o ON o.store_id=i.store_id
                  AND o.intent_id=i.id AND o.version=i.current_version
                WHERE i.store_id=? AND (? IS NULL OR i.buyer=?)
                  AND i.state IN ('ready', 'over_budget', 'unavailable')
                """, scope).fetchone()
            recovered = db.execute("""
                SELECT count(*) FROM intents i
                WHERE i.store_id=? AND (? IS NULL OR i.buyer=?) AND EXISTS (
                    SELECT 1 FROM offers o JOIN offers p ON p.store_id=o.store_id
                      AND p.intent_id=o.intent_id AND p.version=o.version-1
                    WHERE o.store_id=i.store_id AND o.intent_id=i.id AND o.state='ready'
                      AND p.state IN ('over_budget', 'unavailable')
                )
                """, scope).fetchone()[0]
            orders = db.execute("""
                SELECT count(*) AS confirmed, count(CASE WHEN o.state='paid' THEN 1 END) AS paid
                FROM orders o JOIN intents i ON i.store_id=o.store_id AND i.id=o.intent_id
                WHERE i.store_id=? AND (? IS NULL OR i.buyer=?)
                """, scope).fetchone()
            activity = db.execute("""
                SELECT sequence, kind, entity_id, detail, created_at FROM events
                WHERE store_id=? AND (? IS NULL OR buyer=?) ORDER BY sequence DESC LIMIT 15
                """, scope).fetchall()
        return dict(tracked) | dict(orders) | {
            "recovered": recovered,
            "activity": [dict(row) | {"detail": json.loads(row["detail"])} for row in activity],
        }

    def get_intent(self, store_id, buyer, intent_id):
        with self.transaction() as db:
            return self.intent_view(db, self.intent(db, store_id, buyer, intent_id))

    def list_intents(self, store_id, buyer):
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM intents WHERE store_id=? AND buyer=? ORDER BY rowid DESC LIMIT 50",
                              (store_id, buyer)).fetchall()
            return [self.intent_view(db, row) for row in rows]

    def cancel_intent(self, store_id, buyer, intent_id):
        with self.transaction(write=True) as db:
            intent = self.intent(db, store_id, buyer, intent_id)
            if intent["state"] in {"checkout", "converted"}:
                raise DomainError("intent_in_checkout")
            if intent["state"] != "canceled":
                db.execute("UPDATE intents SET state='canceled' WHERE store_id=? AND id=?", (store_id, intent_id))
                event(db, store_id, "intent_canceled", intent_id, buyer=buyer)

    def events(self, store_id, buyer, after=0):
        with self.transaction() as db:
            rows = db.execute(
                "SELECT sequence, kind, entity_id, detail, created_at FROM events "
                "WHERE store_id=? AND (? IS NULL OR buyer=?) AND sequence>? ORDER BY sequence LIMIT 100",
                (store_id, buyer, buyer, after),
            ).fetchall()
        return [dict(row) | {"detail": json.loads(row["detail"])} for row in rows]
