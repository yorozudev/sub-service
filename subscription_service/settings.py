"""Изолированные настройки публичного сервиса; config.py панели здесь не импортируется."""

from __future__ import annotations

import os
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


PANEL_CONTROL_URL = os.getenv("PANEL_CONTROL_URL", "").strip().rstrip("/")
CONTROL_SECRET = os.getenv("SUBSCRIPTION_CONTROL_SECRET", "")
CONTROL_TIMEOUT = float(os.getenv("PANEL_CONTROL_TIMEOUT", "30"))
CONTROL_TLS_VERIFY: bool | str = env_bool("PANEL_CONTROL_TLS_VERIFY", True)
if os.getenv("PANEL_CONTROL_CA_BUNDLE"):
    CONTROL_TLS_VERIFY = os.environ["PANEL_CONTROL_CA_BUNDLE"]

LEGACY_LINK_ENABLED = env_bool("SUBSCRIPTION_LEGACY_LINK_ENABLED", True)
PUBLIC_PATH = os.getenv(
    "SUBSCRIPTION_PUBLIC_PATH", os.getenv("XRAY_SUBSCRIPTION_PATH", "sub")
).strip("/")
PUBLIC_PREFIX = f"/{PUBLIC_PATH}" if PUBLIC_PATH else ""
PUBLIC_ORIGIN = (
    os.getenv("SUBSCRIPTION_PUBLIC_ORIGIN", "https://subscription.invalid")
    .strip()
    .rstrip("/")
)

# Базовая защита публичных subscription endpoint от перебора token и флуда.
RATE_LIMIT_ENABLED = env_bool("SUBSCRIPTION_RATE_LIMIT_ENABLED", True)
RATE_LIMIT_REQUESTS = max(1, int(os.getenv("SUBSCRIPTION_RATE_LIMIT_REQUESTS", "120")))
RATE_LIMIT_WINDOW = max(
    1.0, float(os.getenv("SUBSCRIPTION_RATE_LIMIT_WINDOW", "60"))
)

# Автономная read-model и очередь записей. Это единственное постоянное состояние
# публичного сервиса; общие DB/Redis панели ему по-прежнему не нужны.
REPLICA_PATH = Path(
    os.getenv(
        "SUBSCRIPTION_REPLICA_PATH", _PROJECT_ROOT / "data" / "subscription.sqlite3"
    )
)
SYNC_ENABLED = env_bool("SUBSCRIPTION_SYNC_ENABLED", True)
SYNC_INTERVAL = max(5.0, float(os.getenv("SUBSCRIPTION_SYNC_INTERVAL", "300")))
SYNC_BATCH_SIZE = max(1, int(os.getenv("SUBSCRIPTION_SYNC_BATCH_SIZE", "10")))
SYNC_CATALOG_PAGE_SIZE = max(
    1, min(500, int(os.getenv("SUBSCRIPTION_SYNC_CATALOG_PAGE_SIZE", "200")))
)
SYNC_CLIENT_TYPES = tuple(
    value.strip()
    for value in os.getenv("SUBSCRIPTION_SYNC_CLIENT_TYPES", "v2ray-json,incy").split(
        ","
    )
    if value.strip()
)
OUTBOX_RETRY_BASE = max(1.0, float(os.getenv("SUBSCRIPTION_OUTBOX_RETRY_BASE", "15")))
OUTBOX_RETRY_MAX = max(
    OUTBOX_RETRY_BASE, float(os.getenv("SUBSCRIPTION_OUTBOX_RETRY_MAX", "3600"))
)

LISTEN_HOST = os.getenv("SUBSCRIPTION_SERVICE_HOST", "0.0.0.0")
LISTEN_PORT = int(os.getenv("SUBSCRIPTION_SERVICE_PORT", "8443"))
SSL_CERTFILE = os.getenv("SUBSCRIPTION_SERVICE_SSL_CERTFILE") or None
SSL_KEYFILE = os.getenv("SUBSCRIPTION_SERVICE_SSL_KEYFILE") or None
ACCESS_LOG = env_bool("SUBSCRIPTION_SERVICE_ACCESS_LOG", False)

SUBSCRIPTION_STATIC_DIR = Path(
    os.getenv("SUBSCRIPTION_STATIC_DIR", _PROJECT_ROOT / "static" / "subscription")
)
DASHBOARD_STATIC_DIR = Path(
    os.getenv("SUBSCRIPTION_DASHBOARD_STATIC_DIR", _PROJECT_ROOT / "static" / "shared")
)
