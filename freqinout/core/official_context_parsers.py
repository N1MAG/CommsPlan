"""Strict, bounded parsers for the two contracted public GeoJSON feeds.

These routines do not fetch URLs or establish the provenance of their input.
"""
from datetime import datetime
import json
import math
import re
from urllib.parse import quote, urlsplit

from freqinout.core.official_context import MAX_BYTES, MAX_RECORDS, CONTRACTS, OfficialRecord, official_record


def _string(value, *, required=False):
    if value is None and not required:
        return ''
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError('Invalid source string')
    return value


def _iso(value, *, required=False):
    value = _string(value, required=required)
    if not value:
        return 0.0
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError('Timezone required')
        result = parsed.timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError('Invalid source timestamp') from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError('Invalid source timestamp')
    return result


def _millis(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError('Invalid earthquake timestamp')
    return value / 1000.0


def _geometry(value, *, point_only=False):
    if value is None:
        if point_only:
            raise ValueError('Earthquake point missing')
        return {}
    if not isinstance(value, dict) or value.get('type') not in ({'Point'} if point_only else {'Point', 'Polygon', 'MultiPolygon'}):
        raise ValueError('Invalid geometry type')
    count = 0
    def point(p):
        nonlocal count
        if not isinstance(p, list) or len(p) not in (2, 3) or (point_only and len(p) != 3):
            raise ValueError('Invalid point')
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in p):
            raise ValueError('Invalid coordinate')
        if not -180 <= p[0] <= 180 or not -90 <= p[1] <= 90:
            raise ValueError('Coordinate out of bounds')
        count += 1
        if count > 5000:
            raise ValueError('Too many geometry vertices')
        return list(p)
    def ring(r):
        if not isinstance(r, list) or len(r) < 4:
            raise ValueError('Invalid polygon ring')
        result = [point(p) for p in r]
        if result[0] != result[-1]:
            raise ValueError('Unclosed polygon ring')
        return result
    def polygon(p):
        if not isinstance(p, list) or not p:
            raise ValueError('Invalid polygon')
        return [ring(r) for r in p]
    coords = value.get('coordinates')
    if value['type'] == 'Point':
        coords = point(coords)
    elif value['type'] == 'Polygon':
        coords = polygon(coords)
    else:
        if not isinstance(coords, list) or not coords:
            raise ValueError('Invalid multipolygon')
        coords = [polygon(p) for p in coords]
    return {'type': value['type'], 'coordinates': coords}


def _hazard(event):
    text = event.casefold()
    for pattern, hazard in ((r'\b(?:heat|hot)\b', 'heat'), (r'\b(?:flood|flooding)\b', 'flood'),
        (r'\b(?:fire weather|red flag)\b', 'fire_weather'), (r'\btornado\b', 'tornado'),
        (r'\b(?:wind|winds)\b', 'wind'), (r'\b(?:cold|freeze|frost)\b', 'cold'),
        (r'\b(?:winter|snow|blizzard|ice|sleet)\b', 'winter'),
        (r'\b(?:hurricane|tropical storm|tropical depression)\b', 'tropical'),
        (r'\b(?:thunderstorm|thunderstorms)\b', 'thunderstorm'),
        (r'\b(?:tsunami)\b', 'tsunami')):
        if re.search(pattern, text):
            return hazard
    return 'unknown'


def _nws(feature):
    p = feature['properties']
    record_id = _string(p.get('id') or feature.get('id'), required=True)
    if record_id.startswith('https://api.weather.gov/alerts/'):
        record_id = record_id[len('https://api.weather.gov/alerts/'):]
    if '://' in record_id:
        raise ValueError('Invalid alert identifier')
    event = _string(p.get('event'), required=True)
    kind = next((k for k in ('warning', 'watch', 'advisory') if re.search(r'\b'+k+r'\b', event, re.I)), 'notice')
    status = _string(p.get('status')).casefold()
    context = {'actual':'real', 'test':'test', 'exercise':'exercise'}.get(status, 'unknown')
    message_type = _string(p.get('messageType'))
    sent = _iso(p.get('sent'), required=True)
    start = _iso(p.get('onset') or p.get('effective'), required=True)
    end = _iso(p.get('ends') or p.get('expires'))
    expires = _iso(p.get('expires'))
    areas = tuple(a.strip() for a in _string(p.get('areaDesc')).split(';') if a.strip())
    statement = '\n\n'.join(v for key in ('headline','description','instruction') if (v := _string(p.get(key))))
    refs = p.get('references')
    if refs is None:
        refs = []
    if not isinstance(refs, list):
        raise ValueError('Invalid alert references')
    references = []
    for ref in refs:
        if not isinstance(ref, dict):
            raise ValueError('Invalid alert reference')
        references.append(_string(ref.get('identifier'), required=True))
    geometry = _geometry(feature.get('geometry'))
    record = OfficialRecord('nws_alerts', record_id, kind, _hazard(event), start, end, sent, sent,
        expires, geometry, areas, statement, 'https://api.weather.gov/alerts/'+quote(record_id, safe=''),
        CONTRACTS['nws_alerts']['attribution'], context, message_type.casefold() == 'cancel', 'unknown', tuple(references),message_type)
    complete = bool(areas and statement and end and expires and context != 'unknown' and message_type and 'geometry' in feature)
    return official_record(record.__dict__), complete


