from __future__ import annotations

import os
import subprocess
import sys

import pytest
import requests
from fastapi.testclient import TestClient

from subscription_service import control, main, settings, sync
from subscription_service.main import app
from subscription_service.replica import Replica

client = TestClient(app)
TOKEN = "legacy-token-without-real-credentials"
HWID = "test-hwid-1"


@pytest.fixture(autouse=True)
def isolated_replica(tmp_path, monkeypatch):
    main._replica = Replica(tmp_path / "replica.sqlite3")
    main._rate_limit_buckets.clear()
    main._rate_limit_last_cleanup = 0.0
    monkeypatch.setattr(settings, "SYNC_ENABLED", False)
    yield
    main._replica = None
    main._rate_limit_buckets.clear()


def test_subscription_rate_limit_prevents_panel_requests(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 2)
    monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW", 60.0)

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("Rate-limited request must not reach panel")

    monkeypatch.setattr(control.requests, "post", unexpected_request)
    headers = {"Accept": "application/json"}
    assert client.get("/sub/", headers=headers).status_code == 404
    assert client.get("/sub/", headers=headers).status_code == 404

    limited = client.get(f"/sub/{TOKEN}", headers=headers)
    assert limited.status_code == 429
    assert limited.text == "Too Many Requests"
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert limited.headers["cache-control"] == "no-store"
    assert client.get("/healthz").status_code == 200


