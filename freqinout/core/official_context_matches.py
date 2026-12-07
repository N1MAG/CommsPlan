"""Conservative official-context candidates; warning != observed consequences."""
from __future__ import annotations

import math
import re
import time

from freqinout.core.intelligence_incidents import normalize_identity, digest
from freqinout.core.official_context import CONTRACTS, official_record


def _ring_contains(ring, lon, lat):
    # Shift dateline-crossing rings into one longitude interval.
    if max(p[0] for p in ring)-min(p[0] for p in ring)>180:
        ring=[[(p[0]+360)%360,p[1]] for p in ring]; lon=(lon+360)%360
    inside=False
    for a,b in zip(ring,ring[1:]):
        ax,ay=a[:2]; bx,by=b[:2]
        cross=(lon-ax)*(by-ay)-(lat-ay)*(bx-ax)
        if abs(cross)<1e-10 and min(ax,bx)<=lon<=max(ax,bx) and min(ay,by)<=lat<=max(ay,by):
            return True
        if (ay>lat)!=(by>lat) and lon<(bx-ax)*(lat-ay)/(by-ay)+ax:
            inside=not inside
    return inside


def _polygon_contains(polygon, lon, lat):
    return bool(polygon and _ring_contains(polygon[0],lon,lat)
                and not any(_ring_contains(hole,lon,lat) for hole in polygon[1:]))


def _point(value):
    if value is None: return None
    if not isinstance(value,dict) or value.get('basis')!='analyst_reviewed_event_location':
        raise ValueError('Use an explicitly reviewed event location, not sender position')
    if any(isinstance(value.get(k),bool) for k in ('latitude','longitude','uncertainty_km')):
        raise ValueError('Event coordinates must be finite numbers')
    lat,lon,radius=(float(value[k]) for k in ('latitude','longitude','uncertainty_km'))
    if not all(math.isfinite(v) for v in (lat,lon,radius)) or not -90<=lat<=90 or not -180<=lon<=180 or not 0<=radius<=25:
        raise ValueError('Event point/uncertainty is outside supported bounds')
    return lat,lon,radius


def _distance_km(lat1,lon1,lat2,lon2):
    a,b=math.radians(lat1),math.radians(lat2)
    dlat=b-a; dlon=math.radians(lon2-lon1)
    h=math.sin(dlat/2)**2+math.cos(a)*math.cos(b)*math.sin(dlon/2)**2
    return 6371*2*math.asin(min(1,math.sqrt(h)))


def _specific_text_place(place):
    from freqinout.core.message_intelligence_items import _STATES,_STATE_NAMES
    bits=[part.strip().upper() for part in place.split(',')]
    return bool(len(bits)>=2 and bits[0] not in _STATES and bits[0] not in _STATE_NAMES
                and bits[0] not in {'USA','US','UNITED STATES','CANADA','MEXICO','UNKNOWN'} and len(bits[0])>2)


