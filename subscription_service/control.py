"""Узкий server-to-server клиент Control API без доступа к БД и админским секретам."""

from __future__ import annotations

import logging

import requests
from fastapi import Request, Response
from fastapi.responses import PlainTextResponse

from . import settings

logger = logging.getLogger("uvicorn.error")

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
    "server",
}
_DEVICE_HEADERS = ("x-hwid", "x-device-os", "x-ver-os", "x-device-model")


class ControlUnavailable(RuntimeError):
    pass


def request_payload(request: Request, token: str, **extra) -> dict:
    forwarded_for = request.headers.get("x-forwarded-for")
    client_ip = forwarded_for or (request.client.host if request.client else None)
    payload = {
        "token": token,
        "user_agent": request.headers.get("user-agent", ""),
        "accept": request.headers.get("accept", ""),
        "client_ip": client_ip,
        "public_url": str(request.url),
    }
    for name in _DEVICE_HEADERS:
        value = request.headers.get(name)
        if value is not None:
            payload[name.replace("-", "_")] = value
    payload.update(extra)
    return payload


def _post(operation: str, payload: dict) -> requests.Response:
    if not settings.PANEL_CONTROL_URL or not settings.CONTROL_SECRET:
        raise ControlUnavailable("Control API is not configured")
    try:
        response = requests.post(
            f"{settings.PANEL_CONTROL_URL}/internal/subscription/{operation}",
            json={
                name: value
                for name, value in payload.items()
                if not name.startswith("_")
            },
            headers={
                "X-Subscription-Control-Key": settings.CONTROL_SECRET,
                "Accept-Encoding": "identity",
            },
            timeout=settings.CONTROL_TIMEOUT,
            verify=settings.CONTROL_TLS_VERIFY,
        )
        return response
    except requests.RequestException as exc:
        # Не записываем exception: URL/сетевые детали могут содержать внутренний адрес панели.
        logger.warning(
            "Subscription Control API request failed: %s", type(exc).__name__
        )
        raise ControlUnavailable("Control API request failed") from exc


def public_response(upstream: requests.Response, *, head: bool = False) -> Response:
    headers = {
        name: value
        for name, value in upstream.headers.items()
        if name.lower() not in _HOP_BY_HOP
    }
    return Response(
        content=b"" if head else upstream.content,
        status_code=upstream.status_code,
        headers=headers,
    )


def unavailable_response() -> PlainTextResponse:
    return PlainTextResponse(
        "Subscription service temporarily unavailable",
        status_code=503,
        headers={"Retry-After": "15"},
    )


def call_control(operation: str, payload: dict, *, head: bool = False) -> Response:
    return public_response(_post(operation, payload), head=head)
