from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from app.paths import app_icon_path
from app.ui.theme import PALETTE
from app.ui.ui_i18n import t


def _default_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(QColor(PALETTE["accent"]))
    painter = QPainter(pix)
    painter.setPen(QColor(PALETTE["white"]))
    font = QFont("Segoe UI", 18)
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, "VK")
    painter.end()
    return QIcon(pix)


class TrayController:
    def __init__(self, window: QWidget, app, *, on_play_pause, on_next, on_prev):
        self.window = window
        self.app = app
        self.tray = QSystemTrayIcon(window)
        icon = window.windowIcon()
        if icon.isNull() and self.app is not None:
            icon = self.app.windowIcon()
        if icon.isNull():
            tray_icon_path = app_icon_path()
            if tray_icon_path is not None:
                icon = QIcon(str(tray_icon_path))
        if icon.isNull():
            icon = QIcon.fromTheme("audio-x-generic")
        if icon.isNull():
            icon = _default_icon()
        self.tray.setIcon(icon)
        self.tray.setToolTip(t("tray.tooltip"))

        menu = QMenu(window)
        self.action_show = QAction(t("tray.show"), menu)
        self.action_play_pause = QAction(t("tray.play_pause"), menu)
        self.action_prev = QAction(t("tray.prev"), menu)
        self.action_next = QAction(t("tray.next"), menu)
        self.action_quit = QAction(t("tray.quit"), menu)

        menu.addAction(self.action_show)
        menu.addSeparator()
        menu.addAction(self.action_prev)
        menu.addAction(self.action_play_pause)
        menu.addAction(self.action_next)
        menu.addSeparator()
        menu.addAction(self.action_quit)
        self.tray.setContextMenu(menu)

        self.action_show.triggered.connect(self.show_window)
        self.action_play_pause.triggered.connect(on_play_pause)
        self.action_next.triggered.connect(on_next)
        self.action_prev.triggered.connect(on_prev)
        self.action_quit.triggered.connect(self.quit_app)
        self.tray.activated.connect(self._on_activated)

    def refresh_language(self) -> None:
        self.tray.setToolTip(t("tray.tooltip"))
        self.action_show.setText(t("tray.show"))
        self.action_play_pause.setText(t("tray.play_pause"))
        self.action_prev.setText(t("tray.prev"))
        self.action_next.setText(t("tray.next"))
        self.action_quit.setText(t("tray.quit"))

    def available(self) -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    def show(self) -> None:
        self.tray.show()
        # Some Windows setups need explicit visibility.
        self.tray.setVisible(True)

    def show_window(self) -> None:
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def quit_app(self) -> None:
        self.app.setProperty("really_quit", True)
        self.app.quit()

    def _on_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.window.isVisible():
                self.window.hide()
            else:
                self.show_window()
