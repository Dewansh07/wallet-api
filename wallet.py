"""SQLite storage for wallet accounts, deposits and transfers."""

import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

# sqlite INTEGER max
MAX_BALANCE_PAISE = 2**63 - 1

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "wallet.sqlite3"

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY,
        balance_paise INTEGER NOT NULL DEFAULT 0
            CHECK (typeof(balance_paise) = 'integer' AND balance_paise >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transfer_retries (
        key TEXT PRIMARY KEY NOT NULL,
        fingerprint TEXT NOT NULL,
        outcome TEXT NOT NULL,
        body TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deposit_retries (
        account_id INTEGER NOT NULL,
        key TEXT NOT NULL,
        amount_paise INTEGER NOT NULL,
        balance_paise INTEGER NOT NULL,
        PRIMARY KEY (account_id, key)
    )
    """,
]


class WalletBusy(Exception):
    pass


class Wallet:
    def __init__(self, db_path=DEFAULT_DB_PATH, busy_timeout=5.0):
        self.db_path = db_path
        self.busy_timeout = busy_timeout

        with self._connect(write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)

    @contextmanager
    def _connect(self, write=False):
        try:
            with closing(sqlite3.connect(self.db_path, timeout=self.busy_timeout)) as db:
                with db:
                    if write:
                        db.execute("BEGIN IMMEDIATE")
                    yield db
        except sqlite3.OperationalError as e:
            msg = str(e)
            if "locked" in msg or "busy" in msg:
                raise WalletBusy() from e
            raise

    @staticmethod
    def _get_balance(db, account_id):
        if not isinstance(account_id, str) or not account_id.isascii():
            return None

        # stops '01' from matching id 1
        row = db.execute(
            "SELECT balance_paise FROM accounts WHERE id = :id AND CAST(id AS TEXT) = :id",
            {"id": account_id},
        ).fetchone()
        if row is None:
            return None
        return row[0]

    def create_account(self):
        with self._connect(write=True) as db:
            cursor = db.execute("INSERT INTO accounts DEFAULT VALUES")
            return str(cursor.lastrowid), 0

    def balance(self, account_id):
        with self._connect() as db:
            return self._get_balance(db, account_id)

    def deposit(self, account_id, amount_paise, idempotency_key=None):
        with self._connect(write=True) as db:
            balance = self._get_balance(db, account_id)
            if balance is None:
                return "not_found", None

            if idempotency_key:
                row = db.execute(
                    "SELECT amount_paise, balance_paise FROM deposit_retries "
                    "WHERE account_id = ? AND key = ?",
                    (account_id, idempotency_key),
                ).fetchone()
                if row is not None:
                    saved_amount, saved_balance = row
                    if saved_amount != amount_paise:
                        return "key_conflict", None
                    return "ok", saved_balance

            new_balance = balance + amount_paise
            if new_balance > MAX_BALANCE_PAISE:
                return "balance_too_large", None

            db.execute(
                "UPDATE accounts SET balance_paise = ? WHERE id = ?",
                (new_balance, account_id),
            )
            if idempotency_key:
                db.execute(
                    "INSERT INTO deposit_retries (account_id, key, amount_paise, balance_paise) "
                    "VALUES (?, ?, ?, ?)",
                    (account_id, idempotency_key, amount_paise, new_balance),
                )
            return "ok", new_balance

    def transfer(self, source, destination, amount_paise, idempotency_key=None):
        fingerprint = json.dumps([source, destination, amount_paise])

        with self._connect(write=True) as db:
            if idempotency_key:
                row = db.execute(
                    "SELECT fingerprint, body FROM transfer_retries WHERE key = ?",
                    (idempotency_key,),
                ).fetchone()
                if row is not None:
                    saved_fingerprint, saved_body = row
                    if saved_fingerprint != fingerprint:
                        return "key_conflict", {
                            "error": "idempotency key was already used for another transfer"
                        }
                    return "ok", json.loads(saved_body)

            outcome, body = self._move_money(db, source, destination, amount_paise)

            # only successes are saved, so a refused transfer can be retried later
            if idempotency_key and outcome == "ok":
                db.execute(
                    "INSERT INTO transfer_retries (key, fingerprint, outcome, body) VALUES (?, ?, ?, ?)",
                    (idempotency_key, fingerprint, outcome, json.dumps(body)),
                )
            return outcome, body

    def _move_money(self, db, source, destination, amount_paise):
        if source == destination:
            return "same_account", {"error": "source and destination must differ"}

        source_balance = self._get_balance(db, source)
        destination_balance = self._get_balance(db, destination)

        if source_balance is None or destination_balance is None:
            return "not_found", {"error": "account not found"}
        if source_balance < amount_paise:
            return "insufficient_funds", {"error": "insufficient funds"}
        if destination_balance + amount_paise > MAX_BALANCE_PAISE:
            return "balance_too_large", {"error": "destination balance would be too large"}

        source_balance -= amount_paise
        destination_balance += amount_paise

        db.executemany(
            "UPDATE accounts SET balance_paise = ? WHERE id = ?",
            [(source_balance, source), (destination_balance, destination)],
        )

        return "ok", {
            "source_account_id": source,
            "destination_account_id": destination,
            "amount_paise": amount_paise,
            "source_balance_paise": source_balance,
            "destination_balance_paise": destination_balance,
        }
