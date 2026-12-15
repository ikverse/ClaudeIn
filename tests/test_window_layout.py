"""The window's three pages (Overview, Apps, Settings), the tray panel's buttons, and the copy buttons: every button
opens the page it names."""

from __future__ import annotations

import time

import pytest
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QApplication


def add_run(svc, asked_at: float, app: str, points: float = 1.0) -> None:
    svc.usage.db.execute("INSERT INTO runs (asked_at, app, device, model, queued_ms, run_ms, ending, input,"
                         " api_price_usd, plan_points, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (asked_at, app, "This PC", "sonnet", 0, 2000, "done", 1000, 0.01, points, asked_at,
                          asked_at + 2))
    svc.usage.db.commit()


def clipboard() -> str:
    """The clipboard's text. Windows' clipboard can be busy for a moment (another program reading it), so try a few
    times."""
    for _ in range(20):
        text = QGuiApplication.clipboard().text()
        if text:
            return text
        QApplication.processEvents()
        time.sleep(0.05)
    return ""


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(qapp, svc):
    from claudein.windows import SettingsWindow

    w = SettingsWindow(svc, lambda: None, QIcon())
    yield w
    w.close()


async def test_the_side_menu_opens_with_its_names_and_settings_is_third(window):
    from qfluentwidgets import NavigationDisplayMode

    window.open("overview")
    assert window.navigationInterface.panel.displayMode == NavigationDisplayMode.EXPAND
    keys = [k for k in window.navigationInterface.panel.items]
    assert keys[:3] == ["overview", "apps", "settings"]


async def test_the_pair_form_starts_empty(qapp, svc):
    from claudein.windows import PairForm

    f = PairForm(svc)
    f.set_kind(False)
    assert f.app.text() == "" and f.device.text() == "" and "Signal Lab" in f.app.placeholderText()


async def test_every_name_opens_the_page_it_names(window):
    for name, page in (("overview", window.overview), ("apps", window.apps), ("settings", window.settings),
                       ("home", window.overview), ("claude", window.settings), ("general", window.settings),
                       ("phones", window.settings), ("usage", window.apps), ("caps", window.apps)):
        window.open(name)
        assert window.stackedWidget.currentWidget() is page, name
    window.open("connect")
    assert window.stackedWidget.currentWidget() is window.apps
    assert window.apps.connect.isVisible() and not window.apps.detail.isVisible()


async def test_the_panel_buttons_open_their_pages(qapp, svc):
    from claudein.panel import Panel

    opened, paired = [], []
    panel = Panel(svc, QIcon(), opened.append, lambda: paired.append(1))
    panel.refresh()
    for b in panel.links.values():
        b.click()
    assert opened == ["overview", "apps", "settings"]
    panel.connect_b.click()
    assert paired == [1]
    panel.pause_b.click()
    assert svc.settings.paused is True
    panel.refresh()
    assert panel.pause_b.text() == "Resume"
    # its Copy address button is the same copy button the Overview test checks; two clipboard copies in one test run
    # can find Windows' clipboard busy, so it isn't clicked here
    assert panel.copy_b.text() == "Copy address"
    svc.scheduler.set_paused(False)


async def test_apps_lists_busy_apps_first_and_folds_quiet_ones(window, svc):
    now = time.time()
    svc.pair("Signal Lab", "Fold")
    svc.pairings.ensure_app("astro")
    add_run(svc, now - 60, "village", points=2.5)
    add_run(svc, now - 40 * 86400, "astro")
    window.open("apps")
    page = window.apps
    page.refresh()
    names = [page.list.itemWidget(page.list.item(i)).name.text() for i in range(page.list.count())]
    assert names[0] == svc.pairings.app_name("village")  # the busiest today
    assert svc.pairings.app_name("astro") not in names and "Quiet for 30+ days (1)" in page.quiet_b.text()
    page._toggle_quiet()
    names = [page.list.itemWidget(page.list.item(i)).name.text() for i in range(page.list.count())]
    assert svc.pairings.app_name("astro") in names

    page.search.setText("signal")
    assert page.list.count() == 1
    page.list.setCurrentRow(0)
    sl = page.selected
    assert page.detail.isVisible() and page.detail.links.count() == 1  # its phone
    page.detail.cap.setText("40")
    page.detail._save_cap()
    assert svc.pairings.cap(sl) == 40
    page.detail.cap.setText("")
    page.detail._save_cap()
    assert svc.pairings.cap(sl) is None
    assert page.detail.usage.locked == sl and page.detail.usage.pick["app"].isHidden()


async def test_the_overview_shows_addresses_to_copy(window, svc):
    window.open("overview")
    o = window.overview
    o.refresh()
    here = f"http://127.0.0.1:{svc.local_port or svc.settings.local_port}"
    assert o.here.edit.text() == here and o.here_v1.edit.text() == here + "/v1"
    assert o.far.isHidden()  # keys on other devices is off
    o.here.copy.click()
    assert clipboard() == here
    assert o.title.text() in ("Ready", "Needs attention")


def test_the_plan_bar_colour_and_reset_words():
    from claudein.windows import plan_colour, plan_text, resets_text, themeColor

    assert plan_colour(50) == themeColor()
    assert plan_colour(80) != themeColor() and plan_colour(95) != plan_colour(80)
    now = 1_000_000.0
    assert resets_text({"resets_at": now + 72 * 60}, now).startswith("resets in 1 h 12 min")
    assert resets_text({"resets_at": now - 1}, now) == "" and resets_text({}, now) == ""
    pct, words = plan_text({"five_hour": 0.93, "seven_day": 0.12})
    assert pct == 93 and words == "93% used · this week 12%"
