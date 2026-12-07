from __future__ import annotations

from html import escape
from typing import Optional

from PySide6.QtCore import QEventLoop, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QSplashScreen, QSizePolicy, QVBoxLayout, QWidget

from freqinout.core.product_identity import DISPLAY_NAME
from freqinout.gui.theme import active_app_theme, label_style


class _StartupSurface(QSplashScreen):
    def mousePressEvent(self, event) -> None:
        # QSplashScreen otherwise dismisses itself on any background click.
        # Child link labels handle their own activation.
        event.accept()


class StartupSplash:
    """Small, early startup status surface for slow first-window builds."""

    DEDICATION = (
        "Dedicated to my dad (SK), a U.S. Navy radioman who learned "
        "HF digital Tri-Mode at age 86."
    )
    PROJECT_URL = "https://commsplan.app"
    PROJECT_LABEL = "https://CommsPlan.app"
    PLANNED_HEADING = "Planned for future releases"
    PLANNED_FEATURES = (
        "Additional ARQ modem support, including Mercury",
        "Station access from a mobile app",
    )
    SUPPORT_MESSAGE = "Support development"
    SUPPORT_URL = "https://buymeacoffee.com/n1mag"
    SUPPORT_LABEL = "BuyMeACoffee.com/n1mag"
    DEFAULT_MESSAGE = "Preparing your station workspace…"

    def __init__(self, app: QApplication, *, version: str = "") -> None:
        self._app = app
        self._theme = active_app_theme()
        self._splash = _StartupSurface(self._build_pixmap(version))
        self._splash.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self._splash.setWindowFlag(Qt.FramelessWindowHint, True)
        self._splash.setAccessibleName(f"Starting {DISPLAY_NAME}")
        self._splash.setAccessibleDescription(
            f"{self.DEDICATION} Learn more at {self.PROJECT_LABEL}. "
            f"{self.PLANNED_HEADING}: {'; '.join(self.PLANNED_FEATURES)}. "
            f"{self.SUPPORT_MESSAGE} at {self.SUPPORT_LABEL}."
        )
        self._last_message = ""
        self._finish_widget = None
        self._finish_timer = QTimer(self._splash)
        self._finish_timer.setSingleShot(True)
        self._finish_timer.timeout.connect(self._finish_when_ready)
        self._content = QWidget(self._splash)
        layout = QVBoxLayout(self._content)
        scale = self._splash.width() / 540.0
        layout.setContentsMargins(round(28 * scale), round(24 * scale),
                                  round(28 * scale), round(24 * scale))
        layout.setSpacing(round(6 * scale))
        layout.setAlignment(Qt.AlignTop)

        def text_group(spacing: int) -> QVBoxLayout:
            group = QVBoxLayout()
            group.setContentsMargins(0, 0, 0, 0)
            group.setSpacing(round(spacing * scale))
            layout.addLayout(group)
            return group

        def text_label(text: str, *, muted: bool = False, target_layout=None) -> QLabel:
            label = QLabel(text, self._content)
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            label.setStyleSheet(label_style("muted" if muted else "text", self._theme))
            (layout if target_layout is None else target_layout).addWidget(label)
            return label

        title_layout = text_group(0)
        self._title_label = text_label(DISPLAY_NAME, target_layout=title_layout)
        title_font = QFont(app.font())
        title_font.setPointSizeF(max(9.0, app.font().pointSizeF()) * 2.4)
        self._title_label.setFont(title_font)
        self._title_label.setStyleSheet(label_style("text", self._theme, weight=700))
        self._version_label = text_label(f"Version {version}" if version else "", muted=True,
                                         target_layout=title_layout)
        self._version_label.setVisible(bool(version))
        layout.addSpacing(round(4 * scale))
        self._dedication_label = text_label(self.DEDICATION)
        dedication_font = QFont(app.font())
        dedication_font.setItalic(True)
        self._dedication_label.setFont(dedication_font)
        layout.addSpacing(round(6 * scale))
        planned_layout = text_group(2)
        self._planned_heading = text_label(self.PLANNED_HEADING, target_layout=planned_layout)
        self._planned_heading.setStyleSheet(label_style("text", self._theme, weight=600))
        self._planned_features = text_label("\n".join(self.PLANNED_FEATURES), target_layout=planned_layout)
        layout.addSpacing(round(6 * scale))

        def link_label(prefix: str, title: str, url: str, *, target_layout=None) -> QLabel:
            label = text_label("", muted=True, target_layout=target_layout)
            label.setTextFormat(Qt.RichText)
            label.setText(
                f'{escape(prefix)}<a href="{escape(url, quote=True)}" '
                f'style="color:{self._theme["info"]};font-weight:400;">{escape(title)}</a>'
            )
            label.setTextInteractionFlags(Qt.TextBrowserInteraction)
            label.setFocusPolicy(Qt.StrongFocus)
            label.setOpenExternalLinks(False)
            label.setAccessibleName(f"{self.SUPPORT_MESSAGE}: {title}")
            label.linkActivated.connect(self._open_link)
            return label

        support_layout = text_group(3)
        self._project_label = text_label(f"Learn more at {self.PROJECT_LABEL}", muted=True,
                                         target_layout=support_layout)
        self._support_link = link_label(f"{self.SUPPORT_MESSAGE} · ", self.SUPPORT_LABEL,
                                        self.SUPPORT_URL, target_layout=support_layout)
        layout.addSpacing(round(10 * scale))
        self._status_label = text_label(self.DEFAULT_MESSAGE, muted=True)
        self._status_label.setAccessibleName("Startup progress")
        self._fit_content()

    def _fit_content(self) -> None:
        layout = self._content.layout()
        height = max(self._splash.height(), layout.totalHeightForWidth(self._splash.width()))
        if height > self._splash.height():
            background = QPixmap(self._splash.width(), height)
            background.fill(QColor(self._theme["surface"]))
            self._splash.setPixmap(background)
        self._content.setGeometry(self._splash.rect())
        layout.activate()

    @staticmethod
    def _build_pixmap(version: str) -> QPixmap:
        app = QApplication.instance()
        base_font = QFont(app.font()) if app is not None else QFont()
        base_size = max(9.0, float(base_font.pointSizeF() or 9.0))
        scale = max(1.0, base_size / 10.0)
        # The wrapped layout determines height; do not spread spare height
        # among text rows. _fit_content still grows for large fonts/statuses.
        pixmap = QPixmap(round(540 * scale), 1)
        pixmap.fill(QColor(active_app_theme()["surface"]))
        return pixmap

    def _open_link(self, url: str) -> None:
        if self._splash.isVisible() and url == self.SUPPORT_URL:
            QDesktopServices.openUrl(QUrl(url))

    def show(self, message: str = DEFAULT_MESSAGE) -> None:
        # Complete the first frame before mapping the native surface.
        self.update_status_without_event_pump(message)
        self._splash.show()
        self._process_events()

    def update_status(self, message: str) -> None:
        self.update_status_without_event_pump(message)
        self._process_events()

    def update_status_without_event_pump(self, message: str) -> None:
        """Repaint without dispatching deferred jobs during construction."""
        text = str(message or "").strip() or self.DEFAULT_MESSAGE
        self._last_message = text
        self._status_label.setText(text)
        self._fit_content()
        self._splash.repaint()

    def finish(self, widget: Optional[QWidget]) -> None:
        # Hand off only to the ordinary event loop, after main() has completed
        # startup setup. Never pump unrelated input reentrantly from here.
        self._finish_widget = widget
        self._finish_timer.start(0)

    def _finish_when_ready(self) -> None:
        widget, self._finish_widget = self._finish_widget, None
        if not self._splash.isVisible():
            return
        try:
            if widget is not None:
                self._splash.finish(widget)
            else:
                self._splash.close()
        except RuntimeError:  # The target may have closed during the handoff.
            self._splash.close()

    def close(self) -> None:
        self._finish_timer.stop()
        self._finish_widget = None
        self._splash.close()
        self._process_events()

    def _process_events(self) -> None:
        self._app.processEvents(QEventLoop.ExcludeUserInputEvents)
