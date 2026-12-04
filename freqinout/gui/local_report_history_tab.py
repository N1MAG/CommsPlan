from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, Signal, QEvent, QObject, QThread, Slot, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QBoxLayout,
)

from freqinout.core.local_ops_store import delete_local_reports, list_local_reports
from freqinout.core.logger import log
from freqinout.core.message_intelligence import TOPIC_TAXONOMY
from freqinout.core.settings_manager import SettingsManager
from freqinout.gui.theme import (
    button_style,
    resolve_theme,
    button_height_for_font,
    contrast_text_for_background,
    control_height_for_font,
    horizontal_layout_breakpoint,
    label_style,
)


_ACTIVE_DETAIL_THREADS = set()


class _ReportDetailWorker(QObject):
    finished = Signal(int, object, str)

    def __init__(self, report_id, generation, db_path):
        super().__init__()
        self.report_id, self.generation, self.db_path = report_id, generation, db_path

    @Slot()
    def run(self):
        try:
            from freqinout.core.local_ops_store import get_local_report
            row = get_local_report(self.report_id, db_path=self.db_path)
            self.finished.emit(self.generation, row, '')
        except Exception as exc:
            self.finished.emit(self.generation, None, str(exc))


class LocalReportHistoryTab(QWidget):
    """
    Local report history for voice/local-network observations.

    This intentionally stays separate from HF Operator History. HF history is a
    callsign/activity model; this view is a local field-report review surface.
    """

    local_reports_map_requested = Signal()
    return_to_inbox_requested = Signal()

    COL_STATUS = 0
    COL_AGE = 1
    COL_FROM = 2
    COL_SOURCE = 3
    COL_REPORT = 4
    COL_LOCATION = 5

    def __init__(self, parent=None, *, defer_initial_load=False):
        super().__init__(parent)
        self.settings = SettingsManager()
        self._detail_generation = 0
        self._detail_workers = set()
        self._rows: List[Dict[str, Any]] = []
        self._history_deferred = bool(defer_initial_load)
        self._row_by_id: Dict[int, Dict[str, Any]] = {}
        self._build_ui()
        if not self._history_deferred:
            self.refresh_reports()
        self.apply_theme()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        self.exact_report_view = QWidget()
        exact_layout = QVBoxLayout(self.exact_report_view)
        self.back_to_inbox_button = QPushButton("Back to Inbox")
        self.back_to_inbox_button.clicked.connect(self._return_to_inbox)
        exact_layout.addWidget(self.back_to_inbox_button)
        self.exact_report_title = QLabel("Local report")
        exact_layout.addWidget(self.exact_report_title)
        self.exact_report_text = QTextEdit()
        self.exact_report_text.setReadOnly(True)
        exact_layout.addWidget(self.exact_report_text, 1)
        self.exact_report_view.hide()
        outer.addWidget(self.exact_report_view)
        self.history_view = QWidget()
        outer.addWidget(self.history_view, 1)
        layout = QVBoxLayout(self.history_view)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        self.title_label = QLabel("Local Report History")
        header.addWidget(self.title_label)
        header.addStretch()
        self.refresh_btn = QPushButton("Refresh")
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)

        filter_row = QHBoxLayout()
        self.filter_row = filter_row
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search reports: callsign, topic, subject, location, keyword...")
        self.search_edit.setToolTip("Search local reports by callsign, operator name, subject, body text, city/county/state, or grid.")
        filter_row.addWidget(self.search_edit, stretch=1)
        self.callsign_edit = QLineEdit()
        self.callsign_edit.setPlaceholderText("Callsign")
        filter_row.addWidget(self.callsign_edit)
        self.topic_combo = QComboBox()
        self.topic_combo.addItem("All Topics", "")
        for topic in TOPIC_TAXONOMY:
            self.topic_combo.addItem(topic, topic)
        filter_row.addWidget(self.topic_combo)
        self.status_combo = QComboBox()
        self.status_combo.addItem("All Status", "")
        for status in ("INFO", "WATCH", "PRIORITY", "EMERGENCY"):
            self.status_combo.addItem(status, status)
        filter_row.addWidget(self.status_combo)
        self.clear_filters_btn = QPushButton("Clear Filters")
        filter_row.addWidget(self.clear_filters_btn)
        layout.addLayout(filter_row)

        summary_row = QHBoxLayout()
        self.summary_total_label = QLabel("Reports: 0")
        self.summary_priority_label = QLabel("Priority/Emergency: 0")
        self.summary_newest_label = QLabel("Newest: --")
        self.summary_filters_label = QLabel("Filters: none")
        self.summary_filters_label.setWordWrap(True)
        summary_row.addWidget(self.summary_total_label)
        summary_row.addWidget(self.summary_priority_label)
        summary_row.addWidget(self.summary_newest_label)
        summary_row.addWidget(self.summary_filters_label, stretch=1)
        layout.addLayout(summary_row)

        actions_row = QHBoxLayout()
        self.actions_row = actions_row
        self.view_local_map_btn = QPushButton("View Local Reports Map")
        self.copy_selected_btn = QPushButton("Copy Selected")
        self.copy_filtered_btn = QPushButton("Copy Filtered Summary")
        self.delete_selected_btn = QPushButton("Delete Selected")
        self.copy_status_label = QLabel("")
        self.copy_status_label.setWordWrap(True)
        actions_row.addWidget(self.view_local_map_btn)
        actions_row.addWidget(self.copy_selected_btn)
        actions_row.addWidget(self.copy_filtered_btn)
        actions_row.addWidget(self.delete_selected_btn)
        actions_row.addWidget(self.copy_status_label, stretch=1)
        layout.addLayout(actions_row)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Status", "Age", "From", "Source", "Report", "Location"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSortingEnabled(True)
        hv = self.table.horizontalHeader()
        hv.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(self.COL_AGE, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(self.COL_FROM, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(self.COL_SOURCE, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(self.COL_REPORT, QHeaderView.Stretch)
        hv.setSectionResizeMode(self.COL_LOCATION, QHeaderView.ResizeToContents)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        layout.addWidget(self.table, stretch=2)

        self.detail_title = QLabel("Select a report")
        layout.addWidget(self.detail_title)
        self.detail_text = QTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setMinimumHeight(
            max(
                control_height_for_font(self.detail_text, vertical_padding=18, floor=48) * 2,
                self.detail_text.fontMetrics().lineSpacing() * 3 + 18,
            )
        )
        layout.addWidget(self.detail_text, stretch=1)

        self._apply_responsive_layout()

        self.refresh_btn.clicked.connect(self.refresh_reports)
        self.view_local_map_btn.clicked.connect(self.local_reports_map_requested)
        self.clear_filters_btn.clicked.connect(self._clear_filters)
        self.copy_selected_btn.clicked.connect(self._copy_selected_report)
        self.copy_filtered_btn.clicked.connect(self._copy_filtered_summary)
        self.delete_selected_btn.clicked.connect(self._delete_selected_reports)
        self.search_edit.textChanged.connect(self.refresh_reports)
        self.callsign_edit.textChanged.connect(self.refresh_reports)
        self.topic_combo.currentIndexChanged.connect(self.refresh_reports)
        self.status_combo.currentIndexChanged.connect(self.refresh_reports)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)

    def apply_theme(self) -> None:
        theme = resolve_theme(self.settings)
        self.title_label.setStyleSheet(label_style("text", theme, weight=700))
        self.refresh_btn.setStyleSheet(button_style("primary", theme))
        self.view_local_map_btn.setStyleSheet(button_style("secondary", theme))
        self.clear_filters_btn.setStyleSheet(button_style("muted", theme))
        for button in (
            self.refresh_btn,
            self.view_local_map_btn,
            self.clear_filters_btn,
            self.copy_selected_btn,
            self.copy_filtered_btn,
            self.delete_selected_btn,
        ):
            button.setMinimumHeight(button_height_for_font(button))
        for control in (
            self.search_edit,
            self.callsign_edit,
            self.topic_combo,
            self.status_combo,
        ):
            control.setMinimumHeight(control_height_for_font(control))
        self.detail_text.setMinimumHeight(
            max(
                control_height_for_font(self.detail_text, vertical_padding=18, floor=48) * 2,
                self.detail_text.fontMetrics().lineSpacing() * 3 + 18,
            )
        )
        self.table.verticalHeader().setDefaultSectionSize(
            max(1, self.table.fontMetrics().lineSpacing() + 10)
        )
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.COL_STATUS)
            if item is None:
                continue
            key = item.text().strip().upper()
            background = {
                "EMERGENCY": theme["danger"],
                "PRIORITY": theme["warning"],
                "WATCH": theme["info"],
            }.get(key)
            if background:
                item.setBackground(QColor(background))
                item.setForeground(QColor(contrast_text_for_background(background, theme)))
        self._apply_responsive_layout()
        self._update_copy_actions()

    def _apply_responsive_layout(self) -> None:
        """Reflow control bands only; table/detail retain their own bounded scrollbars."""
        compact = self.width() > 0 and self.width() < max(
            horizontal_layout_breakpoint(self.filter_row, reserve_controls=1),
            horizontal_layout_breakpoint(self.actions_row, reserve_controls=1),
        )
        direction = QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight
        self.filter_row.setDirection(direction)
        self.actions_row.setDirection(direction)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def showEvent(self, event):
        super().showEvent(event)
        if self._history_deferred:
            QTimer.singleShot(0, self._load_deferred_history)

    def _load_deferred_history(self):
        if self._history_deferred and self.isVisible() and self.history_view.isVisible():
            self._history_deferred = False
            self.refresh_reports()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.FontChange:
            self.apply_theme()

    def on_settings_saved(self) -> None:
        try:
            self.settings.reload()
        except Exception:
            pass
        self.apply_theme()

    def open_report(self, report_id: int) -> None:
        """Open one exact source identity in a read-only worker-backed view."""
        try:
            identity = int(report_id)
        except (TypeError, ValueError):
            identity = 0
        self._detail_generation += 1
        generation = self._detail_generation
        self.history_view.hide()
        self.exact_report_view.show()
        self.exact_report_title.setText("Loading local report…")
        self.exact_report_text.clear()
        if identity <= 0:
            self.exact_report_title.setText("Local report unavailable")
            self.exact_report_text.setPlainText("The report identity is invalid.")
            return
        from freqinout.core import local_ops_store
        db_path = str(local_ops_store._db_path())
        thread = QThread()
        worker = _ReportDetailWorker(identity, generation, db_path)
        pair = (thread, worker)
        self._detail_workers.add(pair)
        _ACTIVE_DETAIL_THREADS.add(pair)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._exact_report_loaded)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(lambda: self._detail_workers.discard(pair))
        thread.finished.connect(lambda: _ACTIVE_DETAIL_THREADS.discard(pair))
        thread.finished.connect(thread.deleteLater)
        thread.start()

    def _exact_report_loaded(self, generation, row, error):
        if generation != self._detail_generation:
            return
        if error or not isinstance(row, dict):
            self.exact_report_title.setText("Local report unavailable")
            self.exact_report_text.setPlainText("The report could not be loaded. " + str(error))
            return
        self.exact_report_title.setText(str(row.get("subject") or "Local report"))
        self.exact_report_text.setPlainText(self._format_report_detail(row))

    def _return_to_inbox(self):
        self._detail_generation += 1
        self.exact_report_view.hide()
        self.history_view.show()
        self.return_to_inbox_requested.emit()

    def show_callsign(self, callsign: str) -> None:
        self.callsign_edit.setText(str(callsign or "").strip().upper())
        self.refresh_reports()

    def show_context(self, *, callsign: str = "", topic: str = "", query: str = "") -> None:
        self.callsign_edit.setText(str(callsign or "").strip().upper())
        self.search_edit.setText(str(query or "").strip())
        topic_key = str(topic or "").strip().lower()
        if topic_key:
            for idx in range(self.topic_combo.count()):
                data = str(self.topic_combo.itemData(idx) or "").strip().lower()
                text = str(self.topic_combo.itemText(idx) or "").strip().lower()
                if topic_key in {data, text}:
                    self.topic_combo.setCurrentIndex(idx)
                    break
        self.refresh_reports()

    def refresh_reports(self, *_args) -> None:
        try:
            rows = list_local_reports(
                limit=500,
                callsign=self.callsign_edit.text().strip(),
                topic=str(self.topic_combo.currentData() or ""),
                status=str(self.status_combo.currentData() or ""),
                query=self.search_edit.text().strip(),
            )
        except Exception as e:
            log.error("LocalReportHistoryTab: failed to load local reports: %s", e)
            rows = []
        self._rows = rows
        self._row_by_id = {int(row.get("id", 0) or 0): row for row in rows if int(row.get("id", 0) or 0) > 0}
        self._update_summary(rows)
        self._populate_table(rows)

    def _clear_filters(self) -> None:
        self.search_edit.clear()
        self.callsign_edit.clear()
        self.topic_combo.setCurrentIndex(0)
        self.status_combo.setCurrentIndex(0)
        self.refresh_reports()

    def _populate_table(self, rows: List[Dict[str, Any]]) -> None:
        sorting_enabled = self.table.isSortingEnabled()
        theme = resolve_theme(self.settings)
        self.table.setSortingEnabled(False)
        try:
            self.table.setRowCount(0)
            for row in rows:
                report_id = int(row.get("id", 0) or 0)
                r = self.table.rowCount()
                self.table.insertRow(r)
                values = [
                    str(row.get("status", "")),
                    self._age_text(str(row.get("created_utc", ""))),
                    str(row.get("callsign", "")),
                    self._source_text(row),
                    self._report_table_text(row),
                    self._location_text(row),
                ]
                for c, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if c == self.COL_STATUS:
                        item.setData(Qt.UserRole, report_id)
                        background = {
                            "EMERGENCY": theme["danger"],
                            "PRIORITY": theme["warning"],
                            "WATCH": theme["info"],
                        }.get(value.strip().upper())
                        if background:
                            item.setBackground(QColor(background))
                            item.setForeground(
                                QColor(contrast_text_for_background(background, theme))
                            )
                    item.setToolTip(value)
                    self.table.setItem(r, c, item)
            if self.table.rowCount() > 0:
                self.table.selectRow(0)
            else:
                self.detail_title.setText("No local reports")
                self.detail_text.clear()
            self._update_copy_actions()
        finally:
            self.table.setSortingEnabled(sorting_enabled)

    def _selected_report(self) -> Optional[Dict[str, Any]]:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        item = self.table.item(rows[0].row(), self.COL_STATUS)
        report_id = int(item.data(Qt.UserRole) or 0) if item is not None else 0
        return self._row_by_id.get(report_id)

    def _update_summary(self, rows: List[Dict[str, Any]]) -> None:
        total = len(rows)
        priority_count = sum(
            1
            for row in rows
            if str(row.get("status", "")).strip().upper() in {"PRIORITY", "EMERGENCY"}
        )
        newest = self._age_text(str(rows[0].get("created_utc", ""))) if rows else "--"
        filters = self._active_filter_text()
        self.summary_total_label.setText(f"Reports: {total}")
        self.summary_priority_label.setText(f"Priority/Emergency: {priority_count}")
        self.summary_newest_label.setText(f"Newest: {newest}")
        self.summary_filters_label.setText(f"Filters: {filters}")

    def _active_filter_text(self) -> str:
        filters: List[str] = []
        query = self.search_edit.text().strip()
        callsign = self.callsign_edit.text().strip().upper()
        topic = str(self.topic_combo.currentData() or "").strip()
        status = str(self.status_combo.currentData() or "").strip()
        if query:
            filters.append(f"search {query}")
        if callsign:
            filters.append(f"from {callsign}")
        if topic:
            filters.append(f"topic {topic}")
        if status:
            filters.append(f"status {status}")
        return ", ".join(filters) if filters else "none"

    def _on_selection_changed(self) -> None:
        row = self._selected_report()
        if not row:
            self.detail_title.setText("Select a report")
            self.detail_text.clear()
            self._update_copy_actions()
            return
        title = str(row.get("subject", "")).strip() or self._body_preview(row)
        self.detail_title.setText(
            f"{row.get('status', 'INFO')} | {row.get('callsign', '')} | {title or 'Local report'}"
        )
        self.detail_text.setPlainText(self._format_report_detail(row))
        self._update_copy_actions()

    def _update_copy_actions(self) -> None:
        theme = resolve_theme(self.settings)
        has_selected = self._selected_report() is not None
        has_rows = bool(self._rows)
        self.copy_selected_btn.setEnabled(has_selected)
        self.copy_filtered_btn.setEnabled(has_rows)
        self.delete_selected_btn.setEnabled(has_selected)
        self.copy_selected_btn.setStyleSheet(button_style("primary" if has_selected else "muted", theme))
        self.copy_filtered_btn.setStyleSheet(button_style("primary" if has_rows else "muted", theme))
        self.delete_selected_btn.setStyleSheet(button_style("eligible_danger" if has_selected else "muted", theme))

    def _selected_report_ids(self) -> List[int]:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        ids: List[int] = []
        for model_index in rows:
            item = self.table.item(model_index.row(), self.COL_STATUS)
            report_id = int(item.data(Qt.UserRole) or 0) if item is not None else 0
            if report_id > 0:
                ids.append(report_id)
        return ids

    def _copy_to_clipboard(self, text: str, status: str) -> None:
        QApplication.clipboard().setText(text)
        self.copy_status_label.setText(status)

    def _copy_selected_report(self) -> None:
        row = self._selected_report()
        if not row:
            self.copy_status_label.setText("Select a report to copy.")
            return
        self._copy_to_clipboard(
            f"Local Report\n{self._format_report_detail(row)}",
            "Copied selected report.",
        )

    def _copy_filtered_summary(self) -> None:
        if not self._rows:
            self.copy_status_label.setText("No reports to copy.")
            return
        priority_count = sum(
            1
            for row in self._rows
            if str(row.get("status", "")).strip().upper() in {"PRIORITY", "EMERGENCY"}
        )
        lines = [
            "Local Reports Summary",
            f"Reports: {len(self._rows)}",
            f"Priority/Emergency: {priority_count}",
            f"Filters: {self._active_filter_text()}",
            "",
        ]
        lines.extend(self._format_report_summary_line(row) for row in self._rows)
        self._copy_to_clipboard(
            "\n".join(lines),
            f"Copied {len(self._rows)} report summary line(s).",
        )

    def _delete_selected_reports(self) -> None:
        ids = self._selected_report_ids()
        if not ids:
            self.copy_status_label.setText("Select one or more reports to delete.")
            return
        count = len(ids)
        answer = QMessageBox.question(
            self,
            "Delete Local Reports",
            f"Delete {count} selected local report{'s' if count != 1 else ''}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self.copy_status_label.setText("Delete canceled.")
            return
        deleted = delete_local_reports(ids)
        self.copy_status_label.setText(f"Deleted {deleted} local report{'s' if deleted != 1 else ''}.")
        self.refresh_reports()

    def _format_report_summary_line(self, row: Dict[str, Any]) -> str:
        status = str(row.get("status", "")).strip().upper() or "INFO"
        age = self._age_text(str(row.get("created_utc", ""))) or "--"
        callsign = str(row.get("callsign", "") or row.get("from_name", "")).strip() or "Unknown"
        source = self._source_text(row) or "Local"
        topics = self._topics_text(row) or "Uncategorized"
        title = str(row.get("subject", "")).strip() or self._body_preview(row) or "No subject"
        location = self._location_text(row)
        place = f" | {location}" if location else ""
        return f"{status} | {age} | {callsign} | {source} | {topics} | {title}{place}"

    def _format_report_detail(self, row: Dict[str, Any]) -> str:
        lines = [
            f"From: {row.get('callsign', '') or row.get('from_name', '')}",
            f"To: {self._target_text(row) or 'Local'}",
            f"Source: {self._source_text(row) or 'Local'}",
            f"When: {self._age_text(str(row.get('created_utc', '')))} ({row.get('created_utc', '')})",
            f"Status: {row.get('status', '')}",
            f"Confidence: {self._confirmation_text(row)}",
            f"Reported condition: {str(row.get('reported_condition') or 'Not reported').title()}",
            f"Affected area: {', '.join(str(row.get(key) or '').strip() for key in ('affected_area', 'affected_state') if str(row.get(key) or '').strip()) or 'Not reported'}",
            f"Topics: {self._topics_text(row) or 'None'}",
        ]
        location = self._location_text(row)
        if row.get('source_app') == 'Local NCS':
            location = ', '.join(str(row.get(k) or '').strip() for k in ('city', 'county', 'state') if row.get(k))
        if location:
            label = 'Reporting station location' if row.get('source_app') == 'Local NCS' else 'Location'
            lines.append(f"{label}: {location}")
        subject = str(row.get("subject", "")).strip()
        if subject:
            lines.extend(["", f"Subject: {subject}"])
        body = str(row.get("body", "")).strip()
        if body:
            lines.extend(["", body])
        if row.get('_body_truncated'):
            lines.extend(['', 'Display limit reached; the saved source has additional text.'])
        return "\n".join(lines)

    @staticmethod
    def _parse_utc(value: str) -> Optional[dt.datetime]:
        txt = str(value or "").strip()
        if not txt:
            return None
        try:
            parsed = dt.datetime.fromisoformat(txt.replace("Z", "+00:00"))
        except Exception:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)

    @classmethod
    def _age_text(cls, value: str) -> str:
        parsed = cls._parse_utc(value)
        if parsed is None:
            return ""
        seconds = max(0, int((dt.datetime.now(dt.timezone.utc) - parsed).total_seconds()))
        if seconds < 60:
            return f"{seconds}s"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes} min"
        hours = minutes // 60
        if hours < 24:
            mins = minutes % 60
            return f"{hours}:{mins:02d} h"
        days = hours // 24
        return f"{days} days"

    @staticmethod
    def _body_preview(row: Dict[str, Any]) -> str:
        body = str(row.get("body", "")).strip().replace("\n", " ")
        return body if len(body) <= 80 else body[:77] + "..."

    @classmethod
    def _report_table_text(cls, row: Dict[str, Any]) -> str:
        topics = cls._topics_text(row)
        title = str(row.get("subject", "")).strip() or cls._body_preview(row)
        if topics and title:
            return f"{topics} | {title}"
        return title or topics

    @staticmethod
    def _topics_text(row: Dict[str, Any]) -> str:
        return ", ".join(str(topic) for topic in row.get("topics", []) if str(topic).strip())

    @staticmethod
    def _source_text(row: Dict[str, Any]) -> str:
        source = str(row.get("source_kind", "")).strip().upper()
        channel = str(row.get("source_channel", "")).strip()
        return f"{source} {channel}".strip()

    @staticmethod
    def _target_text(row: Dict[str, Any]) -> str:
        session = str(row.get("net_session_id", "")).strip()
        return session

    @staticmethod
    def _location_text(row: Dict[str, Any]) -> str:
        if row.get('source_app') == 'Local NCS':
            return ', '.join(str(row.get(k) or '').strip() for k in ('affected_area', 'affected_state') if row.get(k))
        city = str(row.get("city", "")).strip()
        county = str(row.get("county", "")).strip()
        state = str(row.get("state", "")).strip().upper()
        grid = str(row.get("grid", "")).strip().upper()
        place = ", ".join(part for part in (city, county, state) if part)
        if place and grid:
            return f"{place} / {grid}"
        return place or grid

    @staticmethod
    def _confirmation_text(row: Dict[str, Any]) -> str:
        value = str(row.get("confirmed_state", "")).strip().replace("_", " ").title()
        return value or "Unconfirmed"
