"""Фоновая репликация и применение queued writes после восстановления панели."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Response
from starlette.concurrency import run_in_threadpool

from . import settings
from .control import ControlUnavailable, call_control
from .replica import Replica

logger = logging.getLogger("uvicorn.error")


def public_url(token: str, client_type: str | None = None) -> str:
    suffix = f"/{client_type}" if client_type else ""
    return f"{settings.PUBLIC_ORIGIN}{settings.PUBLIC_PREFIX}/{token}{suffix}"


def base_payload(token: str, **extra: Any) -> dict[str, Any]:
    payload = {
        "token": token,
        "user_agent": "npvpn-subscription-sync/1.0",
        "accept": "",
        "public_url": public_url(token),
    }
    payload.update(extra)
    return payload


def fetch_and_cache(
    replica: Replica, operation: str, payload: dict[str, Any], *, head: bool = False
) -> Response:
    """Обновить read-model только из успешного ответа панели.

    Эта функция вызывается лишь после фактического обращения к панели. В offline
    ветке она не вызывается, поэтому новый HWID не регистрируется и UUID не ротируется.
    """
    payload = {**payload, "_operation": operation}
    response = call_control(operation, payload, head=head)
    if not head:
        replica.put_response(
            str(payload["token"]),
            payload,
            body=response.body,
            status_code=response.status_code,
            headers=response.headers,
        )
    return response


def fetch_catalog() -> list[dict[str, Any]]:
    users: list[dict[str, Any]] = []
    offset = 0
    while True:
        response = call_control(
            "catalog",
            {"offset": offset, "limit": settings.SYNC_CATALOG_PAGE_SIZE},
        )
        if response.status_code != 200:
            raise ControlUnavailable(f"Catalog returned HTTP {response.status_code}")
        try:
            data = json.loads(response.body)
            batch = data["users"]
            total = int(data["total"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ControlUnavailable("Catalog returned an invalid response") from exc
        if not isinstance(batch, list) or total < 0:
            raise ControlUnavailable("Catalog returned an invalid page")
        users.extend(batch)
        offset += len(batch)
        if offset >= total:
            return users
        if not batch:
            raise ControlUnavailable("Catalog ended before its declared total")


def _device_payload(token: str, device: dict[str, Any], **extra: Any) -> dict[str, Any]:
    payload = base_payload(
        token,
        user_agent=str(device.get("user_agent") or ""),
        x_hwid=device["hwid"],
        x_device_os=device.get("device_os"),
        x_ver_os=device.get("ver_os"),
        x_device_model=device.get("device_model"),
        **extra,
    )
    return payload


def refresh_subscription(replica: Replica, token: str) -> None:
    page = base_payload(token, accept="text/html")
    fetch_and_cache(replica, "render", page)
    fetch_and_cache(replica, "info", base_payload(token))
    fetch_and_cache(replica, "devices", base_payload(token))
    end = datetime.now(UTC).date()
    start = end - timedelta(days=30)
    fetch_and_cache(
        replica,
        "analytics",
        base_payload(token, start=start.isoformat(), end=end.isoformat()),
    )

    for device in replica.batch_devices(token):
        # UA-вариант сохраняет поведение текущего /sub/{token}; явные форматы
        # дополнительно прогреваются для Happ/Incy (набор задаётся env).
        fetch_and_cache(replica, "render", _device_payload(token, device))
        for client_type in settings.SYNC_CLIENT_TYPES:
            if client_type not in {
                "sing-box",
                "clash-meta",
                "clash",
                "outline",
                "v2ray",
                "v2ray-json",
                "incy",
            }:
                continue
            fetch_and_cache(
                replica,
                "render",
                _device_payload(
                    token,
                    device,
                    client_type=client_type,
                    public_url=public_url(token, client_type),
                ),
            )
    replica.mark_content_synced(token)


def _retry_delay(attempts: int) -> float:
    return min(
        settings.OUTBOX_RETRY_MAX, settings.OUTBOX_RETRY_BASE * (2 ** min(attempts, 16))
    )


def process_outbox(replica: Replica) -> None:
    for command in replica.due_outbox():
        token = str(command["token"])
        device_id = int(command["device_id"])
        try:
            response = call_control("revoke", base_payload(token, device_id=device_id))
        except ControlUnavailable:
            replica.retry_outbox(
                int(command["id"]), _retry_delay(int(command["attempts"]))
            )
            # При общем outage не обходим остальные команды по одному timeout на каждую.
            break
        if response.status_code in {204, 404}:
            # 404 идемпотентен: устройство могли удалить прямо в панели во время outage.
            replica.complete_revoke(token, device_id)
        else:
            replica.retry_outbox(
                int(command["id"]), _retry_delay(int(command["attempts"]))
            )


def sync_once(replica: Replica) -> None:
    process_outbox(replica)
    users = fetch_catalog()
    # Заменяем каталог только после получения ВСЕХ страниц: частичный ответ не должен
    # удалить локальные подписки и тем самым лишить пользователей offline fallback.
    replica.replace_catalog(users)
    for token in replica.batch_tokens(settings.SYNC_BATCH_SIZE):
        refresh_subscription(replica, token)


async def sync_worker(replica: Replica, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await run_in_threadpool(sync_once, replica)
        except ControlUnavailable:
            # Внутренний адрес панели и subscription tokens в сообщения не попадают.
            logger.warning("Subscription replica sync deferred: panel unavailable")
        except Exception as exc:
            logger.exception("Subscription replica sync failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.SYNC_INTERVAL)
        except TimeoutError:
            pass
