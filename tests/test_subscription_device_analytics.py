from __future__ import annotations

import json

import pytest
import requests
from fastapi.testclient import TestClient

from subscription_service import control, main, settings
from subscription_service.replica import Replica

client = TestClient(main.app)
TOKEN = "analytics-test-token"


@pytest.fixture(autouse=True)
def isolated_replica(tmp_path, monkeypatch):
    main._replica = Replica(tmp_path / "replica.sqlite3")
    main._rate_limit_buckets.clear()
    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    yield
    main._replica = None


def response(data, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data, ensure_ascii=False).encode()
    result.headers["Content-Type"] = "application/json"
    return result


def fail_panel(monkeypatch):
    def fail(*_args, **_kwargs):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(control.requests, "post", fail)


def test_analytics_route_forwards_range_and_serves_exact_cached_range_offline(
    monkeypatch,
):
    calls = []

    def post(url, **kwargs):
        payload = kwargs["json"]
        calls.append((url, payload))
        return response(
            {
                "rows": [
                    {
                        "device_id": 7,
                        "device_name": "iPhone Ивана",
                        "node_name": "🇩🇪 Германия (Франкфурт)",
                        "used_traffic": 250,
                    }
                ],
                "total_traffic": 250,
            }
        )

    monkeypatch.setattr(control.requests, "post", post)
    path = f"/sub/{TOKEN}/analytics?start=2026-01-01&end=2026-01-31"
    assert client.get(path).status_code == 200
    assert calls[0][0].endswith("/internal/subscription/analytics")
    assert calls[0][1]["start"] == "2026-01-01" and calls[0][1]["end"] == "2026-01-31"
    assert TOKEN not in calls[0][0]

    fail_panel(monkeypatch)
    cached = client.get(path)
    assert cached.status_code == 200
    assert cached.json()["rows"][0]["device_name"] == "iPhone Ивана"
    assert cached.headers["x-subscription-cache"] == "stale"
    # Другой диапазон не подменяется данными соседних дат.
    assert (
        client.get(
            f"/sub/{TOKEN}/analytics?start=2026-02-01&end=2026-02-28"
        ).status_code
        == 503
    )


def test_devices_route_and_cached_names(monkeypatch):
    monkeypatch.setattr(
        control.requests,
        "post",
        lambda *_args, **_kwargs: response(
            {"devices": [{"id": 7, "name": "Рабочий Mac", "device_model": "MacBook"}]}
        ),
    )
    path = f"/sub/{TOKEN}/devices"
    assert client.get(path).json()["devices"][0]["name"] == "Рабочий Mac"
    fail_panel(monkeypatch)
    cached = client.get(path)
    assert cached.status_code == 200
    assert cached.json()["devices"][0]["name"] == "Рабочий Mac"


def test_catalog_name_is_projected_into_offline_page(monkeypatch):
    main.get_replica().replace_catalog(
        [
            {
                "token": TOKEN,
                "devices": [
                    {
                        "id": 7,
                        "hwid": "private-hwid",
                        "name": "iPhone Ивана",
                        "device_model": "iPhone",
                        "device_os": "iOS",
                    }
                ],
            }
        ]
    )
    monkeypatch.setattr(
        control.requests,
        "post",
        lambda *_args, **_kwargs: response({}),
    )
    page = b'<html><body><script id="devices-data" type="application/json">[]</script></body></html>'
    upstream = requests.Response()
    upstream.status_code = 200
    upstream._content = page
    upstream.headers["Content-Type"] = "text/html"
    monkeypatch.setattr(control.requests, "post", lambda *_args, **_kwargs: upstream)
    assert (
        client.get(f"/sub/{TOKEN}", headers={"Accept": "text/html"}).status_code == 200
    )

    fail_panel(monkeypatch)
    offline = client.get(f"/sub/{TOKEN}", headers={"Accept": "text/html"})
    assert offline.status_code == 200
    assert "iPhone Ивана" in offline.text
    assert '"name": "iPhone Ивана"' in offline.text
    assert "private-hwid" not in offline.text


def test_analytics_static_page_contains_tab_and_date_controls():
    html = (settings.SUBSCRIPTION_STATIC_DIR / "index.html").read_text()
    assert "Аналитика" in html
    assert "analyticsStart" in html and "analyticsEnd" in html
    assert "refreshDeviceNames" in html
    assert "Переименовать" not in html
    assert "расход измерен на выходной ноде" not in html
    assert "Период анализа" in html
    assert 'x-for="group in analyticsDevices"' in html
    assert '<details class="analytics-device">' in html
    assert "Итого по устройству" in html
    assert "get analyticsDevices()" in html
    assert "group.total += Number(row.used_traffic || 0)" in html
    assert "return this.analyticsRows.reduce" in html
