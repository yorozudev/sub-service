"""Регрессии раскрывающегося App Store меню и переключателя Apple-предупреждений."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT / "static" / "subscription"


def test_ios_app_store_menu_and_apple_notice_switch():
    template = (TEMPLATE_DIR / "index.html").read_text(encoding="utf-8")
    apple = (TEMPLATE_DIR / "apple-install.html").read_text(encoding="utf-8")

    assert "get iosPrimaryOptions()" in template
    assert "get iosAlternativeOptions()" in template
    assert "store.push({ url: link.url, label: this.downloadLabel('App Store', link.region) })" in template
    assert ":aria-controls=\"'ios-store-' + option.app.id\"" in apple
    assert ":id=\"'ios-store-' + option.app.id\"" in apple
    assert 'x-for="link in option.direct"' in apple
    assert "app_icon('option.app')" in apple
    assert apple.count('<template x-if="clientApps.show_app_store_notice !== false">') == 2
