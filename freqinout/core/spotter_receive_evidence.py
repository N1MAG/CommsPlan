"""Small receiver audit records; neither report trust nor condition authority.

Only the original receive writer can capture evidence. Derived observations may
be rebuilt independently. Missing/old/imported evidence is never reconstructed.
"""
import hashlib
import json
import math


class ReceiveEvidenceError(ValueError):
    pass


_TABLE = 'spotter_receive_evidence'
_TRIGGER = "CREATE TRIGGER spotter_receive_evidence_immutable_update BEFORE UPDATE ON spotter_receive_evidence BEGIN SELECT RAISE(ABORT,'Original receiver evidence cannot be replaced.'); END"
_BASES = {'unknown', 'js8_api_utc', 'js8_api_event_time', 'processing_time_fallback',
          'js8_directed_log_utc', 'directed_log_time_unqualified'}
_NATIVE = ('id', 'raw_text', 'from_call', 'to_call', 'utc_str', 'utc_ts',
           'source_radio_id', 'js8_instance_id', 'source_key', 'ingested_ts')


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _digest(text):
    return hashlib.sha256(text.encode('utf8')).hexdigest()


def _schema(conn, *, create=False):
    found = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)).fetchone()
    if not found:
        if not create:
            return False
        conn.execute('CREATE TABLE spotter_receive_evidence(native_id INTEGER PRIMARY KEY,evidence_json TEXT NOT NULL,evidence_sha256 TEXT NOT NULL)')
        conn.execute(_TRIGGER)
    columns = conn.execute('PRAGMA table_info(spotter_receive_evidence)').fetchall()
    types = {row[1]: row[2].upper() for row in columns}
    primary = tuple(row[1] for row in sorted(columns, key=lambda item: item[5]) if row[5])
    guard = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='spotter_receive_evidence_immutable_update'").fetchone()
    if (primary != ('native_id',) or any(types.get(k) != v for k, v in
            {'native_id': 'INTEGER', 'evidence_json': 'TEXT', 'evidence_sha256': 'TEXT'}.items())
            or guard is None or tuple(guard) != (_TRIGGER,)):
        raise ReceiveEvidenceError('Receiver audit storage needs compatibility review.')
    return True


def _text(value, *, limit=512):
    if not isinstance(value, str) or len(value.encode('utf8')) > limit or (value and not value.isprintable()):
        raise ReceiveEvidenceError('Receiver evidence contains an unsupported identity field.')
    return value.strip()


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ReceiveEvidenceError('Receiver evidence contains an unsupported timestamp.')
    return float(value)


def _native(conn, native_id):
    if type(native_id) is not int or native_id < 1:
        raise ReceiveEvidenceError('Choose a retained native receipt.')
    fields = ','.join(_NATIVE)
    lengths = conn.execute('SELECT ' + ','.join('LENGTH(CAST(' + key + ' AS BLOB))' for key in _NATIVE)
                           + ' FROM spotter_traffic WHERE id=? LIMIT 2', (native_id,)).fetchall()
    if len(lengths) != 1 or any(size is not None and size > (1048576 if key == 'raw_text' else 512)
                              for key, size in zip(_NATIVE, lengths[0])):
        raise ReceiveEvidenceError('The native receipt is unavailable or exceeds the evidence limit.')
    rows = conn.execute('SELECT ' + fields + ' FROM spotter_traffic WHERE id=? LIMIT 2', (native_id,)).fetchall()
    if len(rows) != 1:
        raise ReceiveEvidenceError('The native receipt identity is ambiguous.')
    row = dict(zip(_NATIVE, rows[0]))
    if not isinstance(row['raw_text'], str) or not row['raw_text'].strip():
        raise ReceiveEvidenceError('The native receipt has no complete source body.')
    return dict(native_id=native_id, raw_parent_revision=_digest(row['raw_text'].strip()),
                claimed_origin=_text(str(row['from_call'] or '').upper(), limit=32),
                to_target=_text(str(row['to_call'] or '').upper(), limit=120),
                source_utc=_text(str(row['utc_str'] or ''), limit=128), source_epoch=_number(row['utc_ts']),
                source_radio_id=_text(str(row['source_radio_id'] or '')),
                js8_instance_id=_text(str(row['js8_instance_id'] or '')),
                source_key=_text(str(row['source_key'] or '')),
                processing_epoch=_number(row['ingested_ts']))


