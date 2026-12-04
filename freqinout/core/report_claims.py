"""Conservative report-only claim consolidation; no similarity-based fact deletion."""
from __future__ import annotations
import re, unicodedata
from freqinout.core.operator_report_policy import _spans


def sectioned(snapshot):
    return (snapshot.item_diagnostics.get('operator_report_v1') or {}).get('version',0)>=3


def claims(text):
    # Only the explicit routing introducer has an unambiguous boundary.
    # Uppercase words after it can be the actual forecast, not a title.
    text=re.sub(r'^QST\s+[^/]+//\s*','',text)
    return tuple(text[a:b].strip() for a,b in _spans(text) if text[a:b].strip())


def key(text):
    text=unicodedata.normalize('NFKC',text).casefold()
    # A valid thousands separator and brackets around an exact grid do not
    # alter meaning. Percent/approximation/sign/date/range markers do.
    text=re.sub(r'\b\d{1,3}(?:[ ,]\d{3})+\b',lambda m:re.sub('[ ,]','',m[0]),text)
    text=re.sub(r'\[([a-r]{2}\d{2}(?:[a-x]{2})?)\]',r'\1',text)
    return tuple(re.findall(r"""\d+(?:[./:]\d+)*|[^\W\d_]+|[^\w\s.,;!?]""",text))


def consolidate(frames):
    """Exact normalized clauses share prose; additions retain their own support.

    Similar words alone never discard a claim. Grouping is limited to overlap
    within a category/context; unique and conflicting clauses stay visible.
    """
    result=[]
    for frame in frames:
        if frame['computed']:
            result.append(frame);continue
        units=claims(frame['text'])
        identities=[key(t) for t in units]
        candidates=[f for f in result if not f['computed'] and
            f['partition']==frame['partition'] and f['category']==frame['category'] and
            any(len(k)>=8 and not re.match(r'(?i)^(?:No |Without |Cause |Authorities |Defendant |Investigation )',t) and k in {key(c['text']) for c in f['claims']} for t,k in zip(units,identities))]
        if candidates:
            target=candidates[0]
        else:
            target=dict(frame);target['claims']=[];target['entry_ids']=();target['source_spans']=()
            result.append(target)
        for text,k in zip(units,identities):
            claim=next((c for c in target['claims'] if key(c['text'])==k),None)
            if claim is None:
                claim={'text':text,'entry_ids':()};target['claims'].append(claim)
            claim['entry_ids']=tuple(dict.fromkeys((*claim['entry_ids'],*frame['entry_ids'])))
        target['entry_ids']=tuple(dict.fromkeys((*target['entry_ids'],*frame['entry_ids'])))
        target['source_spans']=tuple(dict.fromkeys((*target['source_spans'],*frame['source_spans'])))
        target['source_detail']=True
        target['text']=' '.join(c['text'] for c in target['claims'])
        # Stable semantic identity includes individual claim support, rather
        # than making the shorter receipt evidence for an added assertion.
        import hashlib,json
        target['fact_key']=hashlib.sha256(json.dumps(target['claims'],sort_keys=True).encode()).hexdigest()
    return result


def finding_lines(text, *, sections=False):
    """Yield (topic, wording, finding ID, original line)."""
    for line in text.splitlines():
        if sections:
            m=re.fullmatch(r'(.+) \[(F\d+)\]',line)
            if m:yield '',m[1],m[2],line
        else:
            m=re.fullmatch(r'([^:\n]+): (.+) \[(F\d+)\]',line)
            if m:yield m[1],m[2],m[3],line
