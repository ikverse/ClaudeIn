"""The Settings window and the pairing window (plan 4.6), Windows 11 Fluent style with Acrylic frosted glass.

The glass turns solid on its own when Windows would turn it off: the window isn't in front, "Transparency effects" is
off, or battery saver is on.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import os
import time
import winreg
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QGuiApplication, QPixmap
from PySide6.QtWidgets import (QFileDialog, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QListWidgetItem,
                               QTableWidgetItem, QVBoxLayout, QWidget)
from qfluentwidgets import (Action, BodyLabel, CaptionLabel, CheckBox, ComboBox, MessageBoxBase, 
                            FluentIcon, FluentWindow, IconWidget, InfoBar, InfoBarPosition, LineEdit, ListWidget,
                            MessageBox, NavigationDisplayMode, PrimaryPushButton, ProgressBar, PushButton, RoundMenu,
                            ScrollArea, SearchLineEdit, SegmentedWidget, SimpleCardWidget, StrongBodyLabel,
                            SubtitleLabel, SwitchButton, TableWidget, TitleLabel, TransparentPushButton,
                            TransparentToolButton, isDarkTheme, themeColor)

from . import autostart, tailscale, tls
from .apikeys import KNOWN_MODELS
from .charts import ShareList, StackedBars, ending_colour, series_colour
from .claudecode import INSTALL_PAGE, KNOWN_GOOD, safe_link
from .config import MAX_WORKERS
from .pairing import shown
from .service import lan_addresses
from .usage import FILTER_COLUMNS, start_of_today

if TYPE_CHECKING:
    from .service import Service


# --- glass ---------------------------------------------------------------------------------------------------------------

class _PowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def transparency_on() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return bool(winreg.QueryValueEx(k, "EnableTransparency")[0])
    except OSError:
        return True


def battery_saver_on() -> bool:
    s = _PowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return False
    return bool(s.SystemStatusFlag & 1)


def glass_allowed() -> bool:
    return transparency_on() and not battery_saver_on()


def tint() -> str:
    """The colour mixed into the glass (RGBA hex), as in the glass check."""
    return "20202099" if isDarkTheme() else "F2F2F299"


def solid() -> QColor:
    return QColor(32, 32, 32) if isDarkTheme() else QColor(243, 243, 243)


class GlassMixin:
    """For FluentWidget/FluentWindow: Mica while in front and allowed, solid otherwise.

    Mica tints with the desktop wallpaper, so it stays dark whatever window is behind. Acrylic (still used by the tray
    panel) blurs the windows behind and looked washed-out grey over bright ones (owner, 2026-11-15).
    """

    _glass = False

    def _init_glass(self) -> None:
        self._glass = False
        self.setMicaEffectEnabled(False)

    def _normalBackgroundColor(self):
        return QColor(0, 0, 0, 0) if self._glass else solid()

    def refresh_glass(self) -> None:
        want = self.isVisible() and self.isActiveWindow() and glass_allowed()
        if want == self._glass:
            return
        self._glass = want
        self.setMicaEffectEnabled(want)  # qfluentwidgets' own Mica switch; does nothing before Windows 11
        self._glass = self.isMicaEffectEnabled()
        self.setBackgroundColor(self._normalBackgroundColor())
        self.update()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.Type.ActivationChange:
            QTimer.singleShot(0, self.refresh_glass)

    def _onThemeChangedFinished(self):
        if self._glass:
            self.windowEffect.setMicaEffect(self.winId(), isDarkTheme())
        self.setBackgroundColor(self._normalBackgroundColor())


# --- small building blocks -----------------------------------------------------------------------------------------------

def row(icon, title: str, text: str, widget: QWidget | None) -> SimpleCardWidget:
    """A settings card: icon, title and explanation on the left, a control on the right."""
    card = SimpleCardWidget()
    h = QHBoxLayout(card)
    h.setContentsMargins(16, 12, 16, 12)
    h.setSpacing(14)
    if icon is not None:
        ic = IconWidget(icon)
        ic.setFixedSize(20, 20)
        h.addWidget(ic)
    col = QVBoxLayout()
    col.setSpacing(0)
    col.addWidget(StrongBodyLabel(title))
    card.caption = None  # the explanation label, for cards whose words change
    if text:
        cap = CaptionLabel(text)
        cap.setWordWrap(True)
        col.addWidget(cap)
        card.caption = cap
    h.addLayout(col, 1)
    if widget is not None:
        h.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
    return card


def center(w: QWidget, width: int, height: int) -> None:
    """Gives a window its size and puts it in the middle of its screen (the main screen at first)."""
    screen = w.screen() or QGuiApplication.primaryScreen()
    g = screen.availableGeometry()
    w.resize(min(width, g.width() - 40), min(height, g.height() - 40))
    w.move(g.center().x() - w.width() // 2, g.center().y() - w.height() // 2)


def clear(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.deleteLater()
        elif item.layout() is not None:
            clear(item.layout())


class Page(ScrollArea):
    """A scrolling page of the Settings window."""

    def __init__(self, name: str, title: str):
        super().__init__()
        self.setObjectName(name)
        self.body = QWidget()
        self.body.setObjectName(name + "Body")
        self.v = QVBoxLayout(self.body)
        self.v.setContentsMargins(36, 20, 36, 36)
        self.v.setSpacing(10)
        self.v.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.head = QHBoxLayout()  # the title, and buttons a page puts at its right
        self.head.setSpacing(10)
        self.title = TitleLabel(title)
        self.head.addWidget(self.title)
        self.head.addStretch(1)
        self.v.addLayout(self.head)
        self.setWidget(self.body)
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea{border:none;background:transparent}")
        self.body.setStyleSheet(f"#{name}Body{{background:transparent}}")

    def refresh(self) -> None:
        pass


class Section(QWidget):
    """A part of a page: a column of cards, with its own refresh."""

    def __init__(self):
        super().__init__()
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(0, 0, 0, 0)
        self.v.setSpacing(10)

    def refresh(self) -> None:
        pass

    def _info(self, ok: bool, title: str, text: str) -> None:
        (InfoBar.success if ok else InfoBar.error)(title, text, duration=6000 if ok else -1,
                                                   position=InfoBarPosition.TOP, parent=self.window())


MONO = "Cascadia Mono, Consolas"


def copy_button(value: "str | Callable[[], str | None]" = "", text: str = "Copy") -> PushButton:
    """A button that copies a value (or what a function gives) and says "Copied ✓" for a moment.

    A function rather than a PushButton subclass: qfluentwidgets' constructors call self.__init__ again."""
    b = PushButton(FluentIcon.COPY, text)
    b.setMinimumWidth(104)
    timer = QTimer(b)
    timer.setSingleShot(True)
    timer.setInterval(1500)
    timer.timeout.connect(lambda: b.setText(text))

    def copy() -> None:
        v = value() if callable(value) else value
        if v:
            QGuiApplication.clipboard().setText(v)
            b.setText("Copied ✓")
            timer.start()

    b.clicked.connect(copy)
    return b


class CopyField(QWidget):
    """A name, the value in a box you can select, and a Copy button."""

    def __init__(self, label: str, value: str = "", label_width: int = 190):
        super().__init__()
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(10)
        self.label = BodyLabel(label)
        self.label.setFixedWidth(label_width)
        h.addWidget(self.label)
        self.edit = LineEdit()
        self.edit.setReadOnly(True)
        self.edit.setFont(QFont(MONO))
        self.edit.setText(value)
        h.addWidget(self.edit, 1)
        self.copy = copy_button(self.edit.text)
        h.addWidget(self.copy)

    def set_value(self, value: str) -> None:
        if self.edit.text() != value:
            self.edit.setText(value)
            self.edit.setCursorPosition(0)


def switch(on_text: str = "On", off_text: str = "Off", checked: bool = False) -> SwitchButton:
    s = SwitchButton()
    s.setOnText(on_text)
    s.setOffText(off_text)
    s.setChecked(checked)
    return s


def set_checked(w, on: bool) -> None:
    """Shows a value on a switch without acting on it."""
    if w.isChecked() != on:
        w.blockSignals(True)
        w.setChecked(on)
        w.blockSignals(False)


def local_address(svc: "Service") -> str:
    return f"http://127.0.0.1:{svc.local_port or svc.settings.local_port}"


def far_address(svc: "Service") -> str | None:
    """The other-devices address, when that switch is on and it is open."""
    return svc.remote_address if svc.settings.remote_keys and svc.remote_address else None


def plan_colour(pct: int) -> QColor:
    """The plan bar: the accent colour, orange from 80%, red from 95%."""
    if pct >= 95:
        return QColor("#E81123") if not isDarkTheme() else QColor("#FF99A4")
    if pct >= 80:
        return QColor("#C75000") if not isDarkTheme() else QColor("#FFB44C")
    return themeColor()


def paint_plan_bar(bar: ProgressBar, pct: int) -> None:
    c = plan_colour(pct)
    bar.setCustomBarColor(c, c)
    bar.setValue(pct)


def resets_text(plan: dict | None, now: float | None = None) -> str:
    """"resets in 1 h 12 min (at 18:40)", when Claude said when; else ""."""
    at = (plan or {}).get("resets_at")
    now = time.time() if now is None else now
    if not isinstance(at, (int, float)) or at <= now:
        return ""
    mins = int((at - now) // 60)
    wait = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{max(1, mins)} min"
    return f"resets in {wait} (at {time.strftime('%H:%M', time.localtime(at))})"


def status_line(st: dict) -> str:
    if st["problems"]:
        return "Problem: " + st["problems"][0]
    state = "Paused" if st["paused"] else "Running"
    return f"{state} · {st['working']} working, {st['waiting']} waiting"


STATE_WORDS = {"checking": "checking…", "missing": "not installed", "broken": "won't start",
               "too_old": "too old for ClaudeIn", "incompatible": "not compatible with ClaudeIn yet"}


def claude_line(st: dict) -> str:
    c = st["claude"]
    if c["state"] != "ok":
        v = f" {c['version']}" if c["version"] else ""
        return f"Claude Code{v} — {STATE_WORDS[c['state']]}"
    if st["signed_in"] is True:
        who = c["email"] or "your Claude account"
        s = f"signed in as {who}" + (f" ({c['plan']})" if c["plan"] else "") + " ✓"
    else:
        s = {False: "signed out ✗", None: "not checked yet"}[st["signed_in"]]
    return f"Claude Code {c['version']} — {s}"


def plan_text(plan: dict | None) -> tuple[int, str]:
    """(percent for the bar, words under it)."""
    if not plan or plan.get("five_hour") is None:
        return 0, "No numbers yet. They come with the first question."
    five = round(plan["five_hour"] * 100)
    week = plan.get("seven_day")
    resets = resets_text(plan)
    tail = (f" · {resets}" if resets else "") + (f" · this week {round(week * 100)}%"
                                                 if isinstance(week, (int, float)) else "")
    return five, f"{five}% used{tail}"


def when(t: float) -> str:
    d = datetime.fromtimestamp(t)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%d %b %H:%M")


def seconds(ms: int | None) -> str:
    s = (ms or 0) / 1000
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.1f} min"


# --- pages ---------------------------------------------------------------------------------------------------------------

def headline(st: dict) -> tuple[str, str]:
    """The Overview's title and the line under it."""
    if st["paused"]:
        title = "Paused"
    elif st["problems"]:
        title = "Needs attention"
    elif st["working"]:
        title = "Working"
    else:
        title = "Ready"
    w, q = st["working"], st["waiting"]
    now = ("Nothing working, nothing waiting" if not (w or q) else
           f"Working on {w}, {q} waiting")
    quiet = st.get("quiet_min") or []
    stuck = f" · {len(quiet)} may be stuck: no activity for {quiet[0]} minutes" if quiet else ""
    return title, f"{now} · up to {st.get('workers', 2)} at once{stuck}"


