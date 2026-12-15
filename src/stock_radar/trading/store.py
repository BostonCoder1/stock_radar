"""Private SQLite journal. Kill and fills share the same serialized boundary."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Iterator, cast

from .contracts import Record


class TradingError(ValueError):
    """Safe, user-visible control or execution rejection."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def encode(value: object) -> str:
    return json.dumps(
        value,
        default=str,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise TradingError("Paper store may not be a symbolic link")
        with self.transaction() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY, source_key TEXT UNIQUE NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS activity (id INTEGER PRIMARY KEY, body TEXT NOT NULL);
            """
            )
            connection.execute(
                "INSERT OR IGNORE INTO bot VALUES (1, ?)",
                (
                    encode(
                        {
                            "state": "DISABLED",
                            "authorized": False,
                            "epoch": 0,
                            "config": None,
                            "portfolio": None,
                            "inflight": None,
                            "cycles": 0,
                            "model_calls": 0,
                            "daily_trades": 0,
                            "last_execution": None,
                            "next_execution": None,
                            "kill": None,
                            "reason": "Not configured",
                            "cursor": None,
                        }
                    ),
                ),
            )
        os.chmod(self.path, 0o600)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self.path, timeout=5, isolation_level=None
        )
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            if connection.in_transaction:
                connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def read(connection: sqlite3.Connection) -> Record:
        return cast(
            Record,
            json.loads(
                connection.execute(
                    "SELECT body FROM bot WHERE id=1"
                ).fetchone()[0]
            ),
        )

    @staticmethod
    def save(connection: sqlite3.Connection, state: Record) -> None:
        connection.execute(
            "UPDATE bot SET body=? WHERE id=1", (encode(state),)
        )

    @staticmethod
    def log(connection: sqlite3.Connection, event: Record) -> None:
        connection.execute(
            "INSERT INTO activity(body) VALUES (?)", (encode(event),)
        )

    def status(self) -> Record:
        with self.transaction() as connection:
            state = self.read(connection)
        state.pop("review_nonce", None)
        return {"label": "PAPER TRADING — NO BROKERAGE CONNECTION", **state}

    def rows(self, table: str) -> list[Record]:
        if table not in {"orders", "activity"}:
            raise TradingError("Unknown journal")
        with self.transaction() as connection:
            rows = connection.execute(
                f"SELECT body FROM {table} ORDER BY rowid DESC LIMIT 500"
            ).fetchall()
        return [json.loads(row[0]) for row in rows]


def control_token(directory: Path) -> str:
    """One local account; token never returned by unauthenticated HTTP endpoints."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "control.token"
    if path.is_symlink():
        raise TradingError("Control token may not be a symbolic link")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.stat().st_mode & 0o077:
            raise TradingError("Control token permissions must be 0600")
    else:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(secrets.token_urlsafe(48))
    value = path.read_text().strip()
    if len(value) < 32:
        raise TradingError("Invalid local control token")
    return value