def upstream_response(
    content: bytes = b'{"outbounds":[]}', status: int = 200
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = content
    response.headers.update(
        {
            "Content-Type": "application/json",
            "Content-Length": str(len(content)),
            "Subscription-Userinfo": "upload=0; download=10; total=100",
            "Profile-Web-Page-Url": f"https://sub.example.com/sub/{TOKEN}",
            "Content-Encoding": "gzip",
        }
    )
    return response


def test_legacy_link_forwards_hwid_public_url_and_headers(monkeypatch):
    captured = {}

    def post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return upstream_response()

    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(control.requests, "post", post)
    response = client.get(
        f"/sub/{TOKEN}/",
        headers={
            "Host": "sub.example.com",
            "User-Agent": "Happ/1.0",
            "Accept": "application/json",
            "X-Hwid": "hwid-1",
            "X-Device-Os": "iOS",
            "X-Ver-Os": "26.0",
            "X-Device-Model": "iPhone",
            "X-Forwarded-For": "203.0.113.10",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"outbounds": []}
    assert (
        response.headers["subscription-userinfo"] == "upload=0; download=10; total=100"
    )
    assert (
        response.headers["profile-web-page-url"]
        == f"https://sub.example.com/sub/{TOKEN}"
    )
    assert "content-encoding" not in response.headers
    assert captured["url"] == "https://panel.internal/internal/subscription/render"
    assert TOKEN not in captured["url"]
    payload = captured["json"]
    assert payload["token"] == TOKEN
    assert payload["x_hwid"] == "hwid-1"
    assert payload["x_device_os"] == "iOS"
    assert payload["x_ver_os"] == "26.0"
    assert payload["x_device_model"] == "iPhone"
    assert payload["client_ip"] == "203.0.113.10"
    assert payload["public_url"] == f"http://sub.example.com/sub/{TOKEN}/"
    assert captured["headers"]["X-Subscription-Control-Key"] == "control-secret"


@pytest.mark.parametrize(
    ("path", "operation", "extra"),
    [
        (f"/sub/{TOKEN}/info", "info", {}),
        (
            f"/sub/{TOKEN}/usage?start=2026-01-01&end=2026-02-01",
            "usage",
            {"start": "2026-01-01", "end": "2026-02-01"},
        ),
        (f"/sub/{TOKEN}/v2ray-json", "render", {"client_type": "v2ray-json"}),
        (f"/sub/{TOKEN}/devices/7/revoke", "revoke", {"device_id": 7}),
    ],
)
def test_all_legacy_routes_use_control_api(monkeypatch, path, operation, extra):
    captured = {}

    def post(url, **kwargs):
        captured["url"] = url
        captured["payload"] = kwargs["json"]
        return upstream_response(b"{}")

    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(control.requests, "post", post)
    response = client.get(path)
    assert response.status_code == 200
    assert captured["url"].endswith(f"/internal/subscription/{operation}")
    assert captured["payload"]["token"] == TOKEN
    for key, value in extra.items():
        assert captured["payload"][key] == value


def test_head_preserves_headers_without_body(monkeypatch):
    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(
        control.requests,
        "post",
        lambda *args, **kwargs: upstream_response(b"secret-body"),
    )
    response = client.head(f"/sub/{TOKEN}")
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["subscription-userinfo"]


@pytest.mark.parametrize(
    "path",
    [
        "/sub",
        "/sub/",
        f"/sub/{TOKEN}/unknown-client",
        f"/sub/{TOKEN}/a/b/c",
        "/sub//v2ray",
        "/sub//a/b",
    ],
)
def test_malformed_link_gets_local_html_404_without_panel(monkeypatch, path):
    configure_panel(monkeypatch)
    fail_panel(monkeypatch)
    response = client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "Страница не найдена" in response.text
    assert "/statics/subscription/styles/fonts.css?v=1" in response.text
    assert "{{" not in response.text
    assert "{%" not in response.text
    assert "retry-after" not in response.headers


def test_malformed_link_gets_empty_404_for_vpn_client(monkeypatch):
    configure_panel(monkeypatch)
    fail_panel(monkeypatch)
    response = client.get("/sub/", headers={"Accept": "application/json"})
    assert response.status_code == 404
    assert response.content == b""


def test_malformed_link_head_has_no_body(monkeypatch):
    configure_panel(monkeypatch)
    fail_panel(monkeypatch)
    response = client.head("/sub/", headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert response.content == b""
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize(
    ("path", "location"),
    [
        (f"/sub/{TOKEN}/v2ray/", f"http://testserver/sub/{TOKEN}/v2ray"),
        (f"/sub/{TOKEN}/info/", f"http://testserver/sub/{TOKEN}/info"),
        (
            f"/sub/{TOKEN}/usage/?start=2026-01-01",
            f"http://testserver/sub/{TOKEN}/usage?start=2026-01-01",
        ),
    ],
)
def test_known_trailing_slash_still_redirects(path, location):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == location


@pytest.mark.parametrize(
    "path",
    [f"/sub/{TOKEN}/unknown-client/", f"/sub/{TOKEN}/a/b/"],
)
def test_unknown_trailing_slash_remains_404(path):
    response = client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert "Страница не найдена" in response.text


def test_malformed_link_catch_all_is_last_route():
    assert app.routes[-1].path.endswith("/{token}/{rest:path}")


def test_legacy_links_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings, "LEGACY_LINK_ENABLED", False)
    response = client.get(f"/sub/{TOKEN}")
    assert response.status_code == 404


def test_control_failure_does_not_leak_panel_address(monkeypatch):
    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")

    def fail(*args, **kwargs):
        raise requests.ConnectionError("https://panel.internal must not leak")

    monkeypatch.setattr(control.requests, "post", fail)
    response = client.get(f"/sub/{TOKEN}")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "15"
    assert b"panel.internal" not in response.content


def test_standalone_import_does_not_load_panel_database():
    env = os.environ.copy()
    project_root = os.path.dirname(os.path.dirname(__file__))
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([project_root, *sys.path]))
    code = (
        "import sys; import subscription_service.main; "
        "assert 'app.db' not in sys.modules; "
        "assert 'app.xray' not in sys.modules; print('isolated')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.stdout.strip() == "isolated"


def configure_panel(monkeypatch):
    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(settings, "PUBLIC_ORIGIN", "https://sub.example.com")


def fail_panel(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("private panel address must not leak")

    monkeypatch.setattr(control.requests, "post", fail)


def seed_catalog(*, devices=None):
    main.get_replica().replace_catalog(
        [
            {
                "token": TOKEN,
                "devices": devices
                if devices is not None
                else [
                    {
                        "id": 7,
                        "hwid": HWID,
                        "device_os": "iOS",
                        "ver_os": "26.0",
                        "device_model": "iPhone",
                        "user_agent": "Happ/1.0",
                    },
                    {
                        "id": 8,
                        "hwid": "test-hwid-2",
                        "device_os": "Android",
                        "ver_os": "16",
                        "device_model": "Pixel",
                        "user_agent": "Happ/1.0",
                    },
                ],
            }
        ]
    )


def test_cached_config_is_served_stale_during_outage(monkeypatch):
    configure_panel(monkeypatch)
    monkeypatch.setattr(
        control.requests,
        "post",
        lambda *args, **kwargs: upstream_response(b'{"cached":true}'),
    )
    path = f"/sub/{TOKEN}/v2ray-json"
    headers = {"X-Hwid": HWID, "User-Agent": "Happ/1.0"}
    assert client.get(path, headers=headers).status_code == 200

    fail_panel(monkeypatch)
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"cached": True}
    assert response.headers["x-subscription-cache"] == "stale"
    assert response.headers["x-subscription-synced-at"]
    assert response.headers["warning"].startswith("110 ")


def test_unknown_hwid_offline_never_registers_or_gets_cached_credentials(monkeypatch):
    configure_panel(monkeypatch)
    monkeypatch.setattr(
        control.requests,
        "post",
        lambda *args, **kwargs: upstream_response(b'{"device":1}'),
    )
    path = f"/sub/{TOKEN}/v2ray-json"
    assert client.get(path, headers={"X-Hwid": HWID}).status_code == 200

    fail_panel(monkeypatch)
    response = client.get(path, headers={"X-Hwid": "never-seen-hwid"})
    assert response.status_code == 503
    assert (
        main.get_replica().get_response(
            TOKEN,
            {
                "_operation": "render",
                "client_type": "v2ray-json",
                "x_hwid": "never-seen-hwid",
            },
        )
        is None
    )


def test_queued_revoke_hides_device_and_blocks_cached_config(monkeypatch):
    configure_panel(monkeypatch)
    seed_catalog()
    page = (
        b'<html><body><script id="devices-data" type="application/json">'
        b'[{"id":7,"device_model":"iPhone"},{"id":8,"device_model":"Pixel"}]'
        b"</script></body></html>"
    )

    def post(url, **kwargs):
        if url.endswith("/info"):
            return upstream_response(b'{"devices_used":2,"username":"u"}')
        if url.endswith("/render") and kwargs["json"].get("accept") == "text/html":
            return upstream_response(page)
        return upstream_response(b'{"device":7}')

    monkeypatch.setattr(control.requests, "post", post)
    config_path = f"/sub/{TOKEN}/v2ray-json"
    assert client.get(config_path, headers={"X-Hwid": HWID}).status_code == 200
    assert (
        client.get(f"/sub/{TOKEN}", headers={"Accept": "text/html"}).status_code == 200
    )
    assert client.get(f"/sub/{TOKEN}/info").status_code == 200

    fail_panel(monkeypatch)
    revoked = client.get(f"/sub/{TOKEN}/devices/7/revoke")
    assert revoked.status_code == 202
    assert revoked.json() == {"status": "queued"}
    assert main.get_replica().device(TOKEN, 7)["pending_revoke"] is True
    assert len(main.get_replica().due_outbox()) == 1

    assert client.get(config_path, headers={"X-Hwid": HWID}).status_code == 404
    stale_page = client.get(f"/sub/{TOKEN}", headers={"Accept": "text/html"})
    assert stale_page.status_code == 200
    assert b"iPhone" not in stale_page.content
    assert b"Pixel" in stale_page.content
    assert b'"status": "active"' in stale_page.content
    assert "последние синхронизированные данные".encode() in stale_page.content
    info = client.get(f"/sub/{TOKEN}/info")
    assert info.status_code == 200
    assert info.json()["devices_used"] == 1
    assert info.headers["x-subscription-cache"] == "stale"


def test_outbox_applies_revoke_after_panel_recovery(monkeypatch):
    configure_panel(monkeypatch)
    seed_catalog()
    fail_panel(monkeypatch)
    assert client.get(f"/sub/{TOKEN}/devices/7/revoke").status_code == 202

    captured = {}

    def recovered(url, **kwargs):
        captured["url"] = url
        captured["payload"] = kwargs["json"]
        return upstream_response(b"", status=204)

    monkeypatch.setattr(control.requests, "post", recovered)
    sync.process_outbox(main.get_replica())
    assert captured["url"].endswith("/internal/subscription/revoke")
    assert captured["payload"]["device_id"] == 7
    assert TOKEN not in captured["url"]
    assert main.get_replica().device(TOKEN, 7) is None
    assert main.get_replica().due_outbox() == []


def test_background_catalog_and_config_sync(monkeypatch):
    configure_panel(monkeypatch)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs["json"]))
        if url.endswith("/catalog"):
            data = (
                b'{"total":1,"users":[{"token":"'
                + TOKEN.encode()
                + b'","devices":[{"id":7,"hwid":"'
                + HWID.encode()
                + b'","device_model":"iPhone","user_agent":"Happ/1.0"}]}]}'
            )
            return upstream_response(data)
        if url.endswith("/info"):
            return upstream_response(b'{"devices_used":1}')
        if kwargs["json"].get("accept") == "text/html":
            return upstream_response(
                b'<html><body><script id="devices-data" type="application/json">[]</script></body></html>'
            )
        return upstream_response(b'{"synced":true}')

    monkeypatch.setattr(control.requests, "post", post)
    sync.sync_once(main.get_replica())
    cached = main.get_replica().get_response(
        TOKEN,
        {
            "_operation": "render",
            "client_type": "v2ray-json",
            "x_hwid": HWID,
        },
    )
    assert cached is not None
    assert cached.body == b'{"synced":true}'
    assert any(url.endswith("/catalog") for url, _ in calls)
    assert all(TOKEN not in url for url, _ in calls)