class OverviewPage(Page):
    """What matters at a glance: running or not, the plan, the account, today's busiest apps, the addresses."""

    def __init__(self, svc: "Service"):
        super().__init__("overview", "Ready")
        self.svc = svc
        self.pause_b = PushButton(FluentIcon.PAUSE, "Pause all")
        self.pause_b.clicked.connect(self._pause)
        self.head.addWidget(self.pause_b)
        self.sub = BodyLabel("")
        self.v.addWidget(self.sub)

        # a problem, only when there is one
        self.problem_card, pv = card()
        self.problem_text = BodyLabel("")
        self.problem_text.setWordWrap(True)
        self.problem_text.setTextColor("#c42b1c", "#ff99a4")
        pv.addWidget(self.problem_text)
        self.setup_b = PrimaryPushButton(FluentIcon.PEOPLE, "Set up Claude…")
        self.setup_b.clicked.connect(lambda: self.window().open("settings"))
        pv.addWidget(self.setup_b, 0, Qt.AlignmentFlag.AlignLeft)
        self.v.addWidget(self.problem_card)

        # the plan and the account, side by side
        two = QHBoxLayout()
        two.setSpacing(12)
        self.pct = SubtitleLabel("")
        plan_head = QHBoxLayout()
        plan_head.addWidget(StrongBodyLabel("Plan"))
        plan_head.addWidget(CaptionLabel("5-hour window"))
        plan_head.addStretch(1)
        plan_head.addWidget(self.pct)
        self.bar = ProgressBar()
        self.plan_words = CaptionLabel("")
        self.plan_words.setWordWrap(True)
        two.addWidget(card(plan_head, self.bar, self.plan_words)[0], 1)
        self.claude_ok = CaptionLabel("")
        manage = TransparentPushButton("Manage")
        manage.clicked.connect(lambda: self.window().open("settings"))
        claude_head = QHBoxLayout()
        claude_head.addWidget(StrongBodyLabel("Claude"))
        claude_head.addWidget(self.claude_ok)
        claude_head.addStretch(1)
        claude_head.addWidget(manage)
        self.account = BodyLabel("")
        self.account.setWordWrap(True)
        self.version = CaptionLabel("")
        two.addWidget(card(claude_head, self.account, self.version)[0], 1)
        self.v.addLayout(two)

        # today's busiest apps
        all_b = TransparentPushButton("All apps")
        all_b.clicked.connect(lambda: self.window().open("apps"))
        today_head = QHBoxLayout()
        today_head.addWidget(StrongBodyLabel("Today"))
        today_head.addStretch(1)
        today_head.addWidget(all_b)
        self.today = QGridLayout()
        self.today.setHorizontalSpacing(12)
        self.today.setVerticalSpacing(8)
        self.today.setColumnStretch(1, 1)
        self.v.addWidget(card(today_head, self.today)[0])
        self._today_shape = None

        # the addresses
        note = CaptionLabel("Paste these into an app's “Base URL”. Apps that know ClaudeIn find ClaudeIn by "
                            "themselves.")
        note.setWordWrap(True)
        self.here = CopyField("Apps on this PC")
        self.here_v1 = CopyField("OpenAI-style, this PC")
        self.far = CopyField("Other devices")
        self.far_v1 = CopyField("OpenAI-style, other devices")
        self.v.addWidget(card(StrongBodyLabel("Addresses"), note, self.here, self.here_v1, self.far,
                              self.far_v1)[0])

    def _pause(self) -> None:
        self.svc.scheduler.set_paused(not self.svc.settings.paused)
        self.refresh()

    def refresh(self) -> None:
        svc = self.svc
        st = svc.status()
        title, sub = headline(dict(st, workers=svc.settings.workers))
        self.title.setText(title)
        self.sub.setText(sub)
        self.pause_b.setText("Resume" if st["paused"] else "Pause all")
        self.pause_b.setIcon(FluentIcon.PLAY if st["paused"] else FluentIcon.PAUSE)

        self.problem_text.setText("\n".join(st["problems"]))
        self.problem_card.setVisible(bool(st["problems"]) or st["claude"]["needs_setup"])
        self.setup_b.setVisible(st["claude"]["needs_setup"])
        if st["claude"]["needs_setup"] and not st["problems"]:
            self.problem_text.setText("Claude isn't set up yet.")

        pct, words = plan_text(st["plan"])
        paint_plan_bar(self.bar, pct)
        self.pct.setText(f"{pct}%" if st["plan"] else "")
        if st["plan"]:  # the percent is in the corner; the rest goes under the bar
            rest = words.split(" · ", 1)[1] if " · " in words else ""
            self.plan_words.setText(rest or "For the whole Claude plan.")
        else:
            self.plan_words.setText(words)

        c = st["claude"]
        good = c["state"] == "ok" and st["signed_in"] is True
        self.claude_ok.setText("✓ working" if good else "✗ needs attention")
        self.claude_ok.setTextColor(QColor("#0f7b0f") if good else QColor("#c42b1c"),
                                    QColor("#6ccb5f") if good else QColor("#ff99a4"))
        if c["email"] and st["signed_in"] is True:
            self.account.setText(c["email"] + (f" · {c['plan']}" if c["plan"] else ""))
        else:
            self.account.setText("Not signed in" if st["signed_in"] is False else "Account not checked yet")
        self.version.setText(f"Claude Code {c['version']}" if c["version"] else "Claude Code " + STATE_WORDS.get(
            c["state"], ""))

        rows = sorted(((r["plan_points"], svc.pairings.app_name(r["key"]))
                       for r in svc.usage.breakdown(start_of_today(), None, "app")
                       if r["key"] != "claudein" and r["plan_points"] > 0), reverse=True)[:3]
        shape = tuple((n, round(p, 1)) for p, n in rows)
        if shape != self._today_shape:
            self._today_shape = shape
            clear(self.today)
            if not rows:
                self.today.addWidget(CaptionLabel("No questions yet today."), 0, 0, 1, 3)
            top = rows[0][0] if rows else 1
            for i, (points, name) in enumerate(rows):
                bar = ProgressBar()
                bar.setValue(max(1, round(100 * points / top)))
                self.today.addWidget(BodyLabel(name), i, 0)
                self.today.addWidget(bar, i, 1)
                self.today.addWidget(CaptionLabel(f"{points:.1f} points"), i, 2)

        here = local_address(svc)
        self.here.set_value(here)
        self.here_v1.set_value(here + "/v1")
        far = far_address(svc)
        for w, v in ((self.far, far), (self.far_v1, far and far + "/v1")):
            w.setVisible(bool(v))
            if v:
                w.set_value(v)


def hbox(*widgets: QWidget) -> QWidget:
    """Widgets side by side, for the right-hand end of a settings card."""
    box = QWidget()
    h = QHBoxLayout(box)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(8)
    for w in widgets:
        h.addWidget(w)
    return box


def go(coro) -> None:
    """Starts an async action from a button; the engine's loop runs it."""
    asyncio.ensure_future(coro)