def _usgs(feature):
    p = feature['properties']
    record_id = _string(feature.get('id'), required=True)
    if '://' in record_id:
        raise ValueError('Invalid earthquake identifier')
    event_type = _string(p.get('type'), required=True).casefold()
    if event_type != 'earthquake':
        return None, False
    event = _millis(p.get('time'))
    updated = _millis(p.get('updated'))
    geometry = _geometry(feature.get('geometry'), point_only=True)
    place = _string(p.get('place'))
    title = _string(p.get('title'))
    if not title:
        magnitude = p.get('mag')
        if isinstance(magnitude, bool) or not isinstance(magnitude, (int, float)) or not math.isfinite(magnitude):
            raise ValueError('Missing earthquake title and magnitude')
        title = f'M {magnitude}' + (f' - {place}' if place else '')
    status = _string(p.get('status')).casefold()
    review = status if status in ('automatic', 'reviewed', 'deleted') else 'unknown'
    record = OfficialRecord('usgs_quakes', record_id, 'observed_event', 'earthquake', event, event, 0,
        updated, 0, geometry, (place,) if place else (), title,
        'https://earthquake.usgs.gov/earthquakes/eventpage/'+quote(record_id, safe=''),
        CONTRACTS['usgs_quakes']['attribution'], 'real', status=='deleted', review)
    return official_record(record.__dict__), bool(place and review != 'unknown' and title)


def parse_official_feed(feed_id, payload):
    if feed_id not in CONTRACTS:
        raise ValueError('Unknown public feed')
    if not isinstance(payload, dict):
        raise ValueError('Expected GeoJSON object')
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, UnicodeEncodeError, RecursionError) as exc:
        raise ValueError('Invalid GeoJSON payload') from exc
    if len(encoded) > MAX_BYTES:
        raise ValueError('Public feed size bound exceeded')
    features = payload.get('features')
    if payload.get('type') != 'FeatureCollection' or not isinstance(features, list) or len(features) > MAX_RECORDS:
        raise ValueError('Invalid feature collection')
    metadata = payload.get('metadata', {})
    if not isinstance(metadata, dict):
        raise ValueError('Invalid feed metadata')
    if feed_id == 'usgs_quakes' and isinstance(metadata.get('url'), str) and '/scenarios/' in urlsplit(metadata['url']).path.casefold():
        raise ValueError('Scenario feed is not a live earthquake feed')
    if 'count' in metadata and (isinstance(metadata['count'], bool) or not isinstance(metadata['count'], int) or metadata['count'] != len(features)):
        raise ValueError('Feed count mismatch')
    pagination = payload.get('pagination', {})
    if pagination is None:
        pagination = {}
    if not isinstance(pagination, dict):
        raise ValueError('Invalid pagination')
    complete = not bool(pagination.get('next'))
    seen = set()
    records = []
    for feature in features:
        if not isinstance(feature, dict) or feature.get('type') != 'Feature' or not isinstance(feature.get('properties'), dict):
            raise ValueError('Invalid feature')
        record_id = _string(feature['properties'].get('id') or feature.get('id'), required=True) if feed_id == 'nws_alerts' else _string(feature.get('id'), required=True)
        if feed_id == 'nws_alerts' and record_id.startswith('https://api.weather.gov/alerts/'):
            record_id = record_id[len('https://api.weather.gov/alerts/'):]
        if record_id in seen:
            raise ValueError('Duplicate source identifier')
        seen.add(record_id)
        record, valid_coverage = (_nws(feature) if feed_id == 'nws_alerts' else _usgs(feature))
        complete = complete and valid_coverage
        if record:
            records.append(record)
    return tuple(records), complete