def test_non_successful_online_response_evicts_old_cache(monkeypatch):
    configure_panel(monkeypatch)
    path = f"/sub/{TOKEN}/v2ray-json"
    monkeypatch.setattr(
        control.requests, "post", lambda *args, **kwargs: upstream_response()
    )
    assert client.get(path, headers={"X-Hwid": HWID}).status_code == 200
    monkeypatch.setattr(
        control.requests,
        "post",
        lambda *args, **kwargs: upstream_response(b"not found", status=404),
    )
    assert client.get(path, headers={"X-Hwid": HWID}).status_code == 404
    fail_panel(monkeypatch)
    assert client.get(path, headers={"X-Hwid": HWID}).status_code == 503


def test_head_does_not_replace_cached_body(monkeypatch):
    configure_panel(monkeypatch)
    path = f"/sub/{TOKEN}/v2ray-json"
    monkeypatch.setattr(
        control.requests, "post", lambda *args, **kwargs: upstream_response(b"original")
    )
    assert client.get(path, headers={"X-Hwid": HWID}).content == b"original"
    monkeypatch.setattr(
        control.requests, "post", lambda *args, **kwargs: upstream_response(b"new-body")
    )
    assert client.head(path, headers={"X-Hwid": HWID}).content == b""
    fail_panel(monkeypatch)
    assert client.get(path, headers={"X-Hwid": HWID}).content == b"original"


def test_readyz_remains_ready_without_contacting_panel(monkeypatch):
    configure_panel(monkeypatch)
    fail_panel(monkeypatch)
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["queued_revokes"] == 0


def test_online_page_and_info_are_not_cleared_before_first_catalog_sync(monkeypatch):
    configure_panel(monkeypatch)
    page = (
        b'<html><body><script id="devices-data" type="application/json">'
        b'[{"id":7,"device_model":"iPhone"}]</script></body></html>'
    )

    def post(url, **kwargs):
        if url.endswith("/info"):
            return upstream_response(b'{"devices_used":1}')
        return upstream_response(page)

    monkeypatch.setattr(control.requests, "post", post)
    page_response = client.get(f"/sub/{TOKEN}", headers={"Accept": "text/html"})
    info_response = client.get(f"/sub/{TOKEN}/info")
    assert b"iPhone" in page_response.content
    assert info_response.json()["devices_used"] == 1