class ClaudePage(Section):
    """Settings, Claude: Claude Code on this PC, the Claude account whose plan ClaudeIn uses, and (folded away) the
    versions seen and the safety net."""

    def __init__(self, svc: "Service"):
        super().__init__()
        self.svc = svc

        self.download_b = PrimaryPushButton(FluentIcon.LINK, "Open download page")
        self.download_b.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(INSTALL_PAGE)))
        self.path_b = copy_button(lambda: str(self.svc.claude.path) if self.svc.claude.path else None, "Copy path")
        self.check_b = PushButton(FluentIcon.SYNC, "Check again")
        self.check_b.clicked.connect(lambda: go(self.svc.recheck_claude()))
        self.step1 = row(FluentIcon.ROBOT, "Claude Code", "Checking…",
                         hbox(self.download_b, self.path_b, self.check_b))
        self.step1.caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.v.addWidget(self.step1)

        self.sign_b = PrimaryPushButton(FluentIcon.PEOPLE, "Sign in with Claude")
        self.sign_b.clicked.connect(lambda: go(self.svc.sign_in()))
        self.switch_b = PushButton(FluentIcon.SYNC, "Switch account")
        self.switch_b.clicked.connect(lambda: go(self._switch()))
        self.out_b = PushButton(FluentIcon.CLOSE, "Sign out")
        self.out_b.clicked.connect(lambda: go(self.svc.sign_out()))
        self.step2 = row(FluentIcon.PEOPLE, "Claude account", "…", hbox(self.sign_b, self.switch_b, self.out_b))
        self.v.addWidget(self.step2)

        self.waiting = SimpleCardWidget()
        wv = QVBoxLayout(self.waiting)
        wv.setContentsMargins(16, 12, 16, 12)
        wv.addWidget(StrongBodyLabel("Finish signing in, in your browser"))
        words = CaptionLabel("A Claude page opened in your browser. Choose the account whose plan you want ClaudeIn to "
                             "use. This window updates by itself when you are done.")
        words.setWordWrap(True)
        wv.addWidget(words)
        self.again_b = PushButton(FluentIcon.LINK, "Open the page again")
        self.again_b.clicked.connect(self._open_link)
        self.copy_b = PushButton(FluentIcon.COPY, "Copy link")
        self.copy_b.clicked.connect(self._copy_link)
        cancel = PushButton(FluentIcon.CANCEL, "Cancel")
        cancel.clicked.connect(self.svc.cancel_sign_in)
        wv.addWidget(hbox(self.again_b, self.copy_b, cancel), 0, Qt.AlignmentFlag.AlignLeft)
        self.v.addWidget(self.waiting)

        self.own_login = SwitchButton()
        self.own_login.setOnText("On")
        self.own_login.setOffText("Off")
        self.own_login.checkedChanged.connect(lambda on: go(self.svc.set_own_login(on)))
        self.v.addWidget(row(FluentIcon.CERTIFICATE, "Separate sign-in",
                             "On: ClaudeIn keeps its own sign-in, so it can use a different account from the one in "
                             "your terminal. Off: it uses the sign-in of Claude Code on this PC.", self.own_login))

        # folded away: the versions seen and the known-good copy
        self.advanced_b = TransparentPushButton(FluentIcon.CHEVRON_RIGHT_MED, "Advanced: Claude Code versions and a "
                                                                              "backup copy")
        self.advanced_b.clicked.connect(lambda: self._fold(not self.advanced.isVisible()))
        self.v.addWidget(self.advanced_b, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced = QWidget()
        av = QVBoxLayout(self.advanced)
        av.setContentsMargins(0, 0, 0, 0)
        av.setSpacing(8)
        av.addWidget(StrongBodyLabel("Claude Code versions ClaudeIn has seen"))
        self.versions_box = QVBoxLayout()
        self.versions_box.setSpacing(8)
        av.addLayout(self.versions_box)
        self._shape = None
        self.own_b = PushButton(FluentIcon.DOWNLOAD, f"Download {KNOWN_GOOD}…")
        self.own_b.clicked.connect(self._download)
        self.installed_b = PushButton(FluentIcon.HOME, "Use the one on this PC")
        self.installed_b.clicked.connect(lambda: go(self.svc.use_installed_claude()))
        self.copy_row = row(FluentIcon.CLOUD_DOWNLOAD, "A known-good copy for ClaudeIn",
                            f"If a Claude Code update stops working with ClaudeIn, ClaudeIn can use its own copy of "
                            f"version {KNOWN_GOOD} instead (about 355 MB). It is downloaded from Anthropic, checked against "
                            "Anthropic's checksum and signature, and never updates itself. Your own Claude Code isn't "
                            "touched.", hbox(self.own_b, self.installed_b))
        self.copy_base = self.copy_row.caption.text()
        av.addWidget(self.copy_row)
        self.progress = ProgressBar()
        self.progress.hide()
        av.addWidget(self.progress)
        self.v.addWidget(self.advanced)
        self.advanced.hide()

    def _fold(self, open_: bool) -> None:
        self.advanced.setVisible(open_)
        self.advanced_b.setIcon(FluentIcon.CHEVRON_DOWN_MED if open_ else FluentIcon.CHEVRON_RIGHT_MED)

    # --- actions ---------------------------------------------------------------------------------------------------------

    async def _switch(self) -> None:
        await self.svc.sign_out()
        await self.svc.sign_in()

    def _open_link(self) -> None:
        url = self.svc.claude.login.url
        if safe_link(url):
            QDesktopServices.openUrl(QUrl(url))

    def _copy_link(self) -> None:
        url = self.svc.claude.login.url
        if safe_link(url):
            QGuiApplication.clipboard().setText(url)
            InfoBar.success("Link copied", "Paste it into any browser to sign in.", duration=3000,
                            position=InfoBarPosition.TOP, parent=self.window())

    def _download(self) -> None:
        box = MessageBox(f"Download Claude Code {KNOWN_GOOD}?",
                         "ClaudeIn will download Claude Code (about 355 MB) from Anthropic (downloads.claude.ai) and use it "
                         "only for itself. It checks Anthropic's checksum and signature first. Your own Claude Code "
                         "isn't changed.", self.window())
        box.yesButton.setText("Download")
        box.cancelButton.setText("Cancel")
        if box.exec():
            go(self._run_download())

    async def _run_download(self) -> None:
        ok = await self.svc.install_claude_copy()
        if ok:
            InfoBar.success("Claude Code is ready", f"ClaudeIn now uses its own copy of Claude Code {KNOWN_GOOD}.",
                            duration=6000, position=InfoBarPosition.TOP, parent=self.window())
        else:
            InfoBar.error("Couldn't get Claude Code", self.svc.claude.install.error or "Try again.", duration=-1,
                          position=InfoBarPosition.TOP, parent=self.window())

    # --- showing ---------------------------------------------------------------------------------------------------------

    def refresh(self) -> None:
        svc = self.svc
        c = svc.claude
        state = c.state

        if state == "ok":
            where = "ClaudeIn's own copy" if svc.settings.claude_copy == "own" else "installed on this PC"
            text = f"Found version {c.version}, {where}.\n{c.path}"
            if c.suspect:
                text += "\n" + (c.explain() or "")
            if c.probe and c.probe.missing_optional:
                text += "\nNot in this version, so left out: " + ", ".join(c.probe.missing_optional)
        elif state == "checking":
            text = "Checking…"
        else:
            text = c.explain() or ""
        self.step1.caption.setText(text)
        self.download_b.setVisible(state in ("missing", "broken", "too_old"))
        self.path_b.setVisible(c.path is not None)

        waiting = c.login.state == "waiting"
        usable = state == "ok"
        if not usable:
            words = "Do step 1 first."
        elif c.signed_in is True and c.account is not None:
            words = f"Signed in as {c.account.label}. ClaudeIn uses this account's plan."
        elif c.wrong_account_type:
            words = c.signed_out_message() or ""
        elif c.signed_in is False:
            words = "Not signed in. Press Sign in with Claude and a browser page opens."
        else:
            words = "Couldn't tell whether Claude Code is signed in. Press Check again, or Sign in with Claude."
        if c.login.state == "failed" and c.login.error:
            words += "\n" + c.login.error
        self.step2.caption.setText(words)
        signed = usable and c.signed_in is True
        self.sign_b.setVisible(usable and not signed)
        self.switch_b.setVisible(signed)
        self.out_b.setVisible(signed or (usable and c.wrong_account_type))
        for b in (self.sign_b, self.switch_b, self.out_b, self.check_b):
            b.setEnabled(not waiting)
        self.waiting.setVisible(waiting)
        self.again_b.setEnabled(bool(c.login.url))
        self.copy_b.setEnabled(bool(c.login.url))

        self.own_login.blockSignals(True)
        self.own_login.setChecked(svc.settings.own_login)
        self.own_login.blockSignals(False)

        rows = c.versions()
        shape = tuple((r["version"], r["check"], r["good"], r["bad"], r["current"]) for r in rows)
        if shape != self._shape:
            self._shape = shape
            clear(self.versions_box)
            if not rows:
                self.versions_box.addWidget(CaptionLabel("None yet."))
            for r in rows:
                ok = r["check"] == "ok" and not (r["bad"] and not r["good"])
                if r["check"] == "ok":
                    what = "Passed the check"
                    if r["good"] or r["bad"]:
                        what += f" · {r['good']} questions answered"
                        if r["bad"]:
                            what += f" · {r['bad']} stopped without an answer"
                elif r["check"] == "incompatible":
                    what = "Not compatible: it lacks " + (", ".join(r["missing"]) or "something ClaudeIn needs")
                elif r["check"] == "too_old":
                    what = "Too old for ClaudeIn"
                else:
                    what = "Didn't start"
                title = r["version"] + ("  (in use)" if r["current"] else "")
                self.versions_box.addWidget(row(FluentIcon.ACCEPT if ok else FluentIcon.CANCEL, title, what, None))

        own = svc.settings.claude_copy == "own"
        busy = c.install.state in ("downloading", "verifying")
        self.own_b.setEnabled(not busy)
        self.own_b.setVisible(not own)
        self.installed_b.setVisible(own)
        extra = ""
        if busy:
            mb = c.install.done / 1e6
            extra = (f"\nDownloading… {mb:.0f} of {c.install.total / 1e6:.0f} MB" if c.install.state == "downloading"
                     else "\nChecking the download…")
        elif c.install.state == "failed":
            extra = "\nLast try failed: " + (c.install.error or "")
        self.copy_row.caption.setText(self.copy_base + extra)
        if busy and not self.advanced.isVisible():
            self._fold(True)  # a download going on is never hidden
        self.progress.setVisible(busy)
        if busy and c.install.total:
            self.progress.setValue(min(100, round(100 * c.install.done / c.install.total)))


QUIET_S = 30 * 86400  # an app with nothing for this long folds away on the Apps page


def app_infos(svc: "Service", now: float | None = None) -> list[dict]:
    """Every app, for the Apps list: how it connects, today's points, its cap, and whether it is quiet (nothing for
    30 days). The busiest first."""
    p, u = svc.pairings, svc.usage
    now = time.time() if now is None else now
    today = {r["key"]: r["plan_points"] for r in u.breakdown(start_of_today(now), None, "app")}
    recent = {r["key"] for r in u.breakdown(now - QUIET_S, None, "app")}
    by_app: dict[str, list] = {}
    for d in p.devices.values():
        by_app.setdefault(d.app_id, []).append(d)
    ids = [a for a in dict.fromkeys(list(by_app) + list(p.apps) + sorted(recent)) if a != "claudein"]
    out = []
    for aid in ids:
        devices = by_app.get(aid, [])
        kinds = list(dict.fromkeys("Key" if d.is_key else "Website" if d.is_web else "Phone" for d in devices))
        fresh = any(now - max(d.created, d.last_used or 0) < QUIET_S for d in devices)
        cap = p.cap(aid)
        out.append({"id": aid, "name": p.app_name(aid), "via": " · ".join(kinds) or "Program on this PC",
                    "points": today.get(aid, 0.0), "cap": cap, "devices": devices,
                    "quiet": aid not in recent and not fresh})
    out.sort(key=lambda a: (-a["points"], a["name"].lower()))
    return out


def cap_words(points: float, cap: float | None) -> str:
    if cap is None:
        return f"{points:.1f} points today · no cap"
    if points >= cap:
        return f"{points:.1f} of {cap:g} points · limit reached, new questions refused until midnight"
    return f"{points:.1f} of {cap:g} points today"


class ConnectionRow(SimpleCardWidget):
    """One phone, website or API key of an app: what it is, its switch and a ⋯ menu with Forget; a key also has its
    model, priority and other-devices choices on a second line."""

    def __init__(self, page: "AppDetail", d):
        super().__init__()
        self.page = page
        svc = page.svc
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 10, 10, 10)
        v.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(12)
        ic = IconWidget(FluentIcon.CERTIFICATE if d.is_key else FluentIcon.GLOBE if d.is_web else FluentIcon.PHONE)
        ic.setFixedSize(20, 20)
        top.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(0)
        used = f"last used {when(d.last_used)}" if d.last_used else "not used yet"
        if d.is_key:
            title, words = "API key", f"Made {when(d.created)} · {used}"
        elif d.is_web:
            if not d.last_used:
                used = "not used yet (the code expires 30 minutes after pairing)"
            title, words = d.origin, f"Paired {when(d.created)} · {used} · only in a browser on this PC"
        else:
            if not d.last_used:
                used = "not used yet (the code expires 30 minutes after pairing)"
            title, words = d.device, f"Paired {when(d.created)} · {used}"
        col.addWidget(StrongBodyLabel(title))
        cap = CaptionLabel(words)
        cap.setWordWrap(True)
        col.addWidget(cap)
        top.addLayout(col, 1)
        if d.is_web:
            top.addWidget(copy_button(d.origin), 0, Qt.AlignmentFlag.AlignVCenter)
        if d.is_key:
            top.addWidget(copy_button(lambda: local_address(svc), "Copy address"), 0, Qt.AlignmentFlag.AlignVCenter)
        sw = switch(checked=d.enabled)
        sw.checkedChanged.connect(lambda on, i=d.id: svc.set_device_enabled(i, on))
        top.addWidget(sw, 0, Qt.AlignmentFlag.AlignVCenter)
        more = TransparentToolButton(FluentIcon.MORE)
        more.setToolTip("More")
        more.clicked.connect(lambda: self._menu(more, d))
        top.addWidget(more, 0, Qt.AlignmentFlag.AlignVCenter)
        v.addLayout(top)

        if d.is_key:
            opts = QHBoxLayout()
            opts.setSpacing(8)
            opts.addSpacing(32)
            pick = PushButton(models_text(d.models))
            pick.clicked.connect(lambda: self._pick_models(d))
            model = ComboBox()
            fill_models(model, d.models, d.default_model or "claude-sonnet-5-5")
            model.currentTextChanged.connect(lambda t, i=d.id: svc.set_key_options(i, default_model=t))
            model.setToolTip("The default model: used when the app asks for a model ClaudeIn doesn't know")
            pr = ComboBox()
            pr.addItems([w for _, w in KEY_PRIORITY_WORDS])
            pr.setCurrentIndex(0 if d.priority != "background" else 1)
            pr.currentIndexChanged.connect(
                lambda n, i=d.id: svc.set_key_options(i, priority=KEY_PRIORITY_WORDS[max(0, n)][0]))
            far = switch("Other devices", "This PC only", d.remote)
            far.checkedChanged.connect(lambda on, i=d.id: svc.set_key_options(i, remote=on))
            for w in (pick, model, pr, far):
                opts.addWidget(w)
            opts.addStretch(1)
            v.addLayout(opts)

    def _menu(self, button, d) -> None:
        menu = RoundMenu(parent=self)
        menu.addAction(Action(FluentIcon.DELETE, "Forget…", triggered=lambda: self.page.forget(d)))
        menu.exec(button.mapToGlobal(button.rect().bottomLeft()))

    def _pick_models(self, d) -> None:
        box = ModelsDialog(d.models, self.window())
        if box.exec():
            self.page.svc.set_key_options(d.id, models=box.chosen())
            self.page.refresh()


class AppDetail(QWidget):
    """The right side of the Apps page: everything about one app."""

    def __init__(self, svc: "Service"):
        super().__init__()
        self.svc = svc
        self.aid: str | None = None
        self._shape = None
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)
        self.name = SubtitleLabel("")
        self.via = CaptionLabel("")
        v.addWidget(self.name)
        v.addWidget(self.via)

        v.addWidget(StrongBodyLabel("Connections"))
        self.links = QVBoxLayout()
        self.links.setSpacing(8)
        v.addLayout(self.links)

        # today, and the limits
        self.points = SubtitleLabel("")
        self.cap_state = CaptionLabel("")
        self.week = StackedBars()
        self.week.setMinimumHeight(150)
        v.addWidget(card(StrongBodyLabel("Today"), self.points, self.cap_state,
                         CaptionLabel("Plan points, the last 7 days"), self.week)[0])

        self.cap = LineEdit()
        self.cap.setPlaceholderText("No cap")
        self.cap.setFixedWidth(110)
        self.cap.editingFinished.connect(self._save_cap)
        cap_row = row(FluentIcon.SPEED_OFF, "Daily cap",
                      "Plan points a day. At the limit, new questions are refused until midnight; questions already "
                      "going still finish. Empty means no cap.", self.cap)
        self.models = LineEdit()
        self.models.setPlaceholderText("Any model")
        self.models.setFixedWidth(260)
        self.models.editingFinished.connect(self._save_models)
        models_row = row(FluentIcon.SETTING, "Allowed models",
                         "Model ids separated by commas, such as claude-opus-5-5. Empty means any model.", self.models)
        self.email = switch("Shown", "Hidden")
        self.email.checkedChanged.connect(self._set_email)
        self.email_row = row(FluentIcon.MAIL, "May see the account email",
                             "Whether its phones and websites may see which Claude account ClaudeIn is signed in "
                             "with. It is never written to logs.", self.email)
        v.addWidget(StrongBodyLabel("Limits"))
        for w in (cap_row, models_row, self.email_row):
            v.addWidget(w)

        v.addWidget(StrongBodyLabel("Usage in detail"))
        self.usage = UsagePage(svc, app=None)
        v.addWidget(self.usage)

    def show_app(self, aid: str) -> None:
        if aid != self.aid:
            self.aid = aid
            self._shape = None
            self.usage.lock_app(aid)
        self.refresh()

    def refresh(self) -> None:
        if self.aid is None:
            return
        svc, p, aid = self.svc, self.svc.pairings, self.aid
        devices = sorted((d for d in p.devices.values() if d.app_id == aid),
                         key=lambda d: (d.is_key, d.is_web, d.created))
        kinds = list(dict.fromkeys("Key" if d.is_key else "Website" if d.is_web else "Phone" for d in devices))
        self.name.setText(p.app_name(aid))
        self.via.setText(" · ".join(kinds) or "Program on this PC")
        points = svc.usage.points_today(aid)
        cap = p.cap(aid)
        self.points.setText(f"{points:.1f} plan points")
        self.cap_state.setText("No daily cap" if cap is None else
                               f"Daily cap {cap:g} · limit reached, new questions refused until midnight"
                               if points >= cap else f"Daily cap {cap:g} · {cap - points:.1f} left")

        shape = (aid, tuple((d.id, d.enabled, d.last_used, d.default_model, d.priority, d.remote, tuple(d.models),
                             d.show_email) for d in devices), cap, tuple(p.apps[aid].models) if aid in p.apps else ())
        if shape != self._shape:  # rebuilt only when something shown changed, so typing isn't interrupted
            self._shape = shape
            clear(self.links)
            for d in devices:
                self.links.addWidget(ConnectionRow(self, d))
            if not devices:
                self.links.addWidget(row(FluentIcon.HOME, "Program on this PC",
                                         "It uses the local token, so it needs no pairing.", None))
            self.cap.setText(f"{cap:g}" if cap is not None else "")
            self.models.setText(", ".join(p.apps[aid].models) if aid in p.apps else "")
            paired = [d for d in devices if not d.is_key]
            self.email_row.setVisible(bool(paired))
            set_checked(self.email, bool(paired) and all(d.show_email for d in paired))

            since = period_start("7")
            _, keys, labels = buckets("7", since)
            sums = svc.usage.series(since, {"app": aid}, "day")
            self.week.set_data(labels, [(p.app_name(aid), series_colour(0),
                                         [sums.get((k, aid), {}).get("plan_points", 0) for k in keys])],
                               lambda x: f"{x:.1f}")
        if self.usage.isVisible():
            self.usage.refresh()

    def _save_cap(self) -> None:
        text = self.cap.text().strip().replace(",", ".")
        if not text:
            self.svc.pairings.set_cap(self.aid, None)
            return
        try:
            value = float(text)
            if value < 0:
                raise ValueError
        except ValueError:
            InfoBar.warning("Not a number", "Type the number of points a day, such as 60, or leave it empty for no "
                            "cap.", duration=4000, position=InfoBarPosition.TOP, parent=self.window())
            return
        self.svc.pairings.set_cap(self.aid, value)

    def _save_models(self) -> None:
        self.svc.pairings.set_models(self.aid, self.models.text().replace(";", ",").split(","))

    def _set_email(self, on: bool) -> None:
        for d in list(self.svc.pairings.devices.values()):
            if d.app_id == self.aid and not d.is_key:
                self.svc.pairings.set_show_email(d.id, on)

    def forget(self, dev) -> None:
        if dev.is_key:
            box = MessageBox(f"Forget the API key for {dev.app_name}?",
                             "The key stops working for good, and any question it is asking stops now. To use the "
                             "app again, make a new key and paste it into the app.", self.window())
        else:
            box = MessageBox(f"Forget {dev.label}?",
                             "Its code stops working for good, and any question it is asking stops now. "
                             "To use it again, pair it again.", self.window())
        box.yesButton.setText("Forget")
        box.cancelButton.setText("Cancel")
        if box.exec():
            self.svc.forget(dev.id)
            self.refresh()


