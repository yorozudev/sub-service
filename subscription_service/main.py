"""Автономный публичный npvpn subscription service с replica и queued writes."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import time
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import settings
from .control import (
    ControlUnavailable,
    call_control,
    request_payload,
    unavailable_response,
)
from .replica import Replica
from .sync import fetch_and_cache, sync_worker

mimetypes.add_type("font/woff2", ".woff2")
_replica: Replica | None = None
_templates = Jinja2Templates(directory=settings.SUBSCRIPTION_STATIC_DIR)


def get_replica() -> Replica:
    global _replica
    if _replica is None:
        _replica = Replica(settings.REPLICA_PATH)
    return _replica


@asynccontextmanager
async def lifespan(_: FastAPI):
    replica = get_replica()
    stop = asyncio.Event()
    worker = (
        asyncio.create_task(sync_worker(replica, stop))
        if settings.SYNC_ENABLED
        else None
    )
    try:
        yield
    finally:
        stop.set()
        if worker is not None:
            await worker


app = FastAPI(
    title="npvpn Subscription Service",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

# Единый in-memory limiter достаточен для текущего однопроцессного Uvicorn.
# IP определяет Uvicorn ProxyHeadersMiddleware: доверенный локальный reverse proxy
# может передать реальный адрес, а произвольный внешний X-Forwarded-For — нет.
_rate_limit_buckets: dict[str, tuple[float, int]] = {}
_rate_limit_last_cleanup = 0.0


def _rate_limit_retry_after(client_ip: str) -> int:
    global _rate_limit_last_cleanup
    if not settings.RATE_LIMIT_ENABLED:
        return 0

    now = time.monotonic()
    window = settings.RATE_LIMIT_WINDOW
    if now - _rate_limit_last_cleanup >= window:
        expired = [
            ip
            for ip, (started_at, _) in _rate_limit_buckets.items()
            if now - started_at >= window
        ]
        for ip in expired:
            del _rate_limit_buckets[ip]
        _rate_limit_last_cleanup = now

    started_at, count = _rate_limit_buckets.get(client_ip, (now, 0))
    if now - started_at >= window:
        _rate_limit_buckets[client_ip] = (now, 1)
        return 0
    if count >= settings.RATE_LIMIT_REQUESTS:
        return max(1, int(window - (now - started_at) + 0.999))

    _rate_limit_buckets[client_ip] = (started_at, count + 1)
    return 0


@app.middleware("http")
async def subscription_rate_limit(request: Request, call_next):
    path = request.url.path
    prefix = settings.PUBLIC_PREFIX
    if prefix and (path == prefix or path.startswith(f"{prefix}/")):
        client_ip = request.client.host if request.client else "unknown"
        retry_after = _rate_limit_retry_after(client_ip)
        if retry_after:
            return PlainTextResponse(
                "Too Many Requests",
                status_code=429,
                headers={
                    "Retry-After": str(retry_after),
                    "Cache-Control": "no-store",
                },
            )
    return await call_next(request)


# Сначала специфичный каталог страницы подписки, затем общие favicon/locales.
if settings.SUBSCRIPTION_STATIC_DIR.is_dir():
    app.mount(
        "/statics/subscription/",
        StaticFiles(directory=settings.SUBSCRIPTION_STATIC_DIR),
        name="subscription-statics",
    )
if settings.DASHBOARD_STATIC_DIR.is_dir():
    app.mount(
        "/statics/",
        StaticFiles(directory=settings.DASHBOARD_STATIC_DIR),
        name="shared-statics",
    )

_CLIENT_TYPES = {
    "sing-box",
    "clash-meta",
    "clash",
    "outline",
    "v2ray",
    "v2ray-json",
    "incy",
}
_DEVICES_SCRIPT = re.compile(
    r'(<script\b[^>]*\bid=["\']devices-data["\'][^>]*>).*?(</script>)',
    re.IGNORECASE | re.DOTALL,
)
_BODY_TAG = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_STALE_NOTICE = (
    '<div style="position:relative;z-index:10000;padding:10px 16px;text-align:center;'
    'background:#fff3cd;color:#664d03;font:14px/1.4 sans-serif">'
    "Показаны последние синхронизированные данные. "
    "Изменения будут применены при следующей синхронизации.</div>"
)


def local_not_found(request: Request) -> Response:
    """Общий шаблон 404: браузеру HTML, VPN-клиентам и API — пустой ответ."""
    if "text/html" not in request.headers.get("accept", ""):
        return Response(status_code=404)
    html = _templates.get_template("not_found.html").render(
        sub_statics="/statics/subscription/",
        static_v="1",
        home_url=None,
        show_ads=False,
    )
    return HTMLResponse(
        content=b"" if request.method == "HEAD" else html,
        status_code=404,
    )


def require_legacy_links() -> None:
    if not settings.LEGACY_LINK_ENABLED or not settings.PUBLIC_PREFIX:
        raise HTTPException(status_code=404, detail="Not Found")


def _page_with_local_devices(
    body: bytes, devices: list[dict[str, Any]], *, stale: bool
) -> bytes:
    try:
        html = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    public_devices = [
        {
            "id": device["id"],
            # Control API отдаёт каталог только активных устройств; новый UI группирует по status.
            "status": device.get("status") or "active",
            "name": device.get("name") or "",
            "device_model": device.get("device_model") or "Неизвестная модель",
            "device_os": device.get("device_os") or "Неизвестно",
            "ver_os": device.get("ver_os") or "",
            "user_agent": device.get("user_agent") or "",
        }
        for device in devices
    ]
    devices_json = json.dumps(public_devices, ensure_ascii=False).replace("</", "<\\/")
    html, replacements = _DEVICES_SCRIPT.subn(
        lambda match: match[1] + devices_json + match[2], html, count=1
    )
    if stale and replacements:
        html = _BODY_TAG.sub(lambda match: match[0] + _STALE_NOTICE, html, count=1)
    return html.encode("utf-8")


def _local_overlay(
    replica: Replica,
    token: str,
    payload: dict[str, Any],
    cached,
    *,
    head: bool,
    stale: bool,
) -> Response:
    body = cached.body
    headers = dict(cached.headers)
    headers.pop("content-length", None)
    headers.pop("Content-Length", None)
    operation = str(payload.get("_operation") or "render")
    catalog_ready = replica.has_catalog(token)
    if operation == "info" and catalog_ready:
        try:
            data = json.loads(body)
            data["devices_used"] = len(replica.devices(token))
            body = json.dumps(data, ensure_ascii=False).encode()
        except (ValueError, TypeError, AttributeError):
            pass
    elif (
        operation == "render"
        and catalog_ready
        and "text/html" in str(payload.get("accept") or "").lower()
    ):
        body = _page_with_local_devices(body, replica.devices(token), stale=stale)
    if stale:
        headers["X-Subscription-Cache"] = "stale"
        headers["X-Subscription-Synced-At"] = cached.synced_at
        headers["Warning"] = '110 - "Response is stale"'
    return Response(
        content=b"" if head else body, status_code=cached.status_code, headers=headers
    )


def offline_response(token: str, payload: dict[str, Any], *, head: bool) -> Response:
    replica = get_replica()
    cached = replica.get_response(token, payload)
    if cached is None:
        # Неизвестный token/HWID/вариант offline не обращается к панели и не создаёт
        # локальные учётные данные: выдать можно только ранее синхронизированный ответ.
        return unavailable_response()
    if cached.operation == "render" and replica.is_hwid_pending(token, cached.hwid):
        return PlainTextResponse("Device is queued for removal", status_code=404)
    return _local_overlay(replica, token, payload, cached, head=head, stale=True)


async def forward(
    operation: str, payload: dict[str, Any], *, head: bool = False
) -> Response:
    payload = {**payload, "_operation": operation}
    token = str(payload["token"])
    replica = get_replica()
    if operation == "render" and await run_in_threadpool(
        replica.is_hwid_pending, token, payload.get("x_hwid")
    ):
        return PlainTextResponse("Device is queued for removal", status_code=404)
    try:
        response = await run_in_threadpool(
            fetch_and_cache, replica, operation, payload, head=head
        )
    except ControlUnavailable:
        return await run_in_threadpool(offline_response, token, payload, head=head)
    # Tombstones остаются локально authoritative до подтверждения revoke панелью,
    # даже если параллельный online refresh ещё вернул прежний список устройств.
    if operation in {"render", "info"} and not head:
        response = await run_in_threadpool(
            _local_overlay,
            replica,
            token,
            payload,
            response,
            head=head,
            stale=False,
        )
    return response


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
async def readyz():
    # Готовность не зависит от текущей доступности панели: replica обслуживает outage.
    if not settings.PANEL_CONTROL_URL or not settings.CONTROL_SECRET:
        return JSONResponse({"status": "not_configured"}, status_code=503)
    stats = await run_in_threadpool(get_replica().stats)
    return {"status": "ok", **stats}


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/info",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_info(token: str, request: Request):
    require_legacy_links()
    return await forward(
        "info", request_payload(request, token), head=request.method == "HEAD"
    )


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/devices",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_devices(token: str, request: Request):
    require_legacy_links()
    return await forward(
        "devices", request_payload(request, token), head=request.method == "HEAD"
    )


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/analytics",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_analytics(
    token: str, request: Request, start: str = "", end: str = ""
):
    require_legacy_links()
    return await forward(
        "analytics",
        request_payload(request, token, start=start, end=end),
        head=request.method == "HEAD",
    )


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/usage",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_usage(
    token: str, request: Request, start: str = "", end: str = ""
):
    require_legacy_links()
    return await forward(
        "usage",
        request_payload(request, token, start=start, end=end),
        head=request.method == "HEAD",
    )


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/devices/{{device_id}}/revoke",
    methods=["GET", "POST"],
    include_in_schema=False,
)
async def revoke_device(token: str, device_id: int, request: Request):
    require_legacy_links()
    payload = request_payload(request, token, device_id=device_id)
    replica = get_replica()
    try:
        response = await run_in_threadpool(call_control, "revoke", payload)
    except ControlUnavailable:
        queued = await run_in_threadpool(replica.queue_revoke, token, device_id)
        if not queued:
            return PlainTextResponse(
                "Active device not found in local replica", status_code=404
            )
        return JSONResponse(
            {"status": "queued"},
            status_code=202,
            headers={"X-Subscription-Revoke": "queued", "Retry-After": "15"},
        )
    if response.status_code in {204, 404}:
        await run_in_threadpool(replica.complete_revoke, token, device_id)
    return response


async def render_subscription(
    token: str, request: Request, client_type: str | None = None
):
    require_legacy_links()
    extra = {"client_type": client_type} if client_type else {}
    return await forward(
        "render",
        request_payload(request, token, **extra),
        head=request.method == "HEAD",
    )


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def legacy_subscription(token: str, request: Request):
    return await render_subscription(token, request)


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/{{client_type}}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def legacy_client_subscription(token: str, client_type: str, request: Request):
    if client_type not in _CLIENT_TYPES:
        return local_not_found(request)
    return await render_subscription(token, request, client_type)


@app.api_route(
    settings.PUBLIC_PREFIX,
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
@app.api_route(
    f"{settings.PUBLIC_PREFIX}/",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_without_token(request: Request):
    require_legacy_links()
    return local_not_found(request)


@app.api_route(
    f"{settings.PUBLIC_PREFIX}//{{rest:path}}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_empty_token(rest: str, request: Request):
    require_legacy_links()
    return local_not_found(request)


@app.api_route(
    f"{settings.PUBLIC_PREFIX}/{{token}}/{{rest:path}}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def subscription_unknown_path(token: str, rest: str, request: Request):
    require_legacy_links()
    # Catch-all не должен перехватывать штатный redirect_slashes для рабочих
    # ссылок. Неизвестный путь со слешем остаётся 404, а не бесконечным redirect.
    if rest.endswith("/") and rest[:-1] in (
        _CLIENT_TYPES | {"info", "usage", "devices", "analytics"}
    ):
        return RedirectResponse(
            str(request.url.replace(path=request.url.path[:-1])), status_code=307
        )
    return local_not_found(request)


def run() -> None:
    uvicorn.run(
        "subscription_service.main:app",
        host=settings.LISTEN_HOST,
        port=settings.LISTEN_PORT,
        ssl_certfile=settings.SSL_CERTFILE,
        ssl_keyfile=settings.SSL_KEYFILE,
        access_log=settings.ACCESS_LOG,
        # Outbox и sync worker должны существовать в одном экземпляре.
        workers=1,
    )


if __name__ == "__main__":
    run()
