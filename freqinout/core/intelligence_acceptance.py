"""Local ledger attestations, separate from radio/operator identity signatures.

The private key has the same local write-authority boundary as the SQLite ledger.
Only public keys, signatures and source-free comparison fingerprints are exported.
Possession of this key does not authenticate a callsign or verify source claims.
"""
from __future__ import annotations

import json
from freqinout.core.intelligence_incidents import digest


def comparison_view(view):
    return {key:view[key] for key in ('incident_id','revision','status','standing',
        'correction_version','partial_source_scope','unavailable_members')} | {
        'members':[{'key':m['key']} for m in view['members']],
        'resolutions':[{'digest':digest(r)} for r in view['resolutions']]}


def _bytes(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()


def certify_acceptance(conn, snapshot, *, reviewed_hash, actor, accepted_ts):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    row=conn.execute('SELECT private_key,public_key FROM intelligence_acceptance_identity WHERE singleton=1').fetchone()
    if row:
        private=Ed25519PrivateKey.from_private_bytes(bytes(row[0])); public=row[1]
    else:
        private=Ed25519PrivateKey.generate(); public=private.public_key().public_bytes_raw().hex()
        conn.execute('INSERT INTO intelligence_acceptance_identity VALUES (1,?,?)',(private.private_bytes_raw(),public))
    ctx=snapshot.incident_context
    body={'version':1,'accepted_id':snapshot.report_id,'snapshot_hash':snapshot.content_hash,
        'reviewed_hash':reviewed_hash,'reviewer':str(actor),'accepted_ts':accepted_ts,
        'scope_key':ctx['scope_key'],'report_station':snapshot.station_callsign,
        'window':ctx['window'],'views':[comparison_view(v) for v in ctx['views']],
        'unknown_receipt_keys':ctx['unknown_receipt_keys']}
    return {'public_key':public,'body':body,'signature':private.sign(_bytes(body)).hex()}


def verify_acceptance(certificate):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
    try:
        if not isinstance(certificate,dict) or len(json.dumps(certificate).encode())>2097152:
            raise ValueError('Invalid acceptance certificate')
        body=certificate['body']
        if body['version']!=1: raise ValueError('Unsupported acceptance certificate')
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(certificate['public_key'])).verify(
            bytes.fromhex(certificate['signature']),_bytes(body))
        return body
    except (KeyError,TypeError,ValueError,InvalidSignature) as exc:
        raise ValueError('Prior accepted baseline signature is invalid or unavailable') from exc