class ConnectPanel(SimpleCardWidget):
    """"Connect an app": a phone app or a website (a pairing code), or an API key."""

    def __init__(self, svc: "Service"):
        super().__init__()
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 16, 20, 20)
        v.setSpacing(12)
        v.addWidget(SubtitleLabel("Connect an app"))
        self.kind = SegmentedWidget()
        self.kind.addItem("phone", "Phone app", lambda *_: self.set_kind("phone"))
        self.kind.addItem("web", "Website", lambda *_: self.set_kind("web"))
        self.kind.addItem("key", "API key", lambda *_: self.set_kind("key"))
        v.addWidget(self.kind, 0, Qt.AlignmentFlag.AlignLeft)
        self.pair = PairForm(svc)
        self.key = KeyForm(svc)
        v.addWidget(self.pair)
        v.addWidget(self.key)
        self.set_kind("phone")

    def set_kind(self, kind: str) -> None:
        self.kind.setCurrentItem(kind)
        self.key.setVisible(kind == "key")
        self.pair.setVisible(kind != "key")
        if kind != "key":
            self.pair.set_kind(kind == "web")

    def refresh(self) -> None:
        self.pair.refresh()


KIND_ICON = {"Phone": FluentIcon.PHONE, "Website": FluentIcon.GLOBE, "Key": FluentIcon.CERTIFICATE}


class AppRow(QWidget):
    """One row of the Apps list: how it connects (icon), the name in bold with a short grey line under it, and
    today's points (and the cap, when it has one) on the right. The list paints the selection behind it."""

    def __init__(self, a: dict):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)  # clicks reach the list
        h = QHBoxLayout(self)
        h.setContentsMargins(14, 8, 12, 8)
        h.setSpacing(12)
        first = a["via"].split(" · ")[0]
        ic = IconWidget(KIND_ICON.get(first, FluentIcon.COMMAND_PROMPT))
        ic.setFixedSize(20, 20)
        h.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(1)
        self.name = StrongBodyLabel(a["name"])
        f = self.name.font()
        f.setPixelSize(15)
        self.name.setFont(f)
        col.addWidget(self.name)
        self.via = CaptionLabel(a["via"])
        self.via.setTextColor(QColor(96, 96, 96), QColor(170, 170, 170))
        col.addWidget(self.via)
        h.addLayout(col, 1)
        right = QVBoxLayout()
        right.setSpacing(1)
        self.points = BodyLabel(f"{a['points']:.1f} pts")
        self.points.setAlignment(Qt.AlignmentFlag.AlignRight)
        right.addWidget(self.points)
        if a["cap"] is not None:
            cap = CaptionLabel(f"cap {a['cap']:g}")
            cap.setTextColor(QColor(96, 96, 96), QColor(170, 170, 170))
            cap.setAlignment(Qt.AlignmentFlag.AlignRight)
            right.addWidget(cap)
        h.addLayout(right)


class AppsPage(Page):
    """Every app in one list; the one picked shows its connections, today's use, its limits and its usage. Adding
    a phone, a website or a key is the Connect button."""

    def __init__(self, svc: "Service"):
        super().__init__("apps", "Apps")
        self.svc = svc
        self.selected: str | None = None
        self.show_quiet = False
        self._shape = None
        self.connect_b = PrimaryPushButton(FluentIcon.ADD, "Connect an app")
        self.connect_b.clicked.connect(lambda: self.show_connect())
        self.head.addWidget(self.connect_b)

        body = QHBoxLayout()
        body.setSpacing(20)
        left = QWidget()
        left.setFixedWidth(280)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(8)
        self.search = SearchLineEdit()
        self.search.setPlaceholderText("Find an app")
        self.search.textChanged.connect(lambda _: self.refresh())
        lv.addWidget(self.search)
        self.list = ListWidget()
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.currentItemChanged.connect(self._picked)
        lv.addWidget(self.list)
        self.quiet_b = TransparentPushButton(FluentIcon.CHEVRON_RIGHT_MED, "")
        self.quiet_b.clicked.connect(self._toggle_quiet)
        lv.addWidget(self.quiet_b, 0, Qt.AlignmentFlag.AlignLeft)
        lv.addStretch(1)
        body.addWidget(left, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        self.detail = AppDetail(svc)
        self.connect = ConnectPanel(svc)
        self.connect.hide()
        self.empty = BodyLabel("No apps yet. Press “Connect an app” to connect an app on a phone, a website, or an "
                               "app that uses an API key.")
        self.empty.setWordWrap(True)
        right.addWidget(self.empty)
        right.addWidget(self.connect)
        right.addWidget(self.detail)
        right.addStretch(1)
        body.addLayout(right, 1)
        self.v.addLayout(body)

    def show_connect(self, kind: str | None = None) -> None:
        self.list.blockSignals(True)
        self.list.clearSelection()
        self.list.setCurrentItem(None)
        self.list.blockSignals(False)
        self.detail.hide()
        self.empty.hide()
        self.connect.show()
        self.connect.pair.start()
        if kind:
            self.connect.set_kind(kind)

    def _toggle_quiet(self) -> None:
        self.show_quiet = not self.show_quiet
        self.refresh()

    def _picked(self, item, _old=None) -> None:
        if item is None:
            return
        self.selected = item.data(Qt.ItemDataRole.UserRole)
        self.connect.hide()
        self.empty.hide()
        self.detail.show()
        self.detail.show_app(self.selected)

    def refresh(self) -> None:
        apps = app_infos(self.svc)
        text = self.search.text().strip().lower()
        quiet = [a for a in apps if a["quiet"]]
        shown = [a for a in apps if (self.show_quiet or text or not a["quiet"])
                 and (not text or text in a["name"].lower())]
        n = len(quiet)
        self.quiet_b.setVisible(bool(n) and not text)
        self.quiet_b.setText(f"Quiet for 30+ days ({n})")
        self.quiet_b.setIcon(FluentIcon.CHEVRON_DOWN_MED if self.show_quiet else FluentIcon.CHEVRON_RIGHT_MED)

        shape = tuple((a["id"], a["name"], a["via"], round(a["points"], 1), a["cap"]) for a in shown)
        if shape != self._shape:
            self._shape = shape
            self.list.blockSignals(True)
            self.list.clear()
            for a in shown:
                cap = "no cap" if a["cap"] is None else f"cap {a['cap']:g}"
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, a["id"])
                item.setToolTip(f"{a['name']} · {a['via']} · {a['points']:.1f} points today · {cap}")
                item.setSizeHint(QSize(0, 62))
                self.list.addItem(item)
                self.list.setItemWidget(item, AppRow(a))
                if a["id"] == self.selected and not self.connect.isVisible():
                    self.list.setCurrentItem(item)
            self.list.setFixedHeight(max(1, len(shown)) * 64 + 6)
            self.list.blockSignals(False)

        if not self.connect.isVisible():
            ids = [a["id"] for a in apps]
            if self.selected not in ids:
                self.selected = shown[0]["id"] if shown else None
                if self.selected:
                    for i in range(self.list.count()):
                        if self.list.item(i).data(Qt.ItemDataRole.UserRole) == self.selected:
                            self.list.blockSignals(True)
                            self.list.setCurrentRow(i)
                            self.list.blockSignals(False)
            self.empty.setVisible(not apps)
            self.detail.setVisible(self.selected is not None)
            if self.selected:
                self.detail.show_app(self.selected)
        else:
            self.connect.refresh()


PERIODS = [("today", "Today"), ("7", "7 days"), ("30", "30 days"), ("all", "All time")]
PERIOD_WORDS = {"today": "today", "7": "today and the 6 days before", "30": "today and the 29 days before",
                "all": "everything recorded"}
MEASURES = [("questions", "Questions"), ("tokens", "Tokens"), ("plan_points", "Plan points"),
            ("api_price_usd", "API price")]
GROUPS = [("app", "By app"), ("device", "By device"), ("model", "By model")]
ENDING_WORDS = {"done": "done", "stopped": "stopped", "declined": "declined", "rounds": "ran out of rounds",
                "cut short": "cut short", "failed": "failed"}


def period_start(period: str, now: float | None = None) -> float:
    """Where a period starts: midnight today, 6 or 29 days before that, or the beginning."""
    now = time.time() if now is None else now
    days = {"today": 0, "7": 6, "30": 29}.get(period)
    return 0.0 if days is None else start_of_today(now - days * 86400)


def buckets(period: str, first_at: float | None, now: float | None = None) -> tuple[str, list[str], list[str]]:
    """(step, keys, labels) for the bars: per hour today, per day for 7 and 30 days, and for all time per day when
    it covers two months or less, else per month."""
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now)
    if period == "today":
        hours = [today.replace(hour=h, minute=0, second=0, microsecond=0) for h in range(today.hour + 1)]
        return "hour", [d.strftime("%Y-%m-%d %H") for d in hours], [d.strftime("%H:00") for d in hours]
    start = period_start(period, now) if period != "all" else first_at
    if start is None:
        return "day", [], []
    first = datetime.fromtimestamp(start).date()
    if period == "all" and (today.date() - first).days > 62:
        months, y, m = [], first.year, first.month
        while (y, m) <= (today.year, today.month):
            months.append(datetime(y, m, 1))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return "month", [d.strftime("%Y-%m") for d in months], [d.strftime("%b %Y") for d in months]
    days = [first + timedelta(days=i) for i in range((today.date() - first).days + 1)]
    return "day", [d.strftime("%Y-%m-%d") for d in days], [d.strftime("%d %b").lstrip("0") for d in days]


def short_number(n: float) -> str:
    n = float(n or 0)
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return f"{n:.0f}"


def measure_text(value: float, measure: str) -> str:
    if measure == "questions":
        return f"{value:.0f}"
    if measure == "tokens":
        return short_number(value)
    if measure == "plan_points":
        return f"{value:.1f}"
    return f"${value:.2f}"


def ended_text(ending: str, error_kind: str | None) -> str:
    return f"failed ({error_kind or 'other'})" if ending == "failed" else ENDING_WORDS.get(ending, ending)


def card(*widgets) -> tuple[SimpleCardWidget, QVBoxLayout]:
    c = SimpleCardWidget()
    v = QVBoxLayout(c)
    v.setContentsMargins(16, 12, 16, 14)
    v.setSpacing(8)
    for w in widgets:
        v.addWidget(w) if isinstance(w, QWidget) else v.addLayout(w)
    return c, v