def match_official_context(identity, cache, record_id, *, reviewed_point=None,
                           claim_type='context', source_text='', traffic_partition='normal', now=None):
    """Return one transparent candidate/abstention, never change incident state."""
    now=time.time() if now is None else float(now)
    identity=normalize_identity(identity)
    base={'eligible':False,'record_id':record_id,'feed_id':cache['feed_id'],'supports':[],
          'does_not_support':['injuries','outages','damage','evacuation_compliance'],
          'radio_lead_seconds':None,'radio_lead_reason':'Comparable proven first-acquisition/publication history is unavailable.'}
    def reject(reason): return dict(base,reason=reason)
    if traffic_partition!='normal': return reject('Public actual-event context cannot confirm exercise/test traffic.')
    age=now-float(cache.get('checked_ts',0))
    if cache.get('health')!='healthy' or not cache.get('usable') or not 0<=age<=CONTRACTS[cache['feed_id']]['fresh_seconds']:
        return reject('Official cache is stale, unavailable or not a qualified direct acquisition.')
    rows=[r for r in cache['records'] if r['record']['record_id']==record_id]
    if len(rows)!=1: return reject('Official source record is unavailable or ambiguous.')
    row=rows[0]; record=official_record(row['record'])
    base.update(record_revision=record.revision,attribution=record.attribution,source_url=record.source_url,
                review_status=record.review_status,event_start=record.event_start,event_end=record.event_end)
    if row['revision']!=record.revision or not row['usable'] or record.cancelled or record.traffic_context!='real':
        return reject('Cancelled, test, incomplete or unavailable official record cannot support a claim.')
    if (record.expires_ts and record.expires_ts<=now) or record.updated_ts>now or record.published_ts>now:
        return reject('Official product is expired or its publication clock is inconsistent.')
    hazard=identity['hazard'].casefold().strip().replace(' ','_')
    aliases={'quake':'earthquake','hurricane':'tropical','tropical_storm':'tropical','wildfire':'fire'}
    hazard=aliases.get(hazard,hazard)
    related_fire=hazard=='fire' and record.hazard=='fire_weather'
    if record.hazard=='unknown' or (hazard!=record.hazard and not related_fire):
        return reject('Hazard types do not establish relevant context.')
    if not identity['event_start'] or not identity['event_end'] or not record.event_start:
        return reject('Event window is unknown; receipt time cannot substitute for event time.')
    end=record.event_end or record.expires_ts
    if not end or end<identity['event_start'] or record.event_start>identity['event_end']:
        return reject('Reported event windows do not overlap.')
    point=_point(reviewed_point)
    geography=''
    distance=None
    if point and record.geometry:
        lat,lon,uncertainty=point
        geometry=record.geometry; coords=geometry['coordinates']
        if geometry['type']=='Polygon' and _polygon_contains(coords,lon,lat): geography='reviewed event point within product area'
        elif geometry['type']=='MultiPolygon' and any(_polygon_contains(p,lon,lat) for p in coords): geography='reviewed event point within product area'
        elif geometry['type']=='Point':
            distance=_distance_km(lat,lon,coords[1],coords[0])
            if distance<=25+uncertainty: geography='near reviewed event location; shared incident identity remains unconfirmed'
    if not geography and _specific_text_place(identity['place']):
        norm=lambda value:' '.join(value.casefold().split())
        if any(norm(identity['place'])==norm(area) for area in record.areas): geography='exact specific source area label'
    if not geography: return reject('Specific event geography is not established; state-only/sender locations are insufficient.')
    base['geography_basis']=geography
    if record.kind in {'warning','watch','advisory','notice'}:
        if claim_type not in {'context','forecast_context'}:
            return reject('A forecast/warning cannot verify observed damage, injuries, outages or compliance.')
        return dict(base,eligible=True,relation='forecast_context' if record.kind!='notice' else 'official_notice_context',
                    supports=['hazard_forecast'] if record.kind!='notice' else [],
                    reason='Related official context only; not independent verification of reported consequences.')
    if claim_type in {'context','observed_event_context'}:
        return dict(base,eligible=True,relation='observed_event_context',supports=['nearby_recorded_event'],
                    reason='An official event was recorded nearby in the stated window; shared identity/consequences remain unconfirmed.')
    allowed={'event_occurrence','magnitude','event_location','event_time'}
    if claim_type not in allowed: return reject('This official source does not establish the requested consequence claim.')
    if claim_type!='event_occurrence':
        return reject('Attribute values have not been extracted and reconciled; this adapter supports event occurrence or context only.')
    exact_id=(identity['id_namespace'].casefold() in {'usgs','earthquake.usgs.gov'}
        and identity['explicit_id'].casefold()==record.record_id.casefold()
        and re.search(r'(?<!\w)'+re.escape(record.record_id)+r'(?!\w)',source_text,re.I))
    if not exact_id: return reject('Direct event support needs the exact official event ID in reviewed source evidence.')
    clauses=[part for part in re.split(r'[\n;]|(?<=[.!?])\s+',source_text)
             if re.search(r'(?<!\w)'+re.escape(record.record_id)+r'(?!\w)',part,re.I)]
    uncertain=r'\b(?:not|no|never|denied|neither|without|may|might|possible|unconfirmed|unverified|reportedly|allegedly|expected|forecast|scenario|exercise|test|correction|retracted)\b'
    if not clauses or any('?' in part or re.search(uncertain,part,re.I) for part in clauses):
        return reject('Negated, uncertain or corrected event attribution is context only.')
    if not any(re.search(r'\b(?:earthquake|quake)\b',part,re.I)
               and (re.search(r'\b(?:occurred|recorded|detected|reported)\b',part,re.I)
                    or re.match(r'\s*(?:USGS\s+)?(?:earthquake|quake)\b',part,re.I)) for part in clauses):
        return reject('The source does not make a clear affirmative occurrence assertion for this event ID.')
    if distance is not None and distance>max(1,point[2]):
        return reject('Nearby geography alone is insufficient for direct event support.')
    return dict(base,eligible=True,relation='direct_event_attribute_support',supports=[claim_type],
                reason='Exact event identity, geography, time and source type support this event attribute only; consequences remain unverified.')


def radio_lead_seconds(*, radio_first_ts, official_first_publication_ts,
                       radio_first_proven=False, publication_first_proven=False, clocks_comparable=False):
    if any(v is not True for v in (radio_first_proven,publication_first_proven,clocks_comparable)):
        return None
    if not all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and v>0 for v in (radio_first_ts,official_first_publication_ts)):
        return None
    return official_first_publication_ts-radio_first_ts


def validate_official_association(conn, state, member, payload, *, now=None):
    from freqinout.core.official_context import cache_view
    import json
    import sqlite3
    now=time.time() if now is None else now
    if set(payload)-{'feed_id','record_id','record_revision','claim_type','reviewed_point'}:
        raise ValueError('Unknown official association field')
    cursor=conn.execute('SELECT * FROM intelligence_official_feeds WHERE feed_id=?',(payload['feed_id'],))
    row=cursor.fetchone()
    if not row: raise ValueError('Official source cache is unavailable')
    data=dict(row) if isinstance(row,sqlite3.Row) else dict(zip((c[0] for c in cursor.description),row))
    cache=cache_view(data,now=now)
    candidate=match_official_context(state['identity'],cache,payload['record_id'],
        reviewed_point=payload.get('reviewed_point'),claim_type=payload['claim_type'],
        source_text=member['evidence']['text'],traffic_partition=state['partition'],now=now)
    if not candidate['eligible']:
        raise ValueError(candidate['reason'])
    if candidate['record_revision']!=payload['record_revision']:
        raise ValueError('Official product changed; reload and review its current version')
    return dict(payload,relation=candidate['relation'],supports=candidate['supports'],
        attribution=candidate['attribution'],source_url=candidate['source_url'],
        review_status=candidate['review_status'],incident_identity_hash=digest(state['identity']),
        affected_scope=member['scope'])
