"""SQLite storage: invoices, observed transfers, scan cursors and a webhook outbox.

State changes and the webhook events they cause are written in one transaction
(transactional outbox), so a crash can never leave a paid invoice without its
"invoice.paid" event, or an event for a change that was rolled back.
"""
import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager

from .models import Invoice, InvoiceStatus, Transfer

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    order_id TEXT UNIQUE,
    chain_id INTEGER NOT NULL,
    token TEXT NOT NULL,
    token_address TEXT NOT NULL,
    decimals INTEGER NOT NULL,
    pay_to TEXT NOT NULL,
    amount_requested TEXT NOT NULL,
    amount_due TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    start_block INTEGER NOT NULL DEFAULT 0,
    closed_at REAL,
    received_confirmed TEXT NOT NULL DEFAULT '0',
    received_pending TEXT NOT NULL DEFAULT '0',
    late INTEGER NOT NULL DEFAULT 0,
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS invoices_by_address ON invoices (chain_id, pay_to, created_at);
CREATE INDEX IF NOT EXISTS invoices_by_status ON invoices (chain_id, status);

CREATE TABLE IF NOT EXISTS transfers (
    chain_id INTEGER NOT NULL,
    tx_hash TEXT NOT NULL,
    log_index INTEGER NOT NULL,
    block_number INTEGER NOT NULL,
    block_hash TEXT NOT NULL,
    token_address TEXT NOT NULL,
    from_address TEXT NOT NULL,
    to_address TEXT NOT NULL,
    amount TEXT NOT NULL,
    seen_at REAL NOT NULL,
    invoice_id TEXT,
    removed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chain_id, tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS transfers_by_invoice ON transfers (invoice_id);
CREATE INDEX IF NOT EXISTS transfers_by_block ON transfers (chain_id, block_number);

CREATE TABLE IF NOT EXISTS cursors (
    chain_id INTEGER PRIMARY KEY,
    block INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    invoice_id TEXT,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    delivered_at REAL,
    failed INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS events_due ON events (delivered_at, failed, next_attempt_at);
"""

_INVOICE_COLUMNS = (
    "id", "order_id", "chain_id", "token", "token_address", "decimals", "pay_to",
    "amount_requested", "amount_due", "mode", "status", "created_at", "expires_at",
    "start_block", "closed_at", "received_confirmed", "received_pending", "late", "metadata",
)
_TRANSFER_COLUMNS = (
    "chain_id", "tx_hash", "log_index", "block_number", "block_hash", "token_address",
    "from_address", "to_address", "amount", "seen_at", "invoice_id", "removed",
)


class Store:
    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        """Run a block atomically. Nested calls join the outer transaction."""
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer:
                    self._db.execute("ROLLBACK")
                raise
            self._depth -= 1
            if outer:
                self._db.execute("COMMIT")

    def _rows(self, sql, params=()):
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _run(self, sql, params=()):
        with self._lock:
            return self._db.execute(sql, params)

    # -- invoices ---------------------------------------------------------
    @staticmethod
    def _invoice_values(inv: Invoice) -> tuple:
        return (
            inv.id, inv.order_id, inv.chain_id, inv.token, inv.token_address, inv.decimals,
            inv.pay_to, str(inv.amount_requested), str(inv.amount_due), inv.mode,
            inv.status.value, inv.created_at, inv.expires_at, inv.start_block, inv.closed_at,
            str(inv.received_confirmed), str(inv.received_pending), int(inv.late),
            json.dumps(inv.metadata, sort_keys=True),
        )

    @staticmethod
    def _to_invoice(row) -> Invoice:
        return Invoice(
            id=row["id"], order_id=row["order_id"], chain_id=row["chain_id"], token=row["token"],
            token_address=row["token_address"], decimals=row["decimals"], pay_to=row["pay_to"],
            amount_requested=int(row["amount_requested"]), amount_due=int(row["amount_due"]),
            mode=row["mode"], status=InvoiceStatus(row["status"]), created_at=row["created_at"],
            expires_at=row["expires_at"], start_block=row["start_block"], closed_at=row["closed_at"],
            received_confirmed=int(row["received_confirmed"]),
            received_pending=int(row["received_pending"]), late=bool(row["late"]),
            metadata=json.loads(row["metadata"]),
        )

    def insert_invoice(self, inv: Invoice) -> None:
        placeholders = ",".join("?" * len(_INVOICE_COLUMNS))
        self._run(f"INSERT INTO invoices ({','.join(_INVOICE_COLUMNS)}) VALUES ({placeholders})",
                  self._invoice_values(inv))

    def update_invoice(self, inv: Invoice) -> None:
        self._run(
            "UPDATE invoices SET status=?, closed_at=?, received_confirmed=?, received_pending=?, late=? "
            "WHERE id=?",
            (inv.status.value, inv.closed_at, str(inv.received_confirmed),
             str(inv.received_pending), int(inv.late), inv.id),
        )

    def get_invoice(self, invoice_id: str):
        rows = self._rows("SELECT * FROM invoices WHERE id=?", (invoice_id,))
        return self._to_invoice(rows[0]) if rows else None

    def get_invoice_by_order(self, order_id: str):
        rows = self._rows("SELECT * FROM invoices WHERE order_id=?", (order_id,))
        return self._to_invoice(rows[0]) if rows else None

    def open_invoices(self, chain_id: int) -> list:
        rows = self._rows("SELECT * FROM invoices WHERE chain_id=? AND status IN ('pending','confirming')",
                          (chain_id,))
        return [self._to_invoice(r) for r in rows]

    def busy_addresses(self, chain_id: int, closed_after: float) -> set:
        """Addresses with an open invoice, or one closed recently (quarantine)."""
        rows = self._rows(
            "SELECT DISTINCT pay_to FROM invoices WHERE chain_id=? AND (closed_at IS NULL OR closed_at>?)",
            (chain_id, closed_after),
        )
        return {r["pay_to"] for r in rows}

    def busy_amounts(self, chain_id: int, token_address: str, pay_to: str, closed_after: float) -> set:
        rows = self._rows(
            "SELECT amount_due FROM invoices WHERE chain_id=? AND token_address=? AND pay_to=? "
            "AND (closed_at IS NULL OR closed_at>?)",
            (chain_id, token_address, pay_to, closed_after),
        )
        return {int(r["amount_due"]) for r in rows}

    def latest_invoice_for(self, chain_id, pay_to, token_address, created_before, block_number,
                           amount_due=None):
        sql = ("SELECT * FROM invoices WHERE chain_id=? AND pay_to=? AND token_address=? "
               "AND created_at<=? AND start_block<=?")
        params = [chain_id, pay_to, token_address, created_before, block_number]
        if amount_due is not None:
            sql += " AND amount_due=?"
            params.append(str(amount_due))
        rows = self._rows(sql + " ORDER BY created_at DESC, rowid DESC LIMIT 1", params)
        return self._to_invoice(rows[0]) if rows else None

    # -- transfers --------------------------------------------------------
    @staticmethod
    def _to_transfer(row) -> Transfer:
        return Transfer(
            chain_id=row["chain_id"], tx_hash=row["tx_hash"], log_index=row["log_index"],
            block_number=row["block_number"], block_hash=row["block_hash"],
            token_address=row["token_address"], from_address=row["from_address"],
            to_address=row["to_address"], amount=int(row["amount"]), seen_at=row["seen_at"],
            invoice_id=row["invoice_id"], removed=bool(row["removed"]),
        )

    def insert_transfer(self, t: Transfer) -> None:
        placeholders = ",".join("?" * len(_TRANSFER_COLUMNS))
        self._run(
            f"INSERT INTO transfers ({','.join(_TRANSFER_COLUMNS)}) VALUES ({placeholders})",
            (t.chain_id, t.tx_hash, t.log_index, t.block_number, t.block_hash, t.token_address,
             t.from_address, t.to_address, str(t.amount), t.seen_at, t.invoice_id, int(t.removed)),
        )

    def get_transfer(self, key: tuple):
        rows = self._rows("SELECT * FROM transfers WHERE chain_id=? AND tx_hash=? AND log_index=?", key)
        return self._to_transfer(rows[0]) if rows else None

    def update_transfer_block(self, key: tuple, block_number: int, block_hash: str) -> None:
        self._run("UPDATE transfers SET block_number=?, block_hash=?, removed=0 "
                  "WHERE chain_id=? AND tx_hash=? AND log_index=?", (block_number, block_hash, *key))

    def mark_transfer_removed(self, key: tuple) -> None:
        self._run("UPDATE transfers SET removed=1 WHERE chain_id=? AND tx_hash=? AND log_index=?", key)

    def transfers_in_range(self, chain_id: int, from_block: int, to_block: int) -> list:
        rows = self._rows(
            "SELECT * FROM transfers WHERE chain_id=? AND block_number BETWEEN ? AND ? AND removed=0",
            (chain_id, from_block, to_block),
        )
        return [self._to_transfer(r) for r in rows]

    def transfers_for_invoice(self, invoice_id: str) -> list:
        rows = self._rows("SELECT * FROM transfers WHERE invoice_id=? AND removed=0 "
                          "ORDER BY block_number, log_index", (invoice_id,))
        return [self._to_transfer(r) for r in rows]

    def unattributed_transfers(self, chain_id: int) -> list:
        rows = self._rows("SELECT * FROM transfers WHERE chain_id=? AND invoice_id IS NULL AND removed=0 "
                          "ORDER BY block_number, log_index", (chain_id,))
        return [self._to_transfer(r) for r in rows]

    # -- scan cursors -----------------------------------------------------
    def get_cursor(self, chain_id: int):
        rows = self._rows("SELECT block FROM cursors WHERE chain_id=?", (chain_id,))
        return rows[0]["block"] if rows else None

    def set_cursor(self, chain_id: int, block: int) -> None:
        self._run("INSERT INTO cursors (chain_id, block) VALUES (?, ?) "
                  "ON CONFLICT(chain_id) DO UPDATE SET block=excluded.block", (chain_id, block))

    # -- webhook outbox ---------------------------------------------------
    def add_event(self, event_type: str, invoice_id, data: dict, now: float) -> str:
        event_id = "evt_" + secrets.token_hex(12)
        payload = json.dumps({"id": event_id, "type": event_type, "created_at": int(now), "data": data},
                             sort_keys=True)
        self._run("INSERT INTO events (id, type, invoice_id, payload, created_at, next_attempt_at) "
                  "VALUES (?, ?, ?, ?, ?, ?)", (event_id, event_type, invoice_id, payload, now, now))
        return event_id

    def due_events(self, now: float, limit: int = 50) -> list:
        rows = self._rows(
            "SELECT id, payload, attempts FROM events WHERE delivered_at IS NULL AND failed=0 "
            "AND next_attempt_at<=? ORDER BY created_at, rowid LIMIT ?", (now, limit),
        )
        return [dict(r) for r in rows]

    def mark_event_delivered(self, event_id: str, now: float) -> None:
        self._run("UPDATE events SET delivered_at=?, attempts=attempts+1, last_error=NULL WHERE id=?",
                  (now, event_id))

    def mark_event_retry(self, event_id: str, attempts: int, next_attempt_at: float, error: str,
                         failed: bool) -> None:
        self._run("UPDATE events SET attempts=?, next_attempt_at=?, last_error=?, failed=? WHERE id=?",
                  (attempts, next_attempt_at, error[:500], int(failed), event_id))

    def events(self, invoice_id=None) -> list:
        sql = "SELECT * FROM events"
        params = ()
        if invoice_id is not None:
            sql += " WHERE invoice_id=?"
            params = (invoice_id,)
        rows = self._rows(sql + " ORDER BY created_at, rowid", params)
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]
