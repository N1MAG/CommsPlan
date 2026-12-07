"""Explicit, source-linked public context for a selected incident evidence item."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QSplitter, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget)
from shiboken6 import isValid

from freqinout.core.scheduler_serial_executor import DaemonSerialExecutor
from freqinout.gui.worker_completions import submit_gui_work, cancel_gui_completions, retain_widget_until_destroyed
from freqinout.gui.theme import active_app_theme, button_style, control_height_for_font


_FEEDS=(('nws_alerts','NWS alerts'),('usgs_quakes','USGS earthquakes'))
_PAGE=100


def _read(path):
    from freqinout.core.official_context import read_official_context
    return read_official_context(path)


def _refresh(path,feed,event):
    from freqinout.core.official_context import refresh_official_context
    return refresh_official_context(path,feed,cancelled=event.is_set)


def _preview(identity,cache,record_id,point,claim,text,partition):
    from freqinout.core.official_context_matches import match_official_context
    return match_official_context(identity,cache,record_id,reviewed_point=point,claim_type=claim,source_text=text,traffic_partition=partition)


def _save(path,**kwargs):
    from freqinout.core.message_projection_writer import get_projection_writer
    return get_projection_writer(path).submit_evidence_review(**kwargs).result()


def _stamp(value):
    try: return datetime.fromtimestamp(float(value),timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') if value else 'unknown'
    except (ValueError,TypeError,OverflowError,OSError): return 'unknown'


class OfficialContextDialog(QDialog):
    def __init__(self,db_path,data,evidence_key,parent=None,*,actor=''):
        super().__init__(parent); self.setAttribute(Qt.WA_DeleteOnClose,True); retain_widget_until_destroyed(self)
        self.db_path=str(db_path); self.data=deepcopy(data); self.evidence_key=evidence_key; self.actor=str(actor)
        self.member=next(m for m in self.data['view']['members'] if m['key']==evidence_key)
        self._closed=False; self._cache={}; self._rows=(); self._page=0; self._generations={}; self._events={}
        self._read_executor=DaemonSerialExecutor(thread_name_prefix='official-read')
        self._save_executor=DaemonSerialExecutor(thread_name_prefix='official-review')
        self._feed_executors={feed:DaemonSerialExecutor(thread_name_prefix='official-'+feed) for feed,_ in _FEEDS}
        self.setWindowTitle('Official source context'); self.resize(1000,700)
        outer=QVBoxLayout(self); self.status=QLabel('Loading cached public context…');self.status.setTextFormat(Qt.PlainText);self.status.setWordWrap(True);outer.addWidget(self.status)
        self.refresh_buttons={};self.cancel_buttons={}; self.feed_status={}
        for feed,label in _FEEDS:
            row=QHBoxLayout();row.addWidget(QLabel(label)); status=QLabel('Not cached');status.setTextFormat(Qt.PlainText);status.setWordWrap(True);row.addWidget(status,1)
            refresh=QPushButton('Refresh');cancel=QPushButton('Cancel');cancel.setEnabled(False)
            refresh.clicked.connect(lambda _checked=False,f=feed:self._refresh_feed(f));cancel.clicked.connect(lambda _checked=False,f=feed:self._cancel_feed(f))
            row.addWidget(refresh);row.addWidget(cancel);outer.addLayout(row)
            self.refresh_buttons[feed]=refresh;self.cancel_buttons[feed]=cancel;self.feed_status[feed]=status
        filters=QHBoxLayout();filters.addWidget(QLabel('Find in cached fields'));self.search=QLineEdit()
        self.search.setPlaceholderText('Title, hazard or area');self.search.textChanged.connect(self._filter)
        filters.addWidget(self.search,1);outer.addLayout(filters)
        split=QSplitter(Qt.Vertical);outer.addWidget(split,1)
        self.table=QTableWidget(0,4);self.table.setHorizontalHeaderLabels(['Source','Hazard','Kind','Official source fields'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows);self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers);self.table.horizontalHeader().setSectionResizeMode(3,QHeaderView.Stretch)
        self.table.verticalHeader().setDefaultSectionSize(control_height_for_font(self.table))
        self.table.itemSelectionChanged.connect(self._select);split.addWidget(self.table)
        details=QWidget();dl=QVBoxLayout(details);self.detail=QPlainTextEdit();self.detail.setReadOnly(True)
        self.detail.setPlaceholderText('Select an official record to inspect CP-formatted source fields.');dl.addWidget(self.detail)
        split.addWidget(details);split.setSizes([300,250])
        pages=QHBoxLayout();self.previous=QPushButton('Previous');self.next=QPushButton('Next');self.page_label=QLabel()
        self.previous.clicked.connect(lambda:self._change_page(-1));self.next.clicked.connect(lambda:self._change_page(1))
        pages.addWidget(self.previous);pages.addWidget(self.page_label);pages.addWidget(self.next);pages.addStretch(1);outer.addLayout(pages)
        note=QLabel('Official source fields are CP formatted. Forecasts do not confirm damage or injuries; public records are not government endorsement of radio reports.')
        note.setWordWrap(True);outer.addWidget(note)
        buttons=QHBoxLayout();buttons.addStretch(1);self.review=QPushButton('Review association…');self.review.setStyleSheet(button_style('primary',active_app_theme()))
        self.review.clicked.connect(self._review);buttons.addWidget(self.review);close=QPushButton('Close');close.clicked.connect(self.close);buttons.addWidget(close);outer.addLayout(buttons)
        self._reload()

    def _submit(self,kind,executor,function,*args):
        self._generations[kind]=self._generations.get(kind,0)+1
        submit_gui_work(self,executor,function,args,{},kind,self._generations[kind])

    def _publish_completion(self,kind,generation,value,error):
        if self._closed or generation!=self._generations.get(kind):return
        if kind.startswith('refresh:'):
            feed=kind.split(':',1)[1];self._events.pop(feed,None)
            self.refresh_buttons[feed].setEnabled(True);self.cancel_buttons[feed].setEnabled(False)
            self.status.setText(f'{feed} refresh failed: {error}' if error else f'{feed} refresh finished; reloading cache.')
            self._reload();return
        if kind=='read':
            if error:self.status.setText(f'Unable to load cached public context: {error}');return
            self._cache=value;self._filter()
            for feed,_ in _FEEDS:
                cache=value.get(feed,{})
                self.feed_status[feed].setText(f"{cache.get('health','not cached')} · checked {_stamp(cache.get('checked_ts'))} · {cache.get('attribution','')} · {cache.get('coverage','')}")
            self.status.setText('Cached public context only. Refresh is explicit; no source is assumed to confirm this report.')
            return
        if kind=='save': self.review.setEnabled(True)
        review=getattr(self,'_review_dialog',None)
        if not review or not isValid(review) or not review.isVisible():return
        if kind=='preview':
            review.preview.setEnabled(True)
            if error: review.message.setText(f'Preview unavailable: {error}')
            else: review.message.setText(('Eligible for review: ' if value.get('eligible') else 'Not eligible: ')+str(value.get('reason',''))+'; does not establish damage, injuries or outages.')
        elif kind=='save':
            review.buttons.button(QDialogButtonBox.Save).setEnabled(True)
            if error: review.message.setText(f'Unable to save: {error}')
            else:
                review.accept();self.status.setText('Official context association saved; reopen evidence quality to refresh judgments.')

    def _reload(self):
        if not self._closed: self._submit('read',self._read_executor,_read,self.db_path)

    def _refresh_feed(self,feed):
        if self._closed or feed in self._events:return
        event=threading.Event();self._events[feed]=event;self.refresh_buttons[feed].setEnabled(False);self.cancel_buttons[feed].setEnabled(True)
        self._submit('refresh:'+feed,self._feed_executors[feed],_refresh,self.db_path,feed,event)

    def _cancel_feed(self,feed):
        event=self._events.get(feed)
        if event:event.set();self.feed_status[feed].setText('Cancellation requested; waiting for this feed only.')

    def _filter(self,*_):
        if self._closed:return
        query=self.search.text().casefold().strip();rows=[]
        for feed,_ in _FEEDS:
            for item in self._cache.get(feed,{}).get('records',()):
                record=item['record']; title=str(record.get('statement','')).partition('\n')[0][:300]
                hay=' '.join((title,str(record.get('hazard','')),' '.join(record.get('areas',())))).casefold()
                if not query or query in hay: rows.append((feed,item))
        self._rows=tuple(rows);self._page=0;self._render_page()

    def _change_page(self,step): self._page+=step;self._render_page()

    def _render_page(self):
        self.table.blockSignals(True);self.table.setRowCount(0);self.detail.clear()
        pages=max(1,(len(self._rows)+_PAGE-1)//_PAGE);self._page=max(0,min(self._page,pages-1))
        for n,(feed,item) in enumerate(self._rows[self._page*_PAGE:(self._page+1)*_PAGE]):
            self.table.insertRow(n);record=item['record']
            for col,text in enumerate((feed,record.get('hazard',''),record.get('kind',''),record.get('statement','')[:180])):
                self.table.setItem(n,col,QTableWidgetItem(str(text)))
        self.table.blockSignals(False);self.page_label.setText(f'Page {self._page+1} of {pages} · {len(self._rows)} records')
        self.previous.setEnabled(self._page>0);self.next.setEnabled(self._page+1<pages)

    def _selected(self):
        selected=self.table.selectionModel().selectedRows()
        if not selected:return None
        index=self._page*_PAGE+selected[0].row()
        return self._rows[index] if index<len(self._rows) else None

    def _select(self):
        if self._closed:return
        selected=self._selected()
        if not selected:self.detail.clear();return
        feed,item=selected;r=item['record'];cache=self._cache.get(feed,{})
        self.detail.setPlainText(f"Official source fields (CP formatted)\nAttribution: {r.get('attribution','')}\nSource: {r.get('source_url','')}\nKind: {r.get('kind','')} · hazard: {r.get('hazard','')}\nAreas: {', '.join(r.get('areas',())) or 'unknown'}\nPublished: {_stamp(r.get('published_ts'))} · updated: {_stamp(r.get('updated_ts'))}\nChecked: {_stamp(cache.get('checked_ts'))} · review status: {r.get('review_status','unknown')}\nCache: {cache.get('health','unknown')} · usable: {item.get('usable',False)}\nMessage type: {r.get('message_type','unknown')} · cancelled by reference: {item.get('cancelled_by_reference',False)} · superseded by reference: {item.get('superseded_by_reference',False)}\n\n{r.get('statement','')}")

    def _review(self):
        if self._closed:return
        selected=self._selected()
        if not selected:self.status.setText('Select an official source record first.');return
        feed,item=selected
        self._generations['preview']=self._generations.get('preview',0)+1
        self._review_dialog=_Association(self,feed,deepcopy(item),deepcopy(self._cache[feed]));self._review_dialog.open()

    def closeEvent(self,event):
        self._closed=True;cancel_gui_completions(self)
        for flag in self._events.values():flag.set()
        for executor in (self._read_executor,self._save_executor,*self._feed_executors.values()):executor.shutdown(wait=False,cancel_futures=True)
        super().closeEvent(event)


class _Association(QDialog):
    def __init__(self,owner,feed,item,cache):
        super().__init__(owner);self.setAttribute(Qt.WA_DeleteOnClose,True);retain_widget_until_destroyed(self)
        self.owner=owner;self.feed=feed;self.item=item;self.cache=cache
        self.setWindowTitle('Review official association');self.resize(760,580)
        layout=QVBoxLayout(self);self.message=QLabel('Review both sources. Forecasts do not confirm reported impacts.')
        self.message.setTextFormat(Qt.PlainText);self.message.setWordWrap(True);layout.addWidget(self.message)
        form=QFormLayout();layout.addLayout(form)
        self.actor=QLineEdit(owner.actor);self.reason=QLineEdit();form.addRow('Reviewer',self.actor);form.addRow('Reason',self.reason)
        self.claim=QComboBox();self.claim.addItem('Context only','context');self.claim.addItem('Event occurrence only','event_occurrence');form.addRow('Claim',self.claim)
        self.use_point=QCheckBox('Use analyst-reviewed EVENT coordinates');form.addRow(self.use_point)
        self.latitude=QLineEdit();self.longitude=QLineEdit();self.uncertainty=QLineEdit()
        form.addRow('Latitude',self.latitude);form.addRow('Longitude',self.longitude);form.addRow('Uncertainty km (0–25)',self.uncertainty)
        self._coordinate_fields=(self.latitude,self.longitude,self.uncertainty)
        self._coordinate_labels=tuple(form.labelForField(w) for w in self._coordinate_fields)
        for w in (*self._coordinate_fields,*self._coordinate_labels):w.setVisible(False)
        self.use_point.toggled.connect(self._point_toggled)
        self.claim.currentIndexChanged.connect(self._invalidate_preview)
        for w in self._coordinate_fields:w.textChanged.connect(self._invalidate_preview)
        source=QPlainTextEdit();source.setReadOnly(True);source.setPlainText(owner.member['evidence']['text']);layout.addWidget(QLabel('Selected radio source'));layout.addWidget(source,1)
        official=QPlainTextEdit();official.setReadOnly(True);official.setPlainText(f"{item['record'].get('attribution','')} — {_stamp(item['record'].get('published_ts'))}\nReview status: {item['record'].get('review_status','unknown')} · record: {item['record'].get('record_id','')}\n{item['record'].get('statement','')}")
        layout.addWidget(QLabel('Official source fields (CP formatted)'));layout.addWidget(official,1)
        self.preview=QPushButton('Preview eligibility');self.preview.clicked.connect(self._preview);layout.addWidget(self.preview)
        self.buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel);self.buttons.accepted.connect(self._save);self.buttons.rejected.connect(self.reject);layout.addWidget(self.buttons)

    def _point_toggled(self,enabled):
        for widget in (*self._coordinate_fields,*self._coordinate_labels):widget.setVisible(enabled)
        self._invalidate_preview()

    def _invalidate_preview(self,*_):
        self.owner._generations['preview']=self.owner._generations.get('preview',0)+1
        self.message.setText('Review both sources. Forecasts do not confirm reported impacts.')
        self.preview.setEnabled(True)

    def _payload(self):
        point=None
        if self.use_point.isChecked():
            try: point={'basis':'analyst_reviewed_event_location','latitude':float(self.latitude.text()),'longitude':float(self.longitude.text()),'uncertainty_km':float(self.uncertainty.text())}
            except ValueError:raise ValueError('Enter numeric reviewed event coordinates and uncertainty.')
            if not -90<=point['latitude']<=90 or not -180<=point['longitude']<=180 or not 0<=point['uncertainty_km']<=25:raise ValueError('Enter valid coordinates and uncertainty from 0 to 25 km.')
        return {'feed_id':self.feed,'record_id':self.item['record']['record_id'],'record_revision':self.item['revision'],
                'claim_type':self.claim.currentData(),'reviewed_point':point}

    def _preview(self):
        try: payload=self._payload()
        except ValueError as exc:self.message.setText(str(exc));return
        self.preview.setEnabled(False)
        self.owner._submit('preview',self.owner._read_executor,_preview,self.owner.data['view']['identity'],self.cache,payload['record_id'],payload['reviewed_point'],payload['claim_type'],self.owner.member['evidence']['text'],self.owner.data['view']['partition'])

    def _save(self):
        try: payload=self._payload()
        except ValueError as exc:self.message.setText(str(exc));return
        actor,reason=self.actor.text().strip(),self.reason.text().strip()
        if not actor or not reason:self.message.setText('Reviewer and reason are required.');return
        self.buttons.button(QDialogButtonBox.Save).setEnabled(False);self.owner.review.setEnabled(False)
        self.owner._generations['save']=self.owner._generations.get('save',0)+1
        kwargs={'incident_id':self.owner.data['incident_id'],'expected_incident_revision':self.owner.data['incident_revision'],
                'expected_quality_revision':self.owner.data['quality_revision'],'evidence_key':self.owner.evidence_key,
                'kind':'official_context','payload':payload,'actor':actor,'reason':reason}
        submit_gui_work(self.owner,self.owner._save_executor,_save,(self.owner.db_path,),kwargs,'save',self.owner._generations['save'])
