"""Presentation-only live NCS aggregation; no storage or radio operations."""
from freqinout.core.ncs_session_contract import ncs_session_kind, ncs_session_is_active


class NavigationSessions:
    def __init__(self):
        self.sessions = {}
        self.session_labels = {}
        self.snapshots = {}
        self.legacy = {}

    def replace_snapshots(self, snapshots, *, kind=None):
        incoming = {(ncs_session_kind(s.protocol), str(s.source_id)): s
                    for s in snapshots.values() if kind is None or ncs_session_kind(s.protocol)==kind}
        if kind is None:
            self.snapshots = incoming
        else:
            self.snapshots = {key:s for key,s in self.snapshots.items() if key[0]!=kind}
            self.snapshots.update(incoming)

    def unscoped(self, kind, active):
        self.legacy[ncs_session_kind(kind)] = bool(active)

    def scoped(self, kind, active, source_id, session_id):
        kind = ncs_session_kind(kind)
        source, token = str(source_id or '').strip(), str(session_id or '').strip()
        if kind not in {'FLDIGI', 'JS8'} or not source.isdecimal() or int(source) <= 0 or not token:
            return
        key = kind, source
        if not active and self.sessions.get(key) != token:
            return
        self.legacy[kind] = False
        if active:
            if self.sessions.get(key) != token:
                snapshot = self.snapshots.get(key)
                self.session_labels[key] = snapshot.label if snapshot is not None and ncs_session_is_active(snapshot) else f'{kind} · Radio {source} · net running'
            self.sessions[key] = token
        elif self.sessions.get(key) == token:
            del self.sessions[key]
            self.session_labels.pop(key, None)

    def labels(self):
        # Checkpoints supply labels, never proof of a live session. Only a
        # current-process Start/resume signal can establish a running cue.
        active = {}
        for key in self.sessions:
            active[key] = self.session_labels[key]
        result = {}
        for (kind, _source), label in sorted(active.items()):
            result.setdefault(kind, []).append(label)
        for kind, active in self.legacy.items():
            if active and not result.get(kind):
                result[kind] = [kind + ' net running']
        return result

    def flags(self):
        labels = self.labels()
        return {kind: bool(labels.get(kind)) for kind in ('FLDIGI', 'JS8', 'LOCAL')}
