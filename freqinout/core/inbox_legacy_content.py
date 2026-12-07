"""Content preparation for the existing projection-disabled background lane."""
import json

from freqinout.core.inbox_content_evidence import InboxContentEvidence, content_evidence
from freqinout.core.message_projection_payload import ProjectedMessagePayload


def legacy_message_content(row, catalog=None):
    source = row.payload
    body = next((str(getattr(source, key, '') or '') for key in
                 ('raw_text', 'body_text', 'decoded_text', 'text', 'body')
                 if getattr(source, key, '')), '')
    entities = {key: getattr(source, key, '') for key in (
        'overall_status', 'power', 'water', 'medical', 'communications', 'travel',
        'internet', 'fuel', 'food', 'crime', 'civil_unrest', 'political', 'artifact_kind', 'subtype')}
    entities['commstat_alert_color'] = getattr(source, 'alert_color', '')
    if row.origin == 'commstat' and entities.get('artifact_kind') == 'STATREP':
        entities['overall_status'] = getattr(source, 'status_label', '')
    for key in ('raw_payload_json', 'payload_json'):
        try:
            data = json.loads(getattr(source, key, '') or '{}')
        except (TypeError, ValueError):
            data = {}
        if isinstance(data, dict):
            entities.update({k: data[k] for k in ('brevity_models',) if k in data})
            entities['commstat_status_payload'] = data.get('status_payload', {})
            if isinstance(data.get('message'), str):
                entities['commstat_raw_evidence'] = data['message']
            if isinstance(data.get('raw_text'), str):
                entities['spotter_raw_evidence'] = data['raw_text']
            if isinstance(data.get('responses'), str):
                entities['commstat_status_payload'] = {'responses': data['responses']}
                if str(entities.get('subtype', '')).startswith('SPOTTER_'):
                    entities['spotter_raw_evidence'] = 'F!' + entities['subtype'][8:] + ' ' + data['responses'] + ' ' + str(data.get('msgtxt', ''))
    remarks = getattr(source, 'remarks_text', '')
    if remarks:
        entities['inbox_keyword_values'] = [remarks]
    payload = ProjectedMessagePayload('', '', row.origin, message_type=row.msg_type,
                                      display_type=getattr(row, 'display_type', ''),
                                      subject=row.title, body_preview=body, entities=entities)
    if catalog:
        from freqinout.core.inbox_form_content import augment_form_values
        payload = augment_form_values(payload, catalog)
    return content_evidence(payload)


def legacy_file_content(record, title, catalog=None):
    # Called only in the source-row worker and cached by existing file identity.
    # Same 1 MiB retained-text budget as file intelligence projection.
    try:
        with record.path.open('rb') as handle:
            data = handle.read(1024 * 1024 + 1)
        complete = len(data) >= int(record.size or 0)
        from freqinout.core.flamp_relay_decode import decode_flamp_relay, looks_like_flamp_relay
        if looks_like_flamp_relay(data):
            relay = decode_flamp_relay(data)
            data = relay.payload or b''
            complete = relay.payload is not None
        from freqinout.core.intelligence_content import classify_bytes
        classified = classify_bytes(data, filename=record.path.name,
                                    complete=complete)
        if not classified['text_eligible']:
            return InboxContentEvidence()
        from freqinout.core.gpg_tools import extract_clearsigned_text
        text = classified['text']
        text = extract_clearsigned_text(text) or text
        payload = ProjectedMessagePayload('', '', record.origin, subject=title, body_preview=text)
        if catalog:
            from freqinout.core.inbox_form_content import augment_form_values
            payload = augment_form_values(payload, catalog)
        return content_evidence(payload)
    except (OSError, ValueError):
        return InboxContentEvidence()