def table(cols: list[str], stretch: tuple[int, ...]) -> TableWidget:
    """Columns fit their contents, except the [stretch] ones, which share the rest and shorten long text."""
    t = TableWidget()
    t.setColumnCount(len(cols))
    t.setHorizontalHeaderLabels(cols)
    t.verticalHeader().hide()
    t.setEditTriggers(TableWidget.EditTrigger.NoEditTriggers)
    t.setWordWrap(False)
    t.setTextElideMode(Qt.TextElideMode.ElideRight)
    head = t.horizontalHeader()
    head.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    for c in stretch:
        head.setSectionResizeMode(c, QHeaderView.ResizeMode.Stretch)
    t.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    t.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    return t


def fit_rows(t: TableWidget) -> None:
    """Tall enough for every row, so the page scrolls rather than the table."""
    rows = max(1, t.rowCount())
    t.setFixedHeight(t.horizontalHeader().height() + rows * t.verticalHeader().defaultSectionSize() + 6)


class UsagePage(QWidget):
    """A dashboard of the usage records: filters at the top, and everything under them follows the filters, apart
    from plan use, which is the whole Claude plan's. On the Apps page it follows one app (lock_app): the app filter,
    plan use and the share per app are then hidden."""

    def __init__(self, svc: "Service", app: str | None = None):
        super().__init__()
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(0, 0, 0, 0)
        self.v.setSpacing(10)
        self.svc = svc
        self.locked = app
        self.period = "7"
        self.filters: dict[str, str] = {c: "" for c in FILTER_COLUMNS}
        self.limit = 20
        self._sig = None
        self._choices: dict[str, list[str]] = {c: [] for c in FILTER_COLUMNS}

        # filters
        self.periods = SegmentedWidget()
        for key, words in PERIODS:
            self.periods.addItem(key, words, lambda *_, k=key: self._set_period(k))
        self.periods.setCurrentItem(self.period)
        self.reset_b = PushButton(FluentIcon.SYNC, "Reset filters")
        self.reset_b.clicked.connect(self.reset)
        top = QHBoxLayout()
        top.addWidget(self.periods)
        top.addStretch(1)
        top.addWidget(self.reset_b)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(2)
        self.pick: dict[str, ComboBox] = {}
        self.pick_label: dict[str, CaptionLabel] = {}
        for j, (col, words) in enumerate([("app", "App"), ("device", "Device"), ("model", "Model"),
                                          ("ending", "Ended")]):
            self.pick_label[col] = CaptionLabel(words)
            grid.addWidget(self.pick_label[col], 0, j)
            box = ComboBox()
            box.addItem("All")
            box.currentIndexChanged.connect(lambda i, c=col: self._picked(c, i))
            grid.addWidget(box, 1, j)
            grid.setColumnStretch(j, 1)
            self.pick[col] = box
        self.span = CaptionLabel("")
        self.v.addWidget(card(top, grid, self.span)[0])

        # headline numbers
        kpis = QGridLayout()
        kpis.setSpacing(10)
        self.kpi: dict[str, SubtitleLabel] = {}
        for i, (key, words) in enumerate([("questions", "Questions"), ("tokens", "Tokens"),
                                          ("plan_points", "Plan points"), ("api_price_usd", "API price"),
                                          ("ok", "Ended well"), ("times", "Average wait · run")]):
            value = SubtitleLabel("—")
            c, _ = card(CaptionLabel(words), value)
            kpis.addWidget(c, i // 3, i % 3)
            self.kpi[key] = value
        self.v.addLayout(kpis)

        # plan use
        self.five, self.five_bar = CaptionLabel(""), ProgressBar()
        self.week, self.week_bar = CaptionLabel(""), ProgressBar()
        meters = QHBoxLayout()
        meters.setSpacing(24)
        for label, bar in ((self.five, self.five_bar), (self.week, self.week_bar)):
            col = QVBoxLayout()
            col.addWidget(label)
            col.addWidget(bar)
            meters.addLayout(col, 1)
        self.plan_card = card(self._head("Plan use", "the whole Claude plan, as Claude Code last reported it; "
                                                     "the filters don't change it"), meters)[0]
        self.v.addWidget(self.plan_card)

        # over time
        self.measure = ComboBox()
        for _, words in MEASURES:
            self.measure.addItem(words)
        self.measure.currentIndexChanged.connect(lambda _: self._redraw())
        self.step_words = CaptionLabel("")
        self.chart = StackedBars()
        self.v.addWidget(card(self._head("Over time", None, self.step_words, self.measure), self.chart)[0])

        # shares
        self.share = ShareList()
        self.share_note = CaptionLabel("")
        self.ends = ShareList()
        self.fail_note = CaptionLabel("")
        self.fail_note.setWordWrap(True)
        two = QHBoxLayout()
        two.setSpacing(10)
        self.share_card = card(StrongBodyLabel("Share per app"), self.share, self.share_note)[0]
        two.addWidget(self.share_card, 1)
        two.addWidget(card(StrongBodyLabel("How runs ended"), self.ends, self.fail_note)[0], 1)
        self.v.addLayout(two)

        # breakdown
        self.group = ComboBox()
        for _, words in GROUPS:
            self.group.addItem(words)
        self.group.currentIndexChanged.connect(lambda _: self._redraw())
        self.table = table(["App", "Questions", "Tokens", "Plan points", "API price", "Average wait", "Failed"], (0,))
        self.table.cellClicked.connect(self._row_clicked)
        self._rows: list[str] = []
        self.v.addWidget(card(self._head("Breakdown", "click a row to filter by it", None, self.group),
                              self.table)[0])

        # runs
        self.runs_title = StrongBodyLabel("Runs")
        self.recent = table(["Time", "App", "Device", "Model", "Waited", "Took", "Tokens", "Points", "Ended"],
                            (1, 2, 3))
        self.more_b = PushButton("Show more")
        self.more_b.clicked.connect(self._more)
        more = QHBoxLayout()
        more.addStretch(1)
        more.addWidget(self.more_b)
        more.addStretch(1)
        self.v.addWidget(card(self.runs_title, self.recent, more)[0])

        note = CaptionLabel(POINTS_NOTE + " Questions and answers are never stored, so they never show here.")
        note.setWordWrap(True)
        self.v.addWidget(note)
        self.lock_app(app)

    def lock_app(self, aid: str | None) -> None:
        """Follow one app only (None: every app, with the app filter)."""
        self.locked = aid
        for w in (self.pick["app"], self.pick_label["app"], self.plan_card, self.share_card):
            w.setVisible(aid is None)
        if aid is not None and self.group.currentIndex() == 0:
            self.group.blockSignals(True)
            self.group.setCurrentIndex(1)  # one app: by device says more than by app
            self.group.blockSignals(False)
        self.limit = 20
        self._redraw()

    @staticmethod
    def _head(title: str, note: str | None, extra: QWidget | None = None, right: QWidget | None = None):
        h = QHBoxLayout()
        h.setSpacing(8)
        h.addWidget(StrongBodyLabel(title))
        if note:
            h.addWidget(CaptionLabel("· " + note))
        if extra is not None:
            h.addWidget(extra)
        h.addStretch(1)
        if right is not None:
            right.setMinimumWidth(150)
            h.addWidget(right)
        return h

    # --- the owner's choices --------------------------------------------------------------------------------------------

    def _set_period(self, key: str) -> None:
        self.period = key
        self.limit = 20
        self._redraw()

    def _picked(self, col: str, i: int) -> None:
        values = self._choices[col]
        self.filters[col] = values[i - 1] if 1 <= i <= len(values) else ""
        self.limit = 20
        self._redraw()

    def set_filter(self, col: str, value: str) -> None:
        values = self._choices[col]
        box = self.pick[col]
        box.blockSignals(True)
        box.setCurrentIndex(values.index(value) + 1 if value in values else 0)
        box.blockSignals(False)
        self.filters[col] = value if value in values else ""
        self.limit = 20
        self._redraw()

    def _row_clicked(self, r: int, _c: int) -> None:
        if 0 <= r < len(self._rows):
            self.set_filter(GROUPS[self.group.currentIndex()][0], self._rows[r])

    def _more(self) -> None:
        self.limit += 50
        self._redraw()

    def reset(self) -> None:
        self.period = "7"
        self.periods.setCurrentItem("7")
        for col, box in self.pick.items():
            box.blockSignals(True)
            box.setCurrentIndex(0)
            box.blockSignals(False)
            self.filters[col] = ""
        self.limit = 20
        self._redraw()

    # --- drawing ------------------------------------------------------------------------------------------------------

    def _redraw(self) -> None:
        self._sig = None
        self.refresh()

    def refresh(self) -> None:
        u = self.svc.usage
        plan = self.svc.plan_use() or {}
        sig = (u.version(), plan.get("five_hour"), plan.get("seven_day"), isDarkTheme(), self.period, self.locked,
               tuple(self.filters.values()), self.measure.currentIndex(), self.group.currentIndex(), self.limit,
               time.strftime("%Y-%m-%d %H"))
        if sig == self._sig:
            return  # the tray asks up to four times a second; redraw only when something changed
        self._sig = sig
        p = self.svc.pairings
        self._fill_choices(u.choices())
        apps_all = self._choices["app"]  # an app's colour follows its place here, so filters don't repaint it
        since, f = period_start(self.period), dict(self.filters)
        if self.locked is not None:
            f["app"] = self.locked

        s = u.summary(since, f)
        n = s["questions"]
        self.span.setText(f"Showing {PERIOD_WORDS[self.period]}: {n} question{'s' * (n != 1)}.")
        self.kpi["questions"].setText(str(n))
        self.kpi["tokens"].setText(short_number(s["tokens"]))
        self.kpi["plan_points"].setText(f"{s['plan_points']:.1f}")
        self.kpi["api_price_usd"].setText(f"${s['api_price_usd']:.2f}")
        self.kpi["ok"].setText(f"{round(100 * s['done'] / n)}%" if n else "—")
        self.kpi["times"].setText(f"{seconds(s['avg_queued_ms'])} · {seconds(s['avg_run_ms'])}" if n else "—")

        five, week = plan.get("five_hour"), plan.get("seven_day")
        for label, bar, words, val in ((self.five, self.five_bar, "5-hour window", five),
                                       (self.week, self.week_bar, "7-day window", week)):
            known = isinstance(val, (int, float))
            label.setText(f"{words} · {round(val * 100)}%" if known else f"{words} · not reported yet")
            bar.setValue(round(val * 100) if known else 0)

        m = MEASURES[self.measure.currentIndex()][0]
        step, keys, labels = buckets(self.period, s["first_at"])
        self.step_words.setText("· " + {"hour": "per hour", "day": "per day", "month": "per month"}[step])
        sums = u.series(since, f, step)
        shown_apps = [a for a in apps_all if any((k, a) in sums for k in keys)]
        self.chart.set_data(labels, [(p.app_name(a), series_colour(apps_all.index(a)),
                                      [sums.get((k, a), {}).get(m, 0) for k in keys]) for a in shown_apps],
                            lambda v: measure_text(v, m))

        per_app = {r["key"]: r for r in u.breakdown(since, f, "app")}
        total = sum(r[m] for r in per_app.values()) or 0
        self.share.set_rows([(p.app_name(a), f"{measure_text(r[m], m)} · {round(100 * r[m] / total) if total else 0}%",
                              r[m] / total if total else 0, series_colour(apps_all.index(a)))
                             for a, r in sorted(per_app.items(), key=lambda x: -x[1][m])])
        self.share_note.setText(f"Measured in {MEASURES[self.measure.currentIndex()][1].lower()}."
                                if per_app else "No runs match these filters.")

        e = u.endings(since, f)
        order = [k for k in ENDING_WORDS if k in e["endings"]]
        self.ends.set_rows([(ENDING_WORDS[k], f"{e['endings'][k]} · {round(100 * e['endings'][k] / n)}%",
                             e["endings"][k] / n, ending_colour(k)) for k in order] if n else [])
        self.fail_note.setText("Failures: " + " · ".join(f"{k} {c}" for k, c in e["failures"].items())
                               if e["failures"] else ("No failures." if n else "No runs match these filters."))

        by = GROUPS[self.group.currentIndex()][0]
        rows = u.breakdown(since, f, by)
        self._rows = [r["key"] for r in rows]
        self.table.setHorizontalHeaderItem(0, QTableWidgetItem({"app": "App", "device": "Device", "model": "Model"}[by]))
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            name = p.app_name(r["key"]) if by == "app" else r["key"]
            for j, val in enumerate([name, r["questions"], short_number(r["tokens"]), f"{r['plan_points']:.1f}",
                                     f"${r['api_price_usd']:.2f}", seconds(r["avg_queued_ms"]), r["failed"]]):
                self.table.setItem(i, j, QTableWidgetItem(str(val)))
        fit_rows(self.table)

        runs = u.runs(since, f, self.limit)
        self.runs_title.setText(f"Runs · showing {len(runs)} of {n}")
        self.recent.setRowCount(len(runs))
        for i, x in enumerate(runs):
            pts = "—" if x["plan_points"] is None else f"{x['plan_points']:.1f}"
            for j, val in enumerate([when(x["asked_at"]), p.app_name(x["app"]), x["device"], x["model"],
                                     seconds(x["queued_ms"]), seconds(x["run_ms"]), short_number(x["tokens"]), pts,
                                     ended_text(x["ending"], x["error_kind"])]):
                self.recent.setItem(i, j, QTableWidgetItem(str(val)))
        fit_rows(self.recent)
        self.more_b.setVisible(len(runs) < n)

    def _fill_choices(self, choices: dict[str, list[str]]) -> None:
        """Puts new apps, devices, models or endings into the filter lists, keeping what is picked."""
        p = self.svc.pairings
        for col, values in choices.items():
            if values == self._choices[col]:
                continue
            self._choices[col] = values
            box = self.pick[col]
            box.blockSignals(True)
            box.clear()
            box.addItem("All")
            for v in values:
                box.addItem(p.app_name(v) if col == "app" else ENDING_WORDS.get(v, v) if col == "ending" else v)
            keep = self.filters[col]
            box.setCurrentIndex(values.index(keep) + 1 if keep in values else 0)
            if keep not in values:
                self.filters[col] = ""
            box.blockSignals(False)


POINTS_NOTE = ("Plan points are estimates: 100 points is one full 5-hour window of the Claude plan, and Claude only "
               "reports the plan's total, so ClaudeIn shares it out between the apps by when they ran and their tokens.")


KEY_PRIORITY_WORDS = [("interactive", "Normal"), ("background", "Background (waits behind people)")]
ALL_MODEL_IDS = [m for m, _ in KNOWN_MODELS]


def models_text(models: list[str]) -> str:
    """The key's models button: "Models: All", or how many of the known ones it may use."""
    return "Models: All" if not models else f"Models: {len(models)} of {len(ALL_MODEL_IDS)}"


class ModelsDialog(MessageBoxBase):
    """Which models one API key may use: all of them, or the ones ticked."""

    def __init__(self, chosen: list[str], parent):
        super().__init__(parent)
        self.viewLayout.addWidget(SubtitleLabel("Models for this key"))
        note = CaptionLabel("The app only sees these models. If it asks for another one, the key's default model "
                            "answers instead.")
        note.setWordWrap(True)
        self.viewLayout.addWidget(note)
        self.all = SwitchButton()
        self.all.setOnText("All models")
        self.all.setOffText("Only the ones ticked")
        self.all.setChecked(not chosen)
        self.viewLayout.addWidget(self.all)
        self.checks: dict[str, CheckBox] = {}
        for mid, name in KNOWN_MODELS:
            c = CheckBox(f"{name}  ({mid})")
            c.setChecked(mid in chosen)
            c.setEnabled(bool(chosen))
            self.checks[mid] = c
            self.viewLayout.addWidget(c)
        self.all.checkedChanged.connect(lambda on: [c.setEnabled(not on) for c in self.checks.values()])
        self.yesButton.setText("Save")
        self.cancelButton.setText("Cancel")
        self.widget.setMinimumWidth(420)

    def chosen(self) -> list[str]:
        """[] for all models, else the ticked ones in ClaudeIn's order."""
        if self.all.isChecked():
            return []
        return [m for m in ALL_MODEL_IDS if self.checks[m].isChecked()]

    def validate(self) -> bool:
        if not self.all.isChecked() and not self.chosen():
            InfoBar.warning("No model ticked", "Tick at least one model, or switch on All models.", duration=4000,
                            position=InfoBarPosition.TOP, parent=self)
            return False
        return True


def fill_models(box: ComboBox, models: list[str], current: str | None) -> None:
    """A default-model box offering only the key's models (all when it has no list)."""
    box.blockSignals(True)
    box.clear()
    items = models or ALL_MODEL_IDS
    box.addItems(items)
    if current and current not in items and not models:
        box.addItem(current)
    box.setCurrentText(current if current and (current in items or not models) else items[0])
    box.blockSignals(False)


class KeyForm(QWidget):
    """Connect an app, API key (phase 10a): for apps that don't know ClaudeIn. A new key is shown once."""

    def __init__(self, svc: "Service"):
        super().__init__()
        self.svc = svc
        mv = QVBoxLayout(self)
        mv.setContentsMargins(0, 0, 0, 0)
        mv.setSpacing(8)
        intro = BodyLabel("For an app that can use an Anthropic or OpenAI API key with its own address (often called "
                          "“Base URL”). Its questions run on your Claude plan.")
        intro.setWordWrap(True)
        mv.addWidget(intro)
        note = CaptionLabel("Your Claude plan is for your personal use. Use keys only in your own apps on your own "
                            "devices; don't give a key to anyone else. Anyone who has a key can use your plan until "
                            "you switch it off.")
        note.setWordWrap(True)
        mv.addWidget(note)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        grid.addWidget(StrongBodyLabel("App"), 0, 0)
        self.app = LineEdit()
        self.app.setPlaceholderText("The app's name, such as Open WebUI")
        grid.addWidget(self.app, 0, 1)
        grid.addWidget(StrongBodyLabel("Default model"), 1, 0)
        self.model = ComboBox()
        self.model.addItems(ALL_MODEL_IDS)
        self.model.setCurrentText("claude-sonnet-5-5")
        self.new_models: list[str] = []  # [] = all models
        self.new_models_b = PushButton(models_text([]))
        self.new_models_b.clicked.connect(self._pick_new_models)
        modelrow = QHBoxLayout()
        modelrow.addWidget(self.model, 1)
        modelrow.addWidget(self.new_models_b)
        grid.addLayout(modelrow, 1, 1)
        grid.addWidget(StrongBodyLabel("Priority"), 2, 0)
        self.priority = ComboBox()
        self.priority.addItems([w for _, w in KEY_PRIORITY_WORDS])
        grid.addWidget(self.priority, 2, 1)
        grid.addWidget(StrongBodyLabel("Other devices"), 3, 0)
        self.new_remote = switch("Allowed", "This PC only")
        grid.addWidget(self.new_remote, 3, 1)
        mv.addLayout(grid)
        help_ = CaptionLabel("The default model is used when the app asks for a model ClaudeIn doesn't know (for "
                             "example a GPT model).")
        help_.setWordWrap(True)
        mv.addWidget(help_)
        make_b = PrimaryPushButton(FluentIcon.ADD, "Make the key")  # not "go": that name is the async helper
        make_b.clicked.connect(self._make)
        mv.addWidget(make_b, 0, Qt.AlignmentFlag.AlignLeft)

        self.made = SimpleCardWidget()
        rv = QVBoxLayout(self.made)
        rv.setContentsMargins(16, 14, 16, 16)
        rv.setSpacing(8)
        self.made_title = SubtitleLabel("")
        rv.addWidget(self.made_title)
        rv.addWidget(BodyLabel("Copy the key now: it is shown only once. If you lose it, forget it and make a new one."))
        self.key = CopyField("Key")
        rv.addWidget(self.key)
        rv.addWidget(CaptionLabel("In the app's settings, paste the key as its API key, and one of these as its "
                                  "address (Base URL):"))
        self.here = CopyField("Anthropic-style, this PC")
        self.here_v1 = CopyField("OpenAI-style, this PC")
        self.far = CopyField("Anthropic-style, other devices")
        self.far_v1 = CopyField("OpenAI-style, other devices")
        self.far_note = CaptionLabel("On your other devices: switch on “Keys work on my other devices” in Settings; "
                                     "the address appears there.")
        self.far_note.setWordWrap(True)
        for w in (self.here, self.here_v1, self.far, self.far_v1, self.far_note):
            rv.addWidget(w)
        self.made.hide()
        mv.addWidget(self.made)

    def hideEvent(self, e):
        """A new key is shown only until it is left or the window closes."""
        self.key.set_value("")
        self.made.hide()
        super().hideEvent(e)

    def _make(self) -> None:
        name = self.app.text().strip()
        if not name:
            InfoBar.warning("Missing name", "Type the app's name.", duration=4000, position=InfoBarPosition.TOP,
                            parent=self.window())
            return
        priority = KEY_PRIORITY_WORDS[max(0, self.priority.currentIndex())][0]
        try:
            dev, key = self.svc.pair_key(name, self.model.currentText(), priority, self.new_remote.isChecked(),
                                         self.new_models)
        except ValueError as e:
            InfoBar.warning("Can't make the key", str(e), duration=5000, position=InfoBarPosition.TOP,
                            parent=self.window())
            return
        address = local_address(self.svc)
        self.made_title.setText(f"Key for {dev.app_name}")
        self.key.set_value(key)
        self.here.set_value(address)
        self.here_v1.set_value(address + "/v1")
        far = self.svc.remote_address if dev.remote else None
        for w, v in ((self.far, far), (self.far_v1, far and far + "/v1")):
            w.setVisible(bool(v))
            if v:
                w.set_value(v)
        self.far_note.setVisible(dev.remote and not far)
        self.made.show()
        self.app.setText("")
        self._set_new_models([])

    def _set_new_models(self, models: list[str]) -> None:
        self.new_models = models
        self.new_models_b.setText(models_text(models))
        fill_models(self.model, models, self.model.currentText())

    def _pick_new_models(self) -> None:
        box = ModelsDialog(self.new_models, self.window())
        if box.exec():
            self._set_new_models(box.chosen())


class OtherDevicesSection(Section):
    """Settings, Other devices: API keys through Tailscale (phase 10d) and the phone-access check."""

    def __init__(self, svc: "Service"):
        super().__init__()
        self.svc = svc
        self.remote_sw = switch(checked=bool(svc.settings.remote_keys))
        self.remote_sw.checkedChanged.connect(lambda on: go(self._set_remote(on)))
        self.remote_card = row(FluentIcon.GLOBE, "Keys work on my other devices",
                               "Phones, tablets and other computers with your Tailscale on them, at home and away. "
                               "Only keys with “Other devices” switched on work there. Nothing is opened to the "
                               "internet.", self.remote_sw)
        self.v.addWidget(self.remote_card)
        self.remote_state = CaptionLabel("")
        self.remote_state.setWordWrap(True)
        self.remote_card.layout().itemAt(1).layout().addWidget(self.remote_state)
        self.far = CopyField("Anthropic-style apps")
        self.far_v1 = CopyField("OpenAI-style apps")
        self.v.addWidget(self.far)
        self.v.addWidget(self.far_v1)
        self.rule_b = PushButton(FluentIcon.SETTING, "Set up the firewall rule…")
        self.rule_b.clicked.connect(lambda: go(self._set_up_rule()))
        self.rule_b.hide()
        self.v.addWidget(self.rule_b, 0, Qt.AlignmentFlag.AlignLeft)
        self._rule_state: str | None = None
        self._rule_checking = False

        self.phone_check_b = PushButton(FluentIcon.SYNC, "Run the check")
        self.phone_check_b.clicked.connect(lambda: go(self.check_phones()))
        self.phone_setup_b = PrimaryPushButton(FluentIcon.CERTIFICATE, "Set up phone access")
        self.phone_setup_b.clicked.connect(lambda: go(self._set_up_phones()))
        self.phone_setup_b.hide()
        self.phone_card = row(FluentIcon.PHONE, "Phone access",
                              "Checks whether phones can reach this PC at home and away.",
                              hbox(self.phone_setup_b, self.phone_check_b))
        self.v.addWidget(self.phone_card)

    def refresh(self) -> None:
        self._show_remote()

    # --- keys on other devices ---------------------------------------------------------------------------------------

    async def _set_remote(self, on: bool) -> None:
        self.remote_sw.setEnabled(False)
        self.remote_state.setText("Switching on… (asking Tailscale for the certificate)" if on else "Switching off…")
        try:
            await self.svc.set_remote_keys(on)
        finally:
            self.remote_sw.setEnabled(True)
        self._rule_state = None
        self.refresh()

    async def _check_rule(self) -> None:
        if self._rule_checking:
            return
        self._rule_checking = True
        try:
            self._rule_state = (await self.svc.remote_rule()).state
        finally:
            self._rule_checking = False
        self._show_remote()

    async def _set_up_rule(self) -> None:
        box = MessageBox("Set up the firewall rule?",
                         "ClaudeIn adds one Windows Firewall rule: your Tailscale devices may reach port "
                         f"{self.svc.remote_port or self.svc.settings.remote_key_port}, only through Tailscale, and "
                         "only to ClaudeIn.\n\nWindows will ask for permission. Click Yes.", self.window())
        box.yesButton.setText("Continue")
        box.cancelButton.setText("Cancel")
        if not box.exec():
            return
        self.rule_b.setEnabled(False)
        try:
            result = await self.svc.set_up_remote_rule()
        finally:
            self.rule_b.setEnabled(True)
        if result != "done":
            self._info(False, "Not set up", "Windows' question was answered No, so nothing changed."
                       if result == "cancelled" else "Windows Firewall refused the change.")
        self._rule_state = None
        await self._check_rule()

    def _show_remote(self) -> None:
        svc = self.svc
        on = bool(svc.settings.remote_keys)
        set_checked(self.remote_sw, on)
        far = svc.remote_address if on else None
        for w, v in ((self.far, far), (self.far_v1, far and far + "/v1")):
            w.setVisible(bool(v))
            if v:
                w.set_value(v)
        if not on:
            self.remote_state.setText("Off. Keys work only on this PC.")
            self.rule_b.hide()
            return
        if far:
            text = "On. The addresses for your other devices:"
            if self._rule_state is None:
                go(self._check_rule())
            elif self._rule_state != "ok":
                text += "\n✗ The firewall rule isn't set up yet, so other devices can't reach this PC."
            self.remote_state.setText(text)
            self.rule_b.setVisible(self._rule_state not in (None, "ok"))
        else:
            self.remote_state.setText("✗ " + (svc.remote_problem or "Not open yet."))
            self.rule_b.hide()

    # --- phones ------------------------------------------------------------------------------------------------------

    async def check_phones(self) -> None:
        """The "Phone access" check: three plain lines, and the set-up button if the firewall rule is missing."""
        self.phone_check_b.setEnabled(False)
        self.phone_check_b.setText("Checking…")
        try:
            pa = await self.svc.phone_access()
        finally:
            self.phone_check_b.setEnabled(True)
            self.phone_check_b.setText("Run the check")
        self.phone_card.caption.setText("\n".join(("✓ " if ok else "✗ ") + text for ok, text in pa.lines))
        self.phone_setup_b.setVisible(pa.needs_rule)

    async def _set_up_phones(self) -> None:
        box = MessageBox("Set up phone access?",
                         "ClaudeIn adds one Windows Firewall rule: phones may reach port "
                         f"{self.svc.phone_port or self.svc.settings.phone_port}, only from Tailscale and your home "
                         "network, and only to ClaudeIn. It also removes the older, wider ClaudeIn rules.\n\n"
                         "Windows will ask for permission. Click Yes.", self.window())
        box.yesButton.setText("Continue")
        box.cancelButton.setText("Cancel")
        if not box.exec():
            return
        self.phone_setup_b.setEnabled(False)
        try:
            result = await self.svc.set_up_phone_access()
        finally:
            self.phone_setup_b.setEnabled(True)
        if result == "done":
            self._info(True, "Phone access set up", "The firewall rule is in place.")
        elif result == "cancelled":
            self._info(False, "Not set up", "Windows' question was answered No, so nothing changed.")
        else:
            self._info(False, "Couldn't set up phone access", "Windows Firewall refused the change.")
        await self.check_phones()


class GeneralPage(Section):
    """Settings, ClaudeIn: how it runs on this PC, its files, and updates."""

    def __init__(self, svc: "Service", restart: Callable[[], None], quit_: Callable[[], None] | None = None):
        super().__init__()
        self.svc = svc
        self.restart = restart
        self.quit_ = quit_  # used after an update's installer has started

        self.workers = ComboBox()
        self.workers.addItems([str(n) for n in range(1, MAX_WORKERS + 1)])
        self.workers.setCurrentIndex(svc.settings.workers - 1)
        self.workers.currentIndexChanged.connect(lambda i: svc.scheduler.set_workers(i + 1))
        self.v.addWidget(row(FluentIcon.SPEED_HIGH, "Runs at once",
                             "How many questions Claude Code answers at the same time. The rest wait in line.",
                             self.workers))

        self.autostart = SwitchButton()
        self.autostart.setOnText("On")
        self.autostart.setOffText("Off")
        self.autostart.setChecked(autostart.enabled())
        self.autostart.checkedChanged.connect(self._autostart)
        self.v.addWidget(row(FluentIcon.POWER_BUTTON, "Start with Windows",
                             "Starts ClaudeIn when you sign in to Windows.", self.autostart))

        self.restart_sw = SwitchButton()
        self.restart_sw.setOnText("On")
        self.restart_sw.setOffText("Off")
        self.restart_sw.setChecked(svc.settings.restart_if_stopped)
        self.restart_sw.checkedChanged.connect(lambda on: asyncio.ensure_future(self._restart_switch(on)))
        self.v.addWidget(row(FluentIcon.SYNC, "Restart ClaudeIn if it stops",
                             "Starts ClaudeIn again within 5 minutes if it ever stops without Quit. Off by default: "
                             "Windows Defender can take this kind of task for malware.", self.restart_sw))

        self.awake = SwitchButton()
        self.awake.setOnText("On")
        self.awake.setOffText("Off")
        self.awake.setChecked(svc.settings.keep_awake)
        self.awake.checkedChanged.connect(svc.scheduler.set_keep_awake)
        self.v.addWidget(row(FluentIcon.BRIGHTNESS, "Keep PC awake",
                             "Off: the PC stays awake only while a question is going or waiting. On: always, for "
                             "long trips away.", self.awake))

        logs = PushButton(FluentIcon.FOLDER, "Open")
        logs.clicked.connect(lambda: os.startfile(str(svc.folder / "logs")))
        self.v.addWidget(row(FluentIcon.DOCUMENT, "Logs folder",
                             "What ClaudeIn did: times, apps, models and how runs ended. Never questions, answers or "
                             "codes.", logs))

        token = PushButton(FluentIcon.SYNC, "New token")
        token.clicked.connect(self._new_token)
        self.v.addWidget(row(FluentIcon.CERTIFICATE, "Local token",
                             "The key programs on this PC (such as Village) use. A new one stops the old one at once.",
                             token))

        backup_b = PushButton(FluentIcon.SAVE, "Back up…")
        backup_b.clicked.connect(self._backup)
        restore_b = PushButton(FluentIcon.HISTORY, "Restore…")
        restore_b.clicked.connect(self._restore)
        box = QWidget()
        hb = QHBoxLayout(box)
        hb.setContentsMargins(0, 0, 0, 0)
        hb.addWidget(backup_b)
        hb.addWidget(restore_b)
        self.v.addWidget(row(FluentIcon.SAVE_AS, "Pairings",
                             "Saves the certificate and the paired devices in one file, so a lost .claudein folder "
                             "doesn't mean pairing every phone again.", box))

        self.check_b = PushButton(FluentIcon.SEND, "Check")
        self.check_b.clicked.connect(lambda: asyncio.ensure_future(self._check()))
        self.v.addWidget(row(FluentIcon.ROBOT, "Check Claude Code",
                             "Asks Claude one tiny Haiku question to confirm it really answers. Uses a very small "
                             "amount of the plan. (Signing in and Check again, under Claude, cost nothing.)",
                             self.check_b))
        self._build_updates()

    def refresh(self) -> None:
        self.workers.blockSignals(True)
        self.workers.setCurrentIndex(self.svc.settings.workers - 1)
        self.workers.blockSignals(False)
        for w, value in ((self.awake, self.svc.settings.keep_awake), (self.autostart, autostart.enabled()),
                         (self.restart_sw, self.svc.settings.restart_if_stopped)):
            w.blockSignals(True)
            w.setChecked(value)
            w.blockSignals(False)
        self._refresh_updates()

    # --- updates (phase 6) -------------------------------------------------------------------------------------------

    def _build_updates(self) -> None:
        self.update_install_b = PrimaryPushButton(FluentIcon.DOWNLOAD, "Install")
        self.update_install_b.clicked.connect(self._install_update)
        self.update_install_b.hide()
        self.update_check_b = PushButton(FluentIcon.SYNC, "Check now")
        self.update_check_b.clicked.connect(lambda: go(self.svc.updates.check()))
        self.update_auto = SwitchButton()
        self.update_auto.setOnText("Auto")
        self.update_auto.setOffText("Off")
        self.update_auto.setChecked(self.svc.settings.check_updates)
        self.update_auto.checkedChanged.connect(self._auto_updates)
        self.update_card = row(FluentIcon.UPDATE, "Updates", " ",
                               hbox(self.update_install_b, self.update_check_b, self.update_auto))
        self.v.addWidget(self.update_card)
        self.update_bar = ProgressBar()
        self.update_bar.hide()
        self.v.addWidget(self.update_bar)

    def _auto_updates(self, on: bool) -> None:
        self.svc.settings.check_updates = on
        self.svc.settings.save(self.svc.folder)

    def _refresh_updates(self) -> None:
        from .config import VERSION

        u = self.svc.updates
        s = u.status
        lines = [f"This is ClaudeIn {VERSION}." + ("" if u.can_install else
                                                  " It runs from .venv, so it is updated with git, not here.")]
        r = s.release
        if s.state == "checking":
            lines.append("Checking GitHub…")
        elif s.state == "up_to_date":
            lines.append("It is up to date" + (f" (checked {when(s.checked_at)})." if s.checked_at else "."))
        elif r is not None and s.state in ("available", "failed"):
            lines.append(f"ClaudeIn {r.version} is available.")
            if r.notes:
                lines.append(r.notes[:400] + ("…" if len(r.notes) > 400 else ""))
        if s.state == "downloading":
            lines.append(f"Downloading ClaudeIn {r.version}… {s.done / 1e6:.0f} of {s.total / 1e6:.0f} MB")
        elif s.state == "verifying":
            lines.append("Checking the update's signature…")
        elif s.state == "installing":
            lines.append("Starting the installer. ClaudeIn closes now and starts again by itself.")
        if s.state == "failed" and s.error:
            lines.append(s.error)
        lines.append("Looks on GitHub every 12 hours. Installing always asks first." if self.svc.settings.check_updates
                     else "Automatic checks are off. Press Check now to look.")
        self.update_card.caption.setText("\n".join(lines))
        busy = s.state in ("checking", "downloading", "verifying", "installing")
        self.update_check_b.setEnabled(not busy)
        show = u.available is not None and u.can_install
        self.update_install_b.setVisible(show)
        self.update_install_b.setEnabled(show and not busy)
        if show:
            self.update_install_b.setText(f"Install {u.available.version}")
        self.update_bar.setVisible(s.state in ("downloading", "verifying"))
        if s.total:
            self.update_bar.setValue(min(100, round(100 * s.done / s.total)))
        self.update_auto.blockSignals(True)
        self.update_auto.setChecked(self.svc.settings.check_updates)
        self.update_auto.blockSignals(False)

    def _install_update(self) -> None:
        r = self.svc.updates.available
        if r is None:
            return
        box = MessageBox(f"Install ClaudeIn {r.version}?",
                         "ClaudeIn downloads it from its GitHub releases, checks its signature, and closes while it "
                         "updates. It starts again by itself. Questions going now will stop.", self.window())
        box.yesButton.setText("Install")
        box.cancelButton.setText("Not now")
        if box.exec():
            go(self._run_install())

    async def _run_install(self) -> None:
        if await self.svc.updates.install():
            if self.quit_ is not None:
                self.quit_()  # the installer is running; it starts the new ClaudeIn when it is done
        else:
            self._info(False, "Update not installed", self.svc.updates.status.error or "Try again later.")

    def _autostart(self, on: bool) -> None:
        autostart.set_enabled(on)

    async def _restart_switch(self, on: bool) -> None:
        ok = await asyncio.to_thread(autostart.set_restart, on)
        self.svc.settings.restart_if_stopped = on and ok
        self.svc.settings.save(self.svc.folder)
        if not ok:
            self._info(False, "Restart task not added", "Windows refused the task that restarts ClaudeIn.")
            self.refresh()

    def _new_token(self) -> None:
        box = MessageBox("Make a new local token?",
                         "Programs on this PC that are running now will be refused until they read the new token.",
                         self.window())
        box.yesButton.setText("New token")
        box.cancelButton.setText("Cancel")
        if box.exec():
            self.svc.token.renew()
            self._info(True, "New local token made", "The old one no longer works.")

    def _backup(self) -> None:
        box = MessageBox("Keep this file private",
                         "The backup lets whoever has it pretend to be ClaudeIn to your phones. Save it somewhere "
                         "only you can reach, such as a private folder or a USB stick you keep.", self.window())
        box.yesButton.setText("Choose where")
        box.cancelButton.setText("Cancel")
        if not box.exec():
            return
        name = f"ClaudeIn pairings {datetime.now():%Y-%m-%d}.claudein-backup"
        path, _ = QFileDialog.getSaveFileName(self.window(), "Back up pairings", str(Path.home() / name),
                                              "ClaudeIn backup (*.claudein-backup)")
        if path:
            from . import backup

            backup.export(self.svc.folder, Path(path))
            self._info(True, "Pairings backed up", path)

    def _restore(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self.window(), "Restore pairings", str(Path.home()),
                                              "ClaudeIn backup (*.claudein-backup);;All files (*)")
        if not path:
            return
        box = MessageBox("Restore pairings?",
                         "This replaces the certificate and the paired devices with the ones in the backup. "
                         "ClaudeIn then restarts. Questions going now will stop.", self.window())
        box.yesButton.setText("Restore and restart")
        box.cancelButton.setText("Cancel")
        if not box.exec():
            return
        try:
            self.svc.restore(Path(path))
        except (ValueError, OSError) as e:
            self._info(False, "Couldn't restore", str(e) or "That file couldn't be read.")
            return
        self.restart()

    async def _check(self) -> None:
        self.check_b.setEnabled(False)
        self.check_b.setText("Checking…")
        try:
            d = await self.svc.check_claude()
        finally:
            self.check_b.setEnabled(True)
            self.check_b.setText("Check")
        ending = d.get("ending", "")
        if ending == "done":
            self._info(True, "Claude Code works", f"Signed in. It answered: {d.get('answer', '').strip()[:60]}")
        else:
            self._info(False, "Claude Code didn't answer", ending.removeprefix("failed: "))


# --- the windows ---------------------------------------------------------------------------------------------------------

class SettingsPage(Page):
    """Claude (account and Claude Code), Other devices (keys through Tailscale, phone access), and ClaudeIn itself."""

    def __init__(self, svc: "Service", restart: Callable[[], None], quit_: Callable[[], None] | None = None):
        super().__init__("settings", "Settings")
        self.claude = ClaudePage(svc)
        self.devices = OtherDevicesSection(svc)
        self.general = GeneralPage(svc, restart, quit_)
        for title, section in (("Claude", self.claude), ("Other devices", self.devices), ("ClaudeIn", self.general)):
            self.v.addSpacing(8)
            self.v.addWidget(SubtitleLabel(title))
            self.v.addWidget(section)

    def refresh(self) -> None:
        for section in (self.claude, self.devices, self.general):
            section.refresh()


# what each name opens: the three pages, and the older names the tray, notices and other code may still use
PAGE_OF = {"overview": "overview", "home": "overview",
           "apps": "apps", "connect": "apps", "devices": "apps", "apikeys": "apps", "usage": "apps", "caps": "apps",
           "settings": "settings", "claude": "settings", "general": "settings", "phones": "settings"}


class SettingsWindow(GlassMixin, FluentWindow):
    def __init__(self, svc: "Service", restart: Callable[[], None], icon, quit_: Callable[[], None] | None = None):
        super().__init__()
        self._init_glass()
        self.setWindowTitle("ClaudeIn")
        self.setWindowIcon(icon)
        self.resize(1200, 800)
        self.setMinimumSize(900, 560)
        self.overview = OverviewPage(svc)
        self.apps = AppsPage(svc)
        self.settings = SettingsPage(svc, restart, quit_)
        self.addSubInterface(self.overview, FluentIcon.HOME, "Overview")
        self.addSubInterface(self.apps, FluentIcon.APPLICATION, "Apps")
        self.addSubInterface(self.settings, FluentIcon.SETTING, "Settings")
        self.navigationInterface.setExpandWidth(200)
        # the menu stays open with its names; it folds to icons only below about 700 pixels, so the page still fits
        self.navigationInterface.setMinimumExpandWidth(700)
        self.stackedWidget.currentChanged.connect(lambda _: self.refresh())

    def open(self, page: str = "overview") -> None:
        """Shows the window at a page: overview, apps, connect (Apps with Connect an app open) or settings."""
        self.switchTo(getattr(self, PAGE_OF.get(page, "overview")))
        if not self.isVisible():
            self.showNormal()
            center(self, 1200, 800)
            self.expand_menu()
        self.showNormal()
        if page == "connect":
            self.apps.show_connect()
        self.refresh()
        self.raise_()
        self.activateWindow()

    def expand_menu(self) -> None:
        """Opens the side menu with its names (the ☰ button still folds it)."""
        panel = self.navigationInterface.panel
        if panel.displayMode != NavigationDisplayMode.EXPAND and self.width() >= 700:
            panel.expand(useAni=False)

    def refresh(self) -> None:
        if self.isVisible():
            w = self.stackedWidget.currentWidget()
            if isinstance(w, Page):
                w.refresh()


def qr_payload(addresses: list[str], port: int, code: str, fingerprint: str, name: str | None = None) -> str:
    """What the pairing QR code holds, for when the apps learn to scan it. The Tailscale address comes first."""
    data = {"claudein": 1, "addresses": addresses, "port": port, "code": shown(code), "fingerprint": fingerprint}
    if name:
        data["name"] = name  # the PC's Tailscale name
    return json.dumps(data, separators=(",", ":"))


def address_text(ts: "tailscale.Tailscale", home: list[str], port: int) -> str:
    """The addresses to type, Tailscale's first: it works at home and away, so a phone needs only that one."""
    lines = [f"{a}:{port}   ← works at home and away (use this one)" for a in (ts.addresses if ts.on else [])]
    lines += [f"{a}:{port}   home only" for a in home]
    if not ts.on:
        lines.append("Tailscale isn't installed on this PC, so phones work only at home." if ts.state == "missing"
                     else "Tailscale is off, so phones work only at home. Turn it on for an address that works away.")
    return "\n".join(lines) or f"(this PC's address):{port}"


def qr_pixmap(text: str, size: int = 184) -> QPixmap:
    import qrcode

    img = qrcode.make(text, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue(), "PNG")
    return pm.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)


