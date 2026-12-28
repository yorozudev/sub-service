"""Контракт upstream subscription UI, перенесённый в автономный сервис."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT / "static" / "subscription"
TEMPLATE = (TEMPLATE_DIR / "index.html").read_text(encoding="utf-8")


def test_npvpn_2640_device_delete_cross_is_visible_on_macos():
    css = (TEMPLATE_DIR / "styles" / "components.css").read_text(encoding="utf-8")
    delete = css.split(".device-card__delete {", 1)[1].split("}", 1)[0]
    assert "color: var(--text-primary)" in delete
    assert re.search(r"(?m)^\s*appearance:\s*none\s*;", delete)
    assert re.search(r"(?m)^\s*-webkit-appearance:\s*none\s*;", delete)
    assert "currentColor" not in delete
    for selector in (".device-card__delete svg {", ".device-card__delete svg path {"):
        rule = css.split(selector, 1)[1].split("}", 1)[0]
        assert "stroke: var(--text-primary)" in rule
        assert "currentColor" not in rule


def test_npvpn_2695_limited_keeps_setup_and_polls_token_revocation():
    assert 'show_setup = page_state not in ("expired", "revoked")' in TEMPLATE
    assert "Как настроить VPN" in TEMPLATE
    assert "Отправить ключ" in TEMPLATE
    assert 'id="qrcode-main"' in TEMPLATE
    assert "{% else %}Лимит устройств достигнут{% endif %}" not in TEMPLATE
    limited_poll = TEMPLATE.split('{% if page_state == "limited" %}', 1)[1].split(
        "></script>", 1
    )[0]
    assert 'data-device-limit-mode="cleared"' in limited_poll
    assert 'data-reload-on-gone="true"' in limited_poll


def test_apple_instructions_and_stable_qr_are_included():
    assert (
        'from "apple-install.html" import app_install_list, ios_install, mac_install'
        in TEMPLATE
    )
    assert (TEMPLATE_DIR / "apple-install.html").is_file()
    assert (TEMPLATE_DIR / "scripts" / "qr-code.js").is_file()
    assert TEMPLATE.index("scripts/qr-code.js") < TEMPLATE.index("alpinejs.js")
    assert "window.renderSubscriptionQr" in TEMPLATE
    notice = re.search(
        r'<template x-if="([^"]*)">\s*<div class="setup-notice">(.*?)</template>',
        TEMPLATE,
        re.DOTALL,
    )
    assert notice, "Apple notice должна закрываться собственным template"
    assert '<template x-if="currentPlatform' not in notice.group(2)


def test_status_poll_ignores_invalid_json_and_hides_referrer():
    script = (TEMPLATE_DIR / "scripts" / "status-poll.js").read_text(encoding="utf-8")
    assert "fetch(infoUrl, { referrerPolicy: 'no-referrer' })" in script
    assert "data = await response.json();" in script
    assert "catch {\n      return;" in script


def test_subservice_bs_visibility_rule_is_preserved():
    assert "show_bs_access" not in TEMPLATE
    assert (
        "return this.user.bs_monthly_limit_total > 0 || this.user.bs_monthly_used > 0;"
        in TEMPLATE
    )
