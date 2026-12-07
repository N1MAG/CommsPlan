"""Conservative positive aviation-impact vocabulary; no issuer-only routing."""
import re

_IMPACT = re.compile(r'\b(?:ground stop|gnd stop|FAA\s+(?:halted|ordered|stopped|suspended)|FAA\s+telecom\s+disruption|(?:US\s+)?flights?\s+(?:order(?:ed)?\s+not\s+to\s+fly|cancelled|canceled|delayed)|air traffic\s+(?:disruption|outage))\b',re.I)


def aviation_impact(text):
    for match in _IMPACT.finditer(text):
        prefix=re.split(r'[.!?;\n]',text[:match.start()])[-1]
        if re.search(r'\b(?:no|not|without|unconfirmed|denied)\b[^,;.!?]{0,45}$',prefix,re.I):
            continue
        return True
    return False