class PairForm(QWidget):
    """Connect an app, phone app or website: the app and device (or website), then the code to type."""

    def __init__(self, svc: "Service"):
        super().__init__()
        self.svc = svc
        self.device_id: str | None = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        self.ask = QWidget()
        a = QVBoxLayout(self.ask)
        a.setContentsMargins(0, 0, 0, 0)
        a.setSpacing(8)
        self.web = False
        self.intro = BodyLabel("")
        self.intro.setWordWrap(True)
        a.addWidget(self.intro)
        a.addWidget(StrongBodyLabel("App"))
        self.app = LineEdit()
        a.addWidget(self.app)
        self.device_title = StrongBodyLabel("Device")
        a.addWidget(self.device_title)
        self.device = LineEdit()
        a.addWidget(self.device)
        self.set_kind(False)
        make = PrimaryPushButton(FluentIcon.ADD, "Make a code")
        make.clicked.connect(self._make)
        a.addWidget(make, 0, Qt.AlignmentFlag.AlignLeft)
        outer.addWidget(self.ask)

        self.result = QWidget()
        r = QVBoxLayout(self.result)
        r.setContentsMargins(0, 0, 0, 0)
        r.setSpacing(6)
        self.for_whom = SubtitleLabel("")
        r.addWidget(self.for_whom)
        self.how = BodyLabel("In the app's pairing screen, type:")
        self.how.setWordWrap(True)
        r.addWidget(self.how)
        sides = QHBoxLayout()
        sides.setSpacing(20)
        left = QVBoxLayout()
        left.setSpacing(4)
        left.addWidget(StrongBodyLabel("Address"))
        self.address = BodyLabel("")
        self.address.setWordWrap(True)
        self.address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        left.addWidget(self.address)
        self.address_b = copy_button(lambda: self._address_value, "Copy address")
        left.addWidget(self.address_b, 0, Qt.AlignmentFlag.AlignLeft)
        self._address_value = ""
        left.addSpacing(6)
        left.addWidget(StrongBodyLabel("Code"))
        self.code = TitleLabel("")
        f = QFont("Cascadia Mono, Consolas")
        f.setPixelSize(30)
        self.code.setFont(f)
        self.code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        left.addWidget(self.code)
        left.addSpacing(6)
        self.fp_title = StrongBodyLabel("Certificate")
        left.addWidget(self.fp_title)
        self.fp = BodyLabel("")
        self.fp.setWordWrap(True)
        left.addWidget(self.fp)
        left.addStretch(1)
        sides.addLayout(left, 1)
        self.qr = QLabel()
        self.qr.setFixedSize(196, 196)
        self.qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr.setStyleSheet("background:white;border-radius:8px")
        sides.addWidget(self.qr, 0, Qt.AlignmentFlag.AlignTop)
        r.addLayout(sides)
        self.qr_note = CaptionLabel("The QR code holds the same three things, for when the apps learn to scan it.")
        r.addWidget(self.qr_note)
        r.addSpacing(6)
        self.state = SimpleCardWidget()
        sl = QHBoxLayout(self.state)
        sl.setContentsMargins(14, 10, 14, 10)
        self.state_icon = IconWidget(FluentIcon.SYNC)
        self.state_icon.setFixedSize(18, 18)
        sl.addWidget(self.state_icon)
        self.state_text = BodyLabel("")
        self.state_text.setWordWrap(True)
        sl.addWidget(self.state_text, 1)
        r.addWidget(self.state)
        done = PushButton("Done")
        done.clicked.connect(self.start)
        r.addWidget(done, 0, Qt.AlignmentFlag.AlignRight)
        self.result.hide()
        outer.addWidget(self.result)

    def start(self) -> None:
        """Back to the questions, with no code on screen."""
        self.device_id = None
        self.code.setText("")
        self.qr.clear()
        self.result.hide()
        self.ask.show()

    def set_kind(self, web: bool) -> None:
        """Phone app or website: the same window, asking for a device name or a website address."""
        self.web = web
        if web:
            self.intro.setText("Which app, on which website? The website can then use Claude from a browser on this "
                               "PC only, and only from pages of that website.")
            self.app.setText("")
            self.app.setPlaceholderText("The app's name, as the website sends it")
            self.device_title.setText("Website address")
            self.device.setText("")
            self.device.setPlaceholderText("https://example.com")
        else:
            self.intro.setText("Which app, on which device? Each pairing is one app on one device.")
            self.app.setText("")
            self.app.setPlaceholderText("The app's name, such as Signal Lab")
            self.device_title.setText("Device")
            self.device.setText("")
            self.device.setPlaceholderText("Such as Fold7")

    def _make(self) -> None:
        app_name, device = self.app.text().strip(), self.device.text().strip()
        if not app_name or not device:
            InfoBar.warning("Missing name", "Type an app name and a website address." if self.web else
                            "Type an app name and a device name.", duration=4000,
                            position=InfoBarPosition.TOP, parent=self.window())
            return
        if self.web:
            try:
                dev, code = self.svc.pair_web(app_name, device)
            except ValueError as e:
                InfoBar.warning("Can't pair this website", str(e), duration=6000, position=InfoBarPosition.TOP,
                                parent=self.window())
                return
            self.device_id = dev.id
            self.for_whom.setText(dev.label)
            self.how.setText("On the website's ClaudeIn page, in a browser on this PC, type the code. The browser "
                             "may ask once to allow access to devices on your local network: allow it.")
            self._address_value = local_address(self.svc)
            self.address.setText(self._address_value)
            self.code.setText(shown(code))
            for w in (self.fp_title, self.fp, self.qr, self.qr_note):
                w.hide()
            self.ask.hide()
            self.result.show()
            self.refresh()
            return
        for w in (self.fp_title, self.fp, self.qr, self.qr_note):
            w.show()
        self.how.setText("In the app's pairing screen, type:")
        dev, code = self.svc.pair(app_name, device)
        self.device_id = dev.id
        port = self.svc.phone_port or self.svc.settings.phone_port
        ts = tailscale.status()
        home = [a for a in lan_addresses() if not tailscale.is_tailscale(a)]
        addrs = (ts.addresses if ts.on else []) + home
        self.for_whom.setText(dev.label)
        self.address.setText(address_text(ts, home, port))
        self._address_value = f"{addrs[0]}:{port}" if addrs else ""
        self.code.setText(shown(code))
        self.fp.setText(f"The app should show a certificate ending in {tls.short_fingerprint(self.svc.folder)}.")
        self.qr.setPixmap(qr_pixmap(qr_payload(addrs, port, code, tls.fingerprint(self.svc.folder),
                                               name=ts.full_name if ts.on else None)))
        self.ask.hide()
        self.result.show()
        self.refresh()

    def refresh(self) -> None:
        if self.device_id is None:
            return
        dev = self.svc.pairings.devices.get(self.device_id)
        if dev is not None and dev.first_used:
            self.state.setStyleSheet("SimpleCardWidget{background:rgba(16,124,16,0.35);border-radius:6px}")
            self.state_icon.setIcon(FluentIcon.ACCEPT)
            self.state_text.setText(f"Paired ✓ The {'website' if dev.is_web else 'device'} has used its code. "
                                    "Press Done.")
        elif dev is None:
            self.state.setStyleSheet("")
            self.state_icon.setIcon(FluentIcon.CANCEL)
            self.state_text.setText("This code has expired or was forgotten. Pair again for a new one.")
        else:
            self.state.setStyleSheet("")
            self.state_icon.setIcon(FluentIcon.SYNC)
            self.state_text.setText(f"Waiting for the {'website' if dev.is_web else 'device'} to use the code… The "
                                    "code works once you type it, and expires if not used within 30 minutes. It is "
                                    "never shown again.")

    def hideEvent(self, e):
        # don't keep the code on screen once it is left
        self.start()
        super().hideEvent(e)