def _read(conn, native_id):
    lengths = conn.execute('SELECT LENGTH(CAST(evidence_json AS BLOB)),LENGTH(CAST(evidence_sha256 AS BLOB)) FROM spotter_receive_evidence WHERE native_id=? LIMIT 2', (native_id,)).fetchall()
    if not lengths:
        return None
    if len(lengths) != 1 or lengths[0][0] is None or lengths[0][0] > 8192 or lengths[0][1] != 64:
        raise ReceiveEvidenceError('Receiver evidence failed its size or identity check.')
    raw, digest = conn.execute('SELECT evidence_json,evidence_sha256 FROM spotter_receive_evidence WHERE native_id=?', (native_id,)).fetchone()
    if not isinstance(raw, str) or _digest(raw) != digest:
        raise ReceiveEvidenceError('Receiver evidence failed its integrity check.')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ReceiveEvidenceError('Receiver evidence contains duplicate fields.')
            result[key] = value
        return result
    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ReceiveEvidenceError('Non-finite receiver evidence.')))
    except (ValueError, TypeError, RecursionError) as error:
        raise ReceiveEvidenceError('Receiver evidence cannot be decoded.') from error
    if not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] != 1:
        raise ReceiveEvidenceError('Receiver evidence requires a compatible reader.')
    return value


def read_receive_evidence(conn, native_id):
    """No DDL; a capsule never substitutes for a missing/changed native row."""
    if not _schema(conn):
        return None
    value = _read(conn, native_id)
    if value is None:
        return None
    native = _native(conn, native_id)
    required = {'schema_version', 'source_kind', 'transport_sender', 'frame_kind', 'time_basis', 'native'}
    if (set(value) != required or value['native'] != native
            or not isinstance(value['source_kind'], str) or not isinstance(value['time_basis'], str)
            or value['source_kind'] not in {'directed', 'js8-api'} or value['time_basis'] not in _BASES
            or _text(value['transport_sender'], limit=32) != value['transport_sender']
            or _text(value['frame_kind'], limit=80) != value['frame_kind']):
        raise ReceiveEvidenceError('The receiver evidence and current native receipt disagree.')
    return value


def record_receive_evidence(conn, native_id, *, source_kind, transport_sender='', frame_kind='', time_basis='unknown'):
    """Best-effort savepoint inside the native writer's transaction.

    Optional audit failure must not drop ordinary traffic. The caller still owns
    committing/rolling back the original message and all successful evidence.
    """
    if not conn.in_transaction:
        return False
    started = False
    try:
        conn.execute('SAVEPOINT spotter_receiver_capture')
        started = True
        if source_kind not in {'directed', 'js8-api'} or time_basis not in _BASES:
            raise ReceiveEvidenceError('Unknown receiver evidence source.')
        value = dict(schema_version=1, source_kind=source_kind,
                     transport_sender=_text(transport_sender.upper(), limit=32),
                     frame_kind=_text(frame_kind.upper(), limit=80), time_basis=time_basis,
                     native=_native(conn, native_id))
        raw = _json(value)
        if len(raw.encode('utf8')) > 8192:
            raise ReceiveEvidenceError('Receiver evidence exceeds its bound.')
        _schema(conn, create=True)
        existing = _read(conn, native_id)
        if existing is not None and existing != value:
            raise ReceiveEvidenceError('Original receiver evidence already exists.')
        if existing is None:
            conn.execute('INSERT INTO spotter_receive_evidence VALUES(?,?,?)', (native_id, raw, _digest(raw)))
        conn.execute('RELEASE SAVEPOINT spotter_receiver_capture')
        return True
    except Exception:
        if started:
            conn.execute('ROLLBACK TO SAVEPOINT spotter_receiver_capture')
            conn.execute('RELEASE SAVEPOINT spotter_receiver_capture')
        return False
