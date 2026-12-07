"""Give scrollable forms the wheel while their value editors are closed."""

from contextlib import contextmanager

from PySide6.QtCore import QEvent, QObject
from shiboken6 import isValid
from PySide6.QtGui import QWheelEvent, QWindow
from PySide6.QtWidgets import QAbstractScrollArea, QAbstractSpinBox, QApplication, QComboBox, QScrollArea, QWidget


class _ScrollableFormWheelFilter(QObject):
    def eventFilter(self, watched, event):
        if event.type() != QEvent.Type.Wheel:
            return False
        if QApplication.activePopupWidget() is not None:
            return False

        if isinstance(watched, QWindow):
            # Native delivery may give the hovered editor focus before its
            # widget event arrives. Route from the window first in that case.
            if not event.spontaneous():
                return False
            editor = QApplication.widgetAt(event.globalPosition().toPoint())
            if editor is None or editor.window().windowHandle() is not watched:
                return False
        elif isinstance(watched, QWidget):
            editor = watched
        else:
            return False

        while editor is not None and not isinstance(editor, (QComboBox, QAbstractSpinBox)):
            if editor.isWindow():
                return False
            editor = editor.parentWidget()
        if editor is None:
            return False

        inside_scroll_area = False
        child = editor
        while child is not None and not child.isWindow():
            parent = child.parentWidget()
            if isinstance(parent, QAbstractScrollArea) and child is parent.viewport():
                inside_scroll_area = True
                if self._scroll(parent, child, event):
                    break
            child = parent

        # Even at the outermost boundary, the wheel must never edit the value.
        if inside_scroll_area:
            event.accept()
        return inside_scroll_area

    @staticmethod
    def _scroll(area: QAbstractScrollArea, viewport: QWidget, event: QWheelEvent) -> bool:
        pixels = event.pixelDelta()
        if event.angleDelta().isNull() and not pixels.isNull() and isinstance(area, QScrollArea):
            # Qt's standard scrollbar uses angle deltas. A QScrollArea's bars
            # measure pixels, so a pixel-only gesture can scroll it directly.
            horizontal = abs(pixels.x()) > abs(pixels.y())
            bar = area.horizontalScrollBar() if horizontal else area.verticalScrollBar()
            delta = pixels.x() if horizontal else pixels.y()
            if horizontal and area.isRightToLeft():
                delta = -delta
            before = bar.value()
            bar.setValue(before - delta)
            return bar.value() != before

        forwarded = QWheelEvent(
            viewport.mapFromGlobal(event.globalPosition()), event.globalPosition(),
            pixels, event.angleDelta(), event.buttons(), event.modifiers(),
            event.phase(), event.inverted(), event.source(), event.pointingDevice(),
        )
        forwarded.setTimestamp(event.timestamp())
        forwarded.ignore()
        QApplication.sendEvent(viewport, forwarded)
        return forwarded.isAccepted()


def install_scrollable_form_wheel_filter(app: QApplication) -> None:
    """Install once, with the filter owned by the desktop application."""
    if getattr(app, "_scrollable_form_wheel_filter", None) is not None:
        return
    wheel_filter = _ScrollableFormWheelFilter(app)
    app.installEventFilter(wheel_filter)
    app._scrollable_form_wheel_filter = wheel_filter


@contextmanager
def stylesheet_wheel_filter_pause(app):
    """Avoid wheel-filter fanout during synchronous Qt stylesheet repolishing.

    This scope must contain only Qt's setStyleSheet call, never event processing.
    Native operator input stays queued until the filter is restored. Application
    Quit continues through ShutdownAwareApplication.event, independently.
    """
    wheel_filter = getattr(app, '_scrollable_form_wheel_filter', None)
    pause = callable(getattr(app, 'set_shutdown_owner', None)) and wheel_filter is not None and isValid(wheel_filter)
    depth = int(getattr(app, '_commsplan_stylesheet_wheel_pause_depth', 0))
    if pause:
        if depth == 0:
            app.removeEventFilter(wheel_filter)
        app._commsplan_stylesheet_wheel_pause_depth = depth + 1
    try:
        yield
    finally:
        if pause and isValid(app) and isValid(wheel_filter):
            app._commsplan_stylesheet_wheel_pause_depth = depth
            if depth == 0:
                app.installEventFilter(wheel_filter)
