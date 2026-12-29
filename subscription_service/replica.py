"""Локальная SQLite read-model, tombstones и outbox публичного сервиса."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(slots=True)
class CachedResponse:
    body: bytes
    status_code: int
    headers: dict[str, str]
    synced_at: str
    operation: str
    hwid: str


class Replica:
    """Небольшая автономная БД без ORM и зависимостей панели.

    В файле есть секретные subscription tokens и уже выданные конфиги. Каталог
    создаётся с правами 0700, файл — 0600; в Docker его нужно монтировать на
    постоянный том и не публиковать в репозитории.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS subscriptions (
                    token TEXT PRIMARY KEY,
                    catalog_at TEXT NOT NULL,
                    content_synced_at TEXT,
                    catalog_ready INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS responses (
                    token TEXT NOT NULL REFERENCES subscriptions(token) ON DELETE CASCADE,
                    cache_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    hwid TEXT NOT NULL DEFAULT '',
                    body BLOB NOT NULL,
                    status_code INTEGER NOT NULL,
                    headers_json TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (token, cache_key)
                );
                CREATE INDEX IF NOT EXISTS responses_device_idx
                    ON responses(token, hwid);
                CREATE TABLE IF NOT EXISTS devices (
                    token TEXT NOT NULL REFERENCES subscriptions(token) ON DELETE CASCADE,
                    device_id INTEGER NOT NULL,
                    hwid TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    pending_revoke INTEGER NOT NULL DEFAULT 0,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (token, device_id)
                );
                CREATE INDEX IF NOT EXISTS devices_hwid_idx
                    ON devices(token, hwid);
                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT NOT NULL REFERENCES subscriptions(token) ON DELETE CASCADE,
                    device_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    UNIQUE(token, device_id)
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA busy_timeout = 10000")
        return db

    @staticmethod
    def cache_key(payload: Mapping[str, Any]) -> str:
        operation = str(payload.get("_operation") or "render")
        if operation == "render":
            if "text/html" in str(payload.get("accept") or "").lower():
                variant = "page"
            else:
                variant = (
                    str(payload.get("client_type") or "")
                    or f"ua:{payload.get('user_agent') or ''}"
                )
        elif operation in {"usage", "analytics"}:
            variant = f"{payload.get('start') or ''}:{payload.get('end') or ''}"
        else:
            variant = ""
        normalized = json.dumps(
            [operation, variant, payload.get("x_hwid") or ""],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(normalized.encode()).hexdigest()

    def ensure_subscription(self, token: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO subscriptions(token, catalog_at) VALUES (?, ?)",
                (token, utcnow()),
            )

    def put_response(
        self,
        token: str,
        payload: Mapping[str, Any],
        *,
        body: bytes,
        status_code: int,
        headers: Mapping[str, str],
    ) -> None:
        if status_code != 200:
            self.drop_response(token, payload)
            return
        operation = str(payload.get("_operation") or "render")
        hwid = str(payload.get("x_hwid") or "")
        now = utcnow()
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO subscriptions(token, catalog_at) VALUES (?, ?)",
                (token, now),
            )
            db.execute(
                """
                INSERT INTO responses(
                    token, cache_key, operation, hwid, body, status_code, headers_json, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(token, cache_key) DO UPDATE SET
                    operation=excluded.operation, hwid=excluded.hwid, body=excluded.body,
                    status_code=excluded.status_code, headers_json=excluded.headers_json,
                    synced_at=excluded.synced_at
                """,
                (
                    token,
                    self.cache_key(payload),
                    operation,
                    hwid,
                    body,
                    status_code,
                    json.dumps(dict(headers), ensure_ascii=False),
                    now,
                ),
            )

    def drop_response(self, token: str, payload: Mapping[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "DELETE FROM responses WHERE token = ? AND cache_key = ?",
                (token, self.cache_key(payload)),
            )

    def get_response(
        self, token: str, payload: Mapping[str, Any]
    ) -> CachedResponse | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM responses WHERE token = ? AND cache_key = ?",
                (token, self.cache_key(payload)),
            ).fetchone()
        if row is None:
            return None
        return CachedResponse(
            body=row["body"],
            status_code=row["status_code"],
            headers=json.loads(row["headers_json"]),
            synced_at=row["synced_at"],
            operation=row["operation"],
            hwid=row["hwid"],
        )

    def replace_catalog(self, users: list[dict[str, Any]]) -> None:
        now = utcnow()
        incoming_tokens = {str(user["token"]) for user in users}
        with self.connect() as db:
            existing = {
                row["token"] for row in db.execute("SELECT token FROM subscriptions")
            }
            for token in existing - incoming_tokens:
                db.execute("DELETE FROM subscriptions WHERE token = ?", (token,))
            for user in users:
                token = str(user["token"])
                db.execute(
                    """
                    INSERT INTO subscriptions(token, catalog_at, catalog_ready) VALUES (?, ?, 1)
                    ON CONFLICT(token) DO UPDATE SET
                        catalog_at=excluded.catalog_at, catalog_ready=1
                    """,
                    (token, now),
                )
                devices = user.get("devices") or []
                incoming_ids = {int(device["id"]) for device in devices}
                rows = db.execute(
                    "SELECT device_id, hwid, pending_revoke FROM devices WHERE token = ?",
                    (token,),
                ).fetchall()
                for row in rows:
                    if (
                        int(row["device_id"]) not in incoming_ids
                        and not row["pending_revoke"]
                    ):
                        db.execute(
                            "DELETE FROM responses WHERE token = ? AND hwid = ?",
                            (token, row["hwid"]),
                        )
                        db.execute(
                            "DELETE FROM devices WHERE token = ? AND device_id = ?",
                            (token, row["device_id"]),
                        )
                pending_ids = {
                    int(row["device_id"]) for row in rows if row["pending_revoke"]
                }
                for device in devices:
                    device_id = int(device["id"])
                    if device_id in pending_ids:
                        continue
                    metadata = {
                        key: value
                        for key, value in device.items()
                        if key != "vless_uuid_expires_at"
                    }
                    db.execute(
                        """
                        INSERT INTO devices(token, device_id, hwid, metadata_json, synced_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(token, device_id) DO UPDATE SET
                            hwid=excluded.hwid, metadata_json=excluded.metadata_json,
                            synced_at=excluded.synced_at
                        """,
                        (
                            token,
                            device_id,
                            str(device["hwid"]),
                            json.dumps(metadata, ensure_ascii=False),
                            now,
                        ),
                    )
            db.execute(
                "INSERT INTO meta(key, value) VALUES ('last_catalog_success', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (now,),
            )

    def has_catalog(self, token: str) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT catalog_ready FROM subscriptions WHERE token = ?", (token,)
            ).fetchone()
        return bool(row and row["catalog_ready"])

    def device(self, token: str, device_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM devices WHERE token = ? AND device_id = ?",
                (token, device_id),
            ).fetchone()
        return self._device_dict(row) if row is not None else None

    @staticmethod
    def _device_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = json.loads(row["metadata_json"])
        result.update(
            {
                "id": row["device_id"],
                "hwid": row["hwid"],
                "pending_revoke": bool(row["pending_revoke"]),
            }
        )
        return result

    def devices(
        self, token: str, *, include_pending: bool = False
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM devices WHERE token = ?"
        if not include_pending:
            query += " AND pending_revoke = 0"
        with self.connect() as db:
            rows = db.execute(query + " ORDER BY device_id", (token,)).fetchall()
        return [self._device_dict(row) for row in rows]

    def batch_devices(self, token: str) -> list[dict[str, Any]]:
        return self.devices(token, include_pending=False)

    def is_hwid_pending(self, token: str, hwid: str | None) -> bool:
        if not hwid:
            return False
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM devices WHERE token = ? AND hwid = ? AND pending_revoke = 1",
                (token, hwid),
            ).fetchone()
        return row is not None

    def queue_revoke(self, token: str, device_id: int) -> bool:
        now = utcnow()
        with self.connect() as db:
            row = db.execute(
                "SELECT hwid FROM devices WHERE token = ? AND device_id = ?",
                (token, device_id),
            ).fetchone()
            if row is None:
                return False
            db.execute(
                "UPDATE devices SET pending_revoke = 1 WHERE token = ? AND device_id = ?",
                (token, device_id),
            )
            db.execute(
                """
                INSERT INTO outbox(token, device_id, created_at, next_attempt_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(token, device_id) DO UPDATE SET next_attempt_at=excluded.next_attempt_at
                """,
                (token, device_id, now, now),
            )
            db.execute(
                "DELETE FROM responses WHERE token = ? AND hwid = ?",
                (token, row["hwid"]),
            )
            return True

    def complete_revoke(self, token: str, device_id: int) -> None:
        with self.connect() as db:
            row = db.execute(
                "SELECT hwid FROM devices WHERE token = ? AND device_id = ?",
                (token, device_id),
            ).fetchone()
            if row is not None:
                db.execute(
                    "DELETE FROM responses WHERE token = ? AND hwid = ?",
                    (token, row["hwid"]),
                )
                db.execute(
                    "DELETE FROM devices WHERE token = ? AND device_id = ?",
                    (token, device_id),
                )
            db.execute(
                "DELETE FROM outbox WHERE token = ? AND device_id = ?",
                (token, device_id),
            )

    def due_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT * FROM outbox WHERE next_attempt_at <= ?
                ORDER BY id LIMIT ?
                """,
                (utcnow(), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def retry_outbox(self, command_id: int, delay: float) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE outbox SET attempts = attempts + 1 WHERE id = ?", (command_id,)
            )
            db.execute(
                "UPDATE outbox SET next_attempt_at = ? WHERE id = ?",
                (
                    datetime.fromtimestamp(
                        datetime.now(UTC).timestamp() + delay, UTC
                    ).isoformat(),
                    command_id,
                ),
            )

    def outbox_attempts(self, command_id: int) -> int:
        with self.connect() as db:
            row = db.execute(
                "SELECT attempts FROM outbox WHERE id = ?", (command_id,)
            ).fetchone()
        return int(row["attempts"]) if row is not None else 0

    def batch_tokens(self, limit: int) -> list[str]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT token FROM subscriptions
                ORDER BY COALESCE(content_synced_at, ''), token LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [str(row["token"]) for row in rows]

    def mark_content_synced(self, token: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE subscriptions SET content_synced_at = ? WHERE token = ?",
                (utcnow(), token),
            )

    def stats(self) -> dict[str, int | str | None]:
        with self.connect() as db:
            subscriptions = db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[
                0
            ]
            queued = db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            row = db.execute(
                "SELECT value FROM meta WHERE key = 'last_catalog_success'"
            ).fetchone()
        return {
            "cached_subscriptions": subscriptions,
            "queued_revokes": queued,
            "last_catalog_success": row[0] if row else None,
        }
