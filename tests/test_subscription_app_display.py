from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree


ROOT = Path(__file__).parent.parent
TEMPLATE = ROOT / "static" / "subscription" / "index.html"
DODO_ICON = ROOT / "static" / "subscription" / "assets" / "dodo.svg"


def test_dodo_icon_is_mapped_to_app4():
    template = TEMPLATE.read_text(encoding="utf-8")

    assert "if (app?.id === 'app4')" in template
    assert "assets/dodo.svg?v={{ static_v }}" in template
    assert ElementTree.parse(DODO_ICON).getroot().tag.endswith("svg")


def test_dodo_device_user_agent_has_readable_name():
    template = TEMPLATE.read_text(encoding="utf-8")

    assert "if (userAgent.toLowerCase().includes('dodoapp')) return 'DoDoApp';" in template


def test_platform_visibility_and_automatic_tab_detection():
    template = TEMPLATE.read_text(encoding="utf-8")

    assert "x-for=\"os in visibleOsOptions\"" in template
    assert "return !Array.isArray(enabled) || enabled.includes(platform);" in template
    assert "const detectedPlatform = this.detectClientPlatform();" in template
    assert "if (/Windows/i.test(ua)) return 'windows';" in template
    assert "if (/Macintosh|Mac OS X/i.test(ua)) return 'macos';" in template
    assert "return /Android TV|Google TV|SmartTV|AFT[A-Z0-9]+/i.test(ua) ? 'androidtv' : 'android';" in template


def test_app_store_notice_respects_setting_and_supports_cached_legacy_payload():
    template = TEMPLATE.read_text(encoding="utf-8")

    assert (
        "clientApps.show_app_store_notice !== false && "
        "(currentPlatform === 'ios' || currentPlatform === 'macos')"
    ) in template
