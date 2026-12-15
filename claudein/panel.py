"""The ClaudeIn panel: frosted glass above the clock, opened by a left-click on the tray icon (plan 4.6)."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QEvent, QRect, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout
from qfluentwidgets import (CaptionLabel, FluentIcon, HorizontalSeparator, PrimaryPushButton, ProgressBar, PushButton,
                            StrongBodyLabel, TransparentPushButton)
from qframelesswindow import AcrylicWindow

from .windows import (copy_button, claude_line, glass_allowed, local_address, paint_plan_bar, plan_text, solid,
                      status_line, tint)

if TYPE_CHECKING:
    from .service import Service

WIDTH = 460  # wide enough for the three buttons' names in full

DOT = {"normal": "#6ccb5f", "working": "#4cc2ff", "paused": "#ffb44c", "problem": "#ff99a4"}


class Panel(AcrylicWindow):
    """Status, the plan, three quick buttons (Pause, Copy address, Connect app) and links to the three pages."""

    def __init__(self, svc: "Service", icon: QIcon, open_settings: Callable[[str], None],
                 open_pairing: Callable[[], None]):
        super().__init__()
        self.svc = svc
        self.hidden_at = 0.0
        self.titleBar.hide()
        self.setResizeEnabled(False)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setFixedWidth(WIDTH)

        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 12)
        v.setSpacing(10)

        top = QHBoxLayout()
        pic = QLabel()
        pic.setPixmap(icon.pixmap(32, 32))
        top.addWidget(pic)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(StrongBodyLabel("ClaudeIn"))
        self.status = CaptionLabel("")
        names.addWidget(self.status)
        top.addLayout(names, 1)
        self.dot = QLabel()
        self.dot.setFixedSize(10, 10)
        top.addWidget(self.dot)
        v.addLayout(top)

        plan_head = QHBoxLayout()
        plan_head.addWidget(CaptionLabel("Plan · 5-hour window"))
        plan_head.addStretch(1)
        self.pct = StrongBodyLabel("")
        plan_head.addWidget(self.pct)
        v.addLayout(plan_head)
        self.bar = ProgressBar()
        v.addWidget(self.bar)
        self.plan = CaptionLabel("")
        self.plan.setWordWrap(True)
        v.addWidget(self.plan)
        self.claude = CaptionLabel("")
        self.claude.setWordWrap(True)
        v.addWidget(self.claude)
        self.problem = CaptionLabel("")
        self.problem.setWordWrap(True)
        self.problem.setTextColor("#c42b1c", "#ff99a4")
        v.addWidget(self.problem)
        self.setup_b = PrimaryPushButton(FluentIcon.PEOPLE, "Sign in with Claude")
        self.setup_b.clicked.connect(lambda: self._setup(open_settings))
        v.addWidget(self.setup_b)

        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        self.pause_b = PushButton(FluentIcon.PAUSE, "Pause")
        self.pause_b.clicked.connect(lambda: self.svc.scheduler.set_paused(not self.svc.settings.paused))
        self.copy_b = copy_button(lambda: local_address(self.svc), "Copy address")
        self.connect_b = PushButton(FluentIcon.ADD, "Connect app")
        self.connect_b.clicked.connect(lambda: (self.hide(), open_pairing()))
        for b in (self.pause_b, self.copy_b, self.connect_b):
            b.setMinimumHeight(44)
            tiles.addWidget(b, 1)
        v.addLayout(tiles)

        v.addWidget(HorizontalSeparator())
        bottom = QHBoxLayout()
        self.links: dict[str, TransparentPushButton] = {}
        for page, text in (("overview", "Overview"), ("apps", "Apps"), ("settings", "Settings")):
            b = TransparentPushButton(text)
            b.clicked.connect(lambda _=False, p=page: (self.hide(), open_settings(p)))
            bottom.addWidget(b)
            self.links[page] = b
        bottom.addStretch(1)
        v.addLayout(bottom)

    def _setup(self, open_settings: Callable[[str], None]) -> None:
        """Signed out: start the browser sign-in and show its progress. Anything else wrong: show Settings."""
        c = self.svc.claude
        self.hide()
        open_settings("settings")
        if c.state == "ok" and c.signed_in is not True and c.login.state != "waiting":
            asyncio.ensure_future(self.svc.sign_in())

    def refresh(self) -> None:
        from .tray import state_of

        st = self.svc.status()
        self.status.setText(status_line(st) if not st["problems"] else
                            ("Paused" if st["paused"] else "Running") + " · problem")
        self.dot.setStyleSheet(f"background:{DOT[state_of(st)]};border-radius:5px")
        self.pause_b.setText("Resume" if st["paused"] else "Pause")
        self.pause_b.setIcon(FluentIcon.PLAY if st["paused"] else FluentIcon.PAUSE)
        pct, words = plan_text(st["plan"])
        paint_plan_bar(self.bar, pct)
        self.pct.setText(f"{pct}%" if st["plan"] else "")
        self.plan.setText(words)
        self.claude.setText(claude_line(st))
        self.problem.setText("\n".join(st["problems"]))
        self.problem.setVisible(bool(st["problems"]))
        c = st["claude"]
        self.setup_b.setVisible(c["needs_setup"] and c["state"] != "checking")
        self.setup_b.setText("Sign in with Claude" if c["state"] == "ok" else "Set up Claude…")
        self.adjustSize()

    def toggle(self, tray_rect: QRect) -> None:
        if self.isVisible():
            self.hide()
            return
        if time.monotonic() - self.hidden_at < 0.3:
            return  # this click is the one that just closed it
        self.refresh()
        self.adjustSize()
        self._place(tray_rect)
        self.show()
        self._glass()
        self.raise_()
        self.activateWindow()

    def _place(self, tray_rect: QRect) -> None:
        screen = QGuiApplication.screenAt(tray_rect.center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        w, h = self.width(), self.sizeHint().height()
        x = min(max(tray_rect.center().x() - w // 2, avail.left() + 12), avail.right() - w - 12)
        if tray_rect.isValid() and tray_rect.center().y() < avail.center().y():
            y = avail.top() + 12  # taskbar at the top
        else:
            y = avail.bottom() - h - 12
        if not tray_rect.isValid():
            x = avail.right() - w - 12
        self.move(x, y)

    def _glass(self) -> None:
        if glass_allowed():
            self.windowEffect.setAcrylicEffect(self.winId(), tint())
            self.setStyleSheet("Panel{background:transparent}")
        else:
            self.windowEffect.removeBackgroundEffect(self.winId())
            c = solid()
            self.setStyleSheet(f"Panel{{background:rgb({c.red()},{c.green()},{c.blue()})}}")

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.Type.ActivationChange and not self.isActiveWindow() and self.isVisible():
            QTimer.singleShot(0, self._hide_if_inactive)

    def _hide_if_inactive(self) -> None:
        if not self.isActiveWindow():
            self.hide()
            self.hidden_at = time.monotonic()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)
