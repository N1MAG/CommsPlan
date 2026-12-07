"""Immutable report revisions; never writes a traffic/source database."""
from __future__ import annotations

import hashlib
import json
import sys
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from freqinout.core.traffic_summary import (
    REPORT_MARKER, SummarySnapshot, protected_counts, render_summary,
    snapshot_dict, snapshot_digest, snapshot_from_dict,
)


def validate_review(snapshot: SummarySnapshot, text: str, excluded_ids=(), *,
                    report_kind: str = "legacy", target_minutes: float | None = None, coverage_mode: str = "complete", operator_notes: str = "", rf_style: str = "standard") -> None:
    if snapshot.schema_version not in (1,2,3,4,5,6,7):
        raise ValueError("Unsupported report snapshot format")
    if snapshot.content_hash != snapshot_digest(snapshot):
        raise ValueError("Report snapshot has changed. Generate or load a verified snapshot.")
    if snapshot.schema_version >= 4:
        from freqinout.core.traffic_summary import validate_frozen_facts
        validate_frozen_facts(snapshot)
        if snapshot.schema_version>=5:
            from freqinout.core.traffic_summary_narrative_v1 import validate_narrative_ledger
            validate_narrative_ledger(snapshot)
        if snapshot.schema_version==6:
            from freqinout.core.traffic_summary_incidents_v1 import validate_incident_context
            validate_incident_context(snapshot)
        if snapshot.schema_version==7:
            from freqinout.core.traffic_summary_products_v1 import validate_product_context
            validate_product_context(snapshot)
    expected = render_summary(snapshot, excluded_ids=excluded_ids, report_kind=report_kind, target_minutes=target_minutes, coverage_mode=coverage_mode, notes=operator_notes,rf_style=rf_style)
    _validate_review_text(snapshot,text,expected,report_kind,rf_style=rf_style,target_minutes=target_minutes)


def _validate_review_text(snapshot,text,expected,report_kind,*,rf_style="standard",target_minutes=None):
    """Validate one edited output against an already verified rendering."""
    from freqinout.core.impact_report_policy import enabled as impact_enabled
    if report_kind=='detailed' and impact_enabled(snapshot) and text!=expected:
        raise ValueError('Keep the generated Detailed evidence companion intact; edit operator notes in the report builder.')
    if report_kind in ('rf','legacy'):
        from freqinout.core.impact_report_policy import validate_computed_text
        validate_computed_text(snapshot,text,expected,target_minutes=target_minutes)
    if not text.strip() or len(text.encode("utf-8")) > 4 * 1024 * 1024:
        raise ValueError("Report narrative must be nonempty and smaller than 4 MiB.")
    concise = rf_style in {'concise','concise-v2'} and report_kind in {'rf','legacy'}
    if concise and any(line in {'[COMPUTED COUNTS]','[/COMPUTED COUNTS]'} for line in text.splitlines()):
        raise ValueError('Concise RF counts are retained in Detailed; do not add a calculated-count block')
    if concise and [line for line in text.splitlines() if line.startswith('SOURCE DETAIL —')] != [line for line in expected.splitlines() if line.startswith('SOURCE DETAIL —')]:
        raise ValueError('Keep concise source-detail references intact')
    if not concise and protected_counts(text) != protected_counts(expected):
        raise ValueError("Calculated counts were edited. Change evidence inclusion and regenerate counts before saving or staging.")
    if [line for line in text.splitlines() if line.startswith(('Reporting stations, latest within selected period — ', 'STATUS SOURCE RECORDS — ', 'Status source '))] != [line for line in expected.splitlines() if line.startswith(('Reporting stations, latest within selected period — ', 'STATUS SOURCE RECORDS — ', 'Status source '))]:
        raise ValueError('Keep calculated reported station status intact; change evidence inclusion and regenerate')
    marker = REPORT_MARKER + snapshot.report_id
    if len(re.findall(r"(?m)^" + re.escape(marker) + r"$", text)) != 1:
        raise ValueError("Keep the report identity/lineage marker intact.")
    if snapshot.schema_version >= 4:
        from freqinout.core.traffic_report_privacy import public_report_text
        if public_report_text(text)!=text:
            raise ValueError("Remove private paths or secrets before saving or staging this report")
        if snapshot.schema_version>=5 and report_kind in {'rf','legacy'}:
            from freqinout.core.report_claims import finding_lines,sectioned
            actual=[(t,b,f) for t,b,f,_ in finding_lines(text,sections=sectioned(snapshot))]
            wanted=[(t,b,f) for t,b,f,_ in finding_lines(expected,sections=sectioned(snapshot))]
            if [(t,f) for t,body,f in actual]!=[(t,f) for t,body,f in wanted] or any(not re.search(r'\w',body) for t,body,f in actual):
                raise ValueError('Keep narrative finding identities and substantive developments intact')
        pattern=r'(?m)^- (F\d+) ([^\n:]+): '
        if any(not re.search(r'\w',line.split(': ',1)[1]) for line in text.splitlines() if re.match(r'^- F\d+ [^:]+: ',line)):
            raise ValueError('Keep a nonempty factual lead for every included finding')
        if re.findall(pattern,text)!=re.findall(pattern,expected):
            raise ValueError('Keep finding identities and coverage intact; change evidence inclusion to remove findings')
        if report_kind=='detailed' and [line for line in text.splitlines() if re.match(r'^- F\d+ ',line)] != [line for line in expected.splitlines() if re.match(r'^- F\d+ ',line)]:
            raise ValueError('Keep calculated finding/source references intact')
        for prefix in ('EXTENDED — exceeds target:', 'Received claims; unverified.'):
            if [line for line in text.splitlines() if line.startswith(prefix)] != [line for line in expected.splitlines() if line.startswith(prefix)]:
                raise ValueError('Keep report coverage and attribution notices intact')
        if snapshot.schema_version==6:
            for prefix in ('BASELINE —','Compared with accepted brief','Acceptance signer','Analyst review as of','Unknown receipt time:'):
                if [line for line in text.splitlines() if line.startswith(prefix)] != [line for line in expected.splitlines() if line.startswith(prefix)]:
                    raise ValueError('Keep frozen incident comparison, timing and coverage notices intact')
        if snapshot.schema_version==7:
            # Editing analyst judgment must use its reviewed revision workflow;
            # prose edits cannot relabel that judgment as source evidence.
            prefixes=('PRODUCT SCOPE —','COVERAGE / LIMITATION —','ACCEPTED ANALYST JUDGMENTS —',
                      'ASSESSMENT A','Analyst BLUF:','Analyst Trend:','Analyst Agreement / conflicts:',
                      'Analyst Information gaps:','Analyst Guidance:', 'No accepted assessment with complete',
                      'EVIDENCE QUALITY —','QUALITY AS OF —','Quality limitation:','REPORTED REQUESTS —','Reported request [')
            if [l for l in text.splitlines() if l.startswith(prefixes)] != [l for l in expected.splitlines() if l.startswith(prefixes)]:
                raise ValueError('Keep frozen analyst judgments, citations and handling limitations intact')
            if [l for l in text.splitlines() if l.startswith('Unknown receipt time:')] != [l for l in expected.splitlines() if l.startswith('Unknown receipt time:')]:
                raise ValueError('Keep unknown receipt coverage disclosures intact')
    if snapshot.schema_version >= 2 or report_kind != "legacy":
        if snapshot.station_callsign and not re.fullmatch(r"(?=[A-Z0-9/]*[A-Z])(?=[A-Z0-9/]*[0-9])[A-Z0-9/]{3,32}", snapshot.station_callsign):
            raise ValueError("The report station callsign is invalid. Generate a new report.")
        if snapshot.schema_version>=4:
            header=expected.split(marker,1)[0]+marker+"\n"
        else:
            header = expected.split("[COMPUTED COUNTS]", 1)[0]
        if not text.startswith(header):
            raise ValueError("Keep the station callsign, report identity and period intact.")
        footer = "end report de " + (snapshot.station_callsign or "Unknown")
        if text.rstrip().splitlines()[-1] != footer or text.splitlines().count(footer) != 1:
            raise ValueError("Keep the station callsign end-report line intact.")
        count_pattern = r"(?m)^- (F\d+) [^\n:]+: (\d+) (?:reports?|items?);"
        expected_counts = dict(re.findall(count_pattern, expected))
        actual_counts = re.findall(count_pattern, text)
        if len({key for key, _ in actual_counts}) != len(actual_counts):
            raise ValueError("A finding count identity was repeated.")
        for key, count in actual_counts:
            if expected_counts.get(key) != count:
                raise ValueError("A finding report count was edited. Change evidence inclusion to recalculate counts.")
        for line in text.splitlines():
            if re.match(r"^- .*?: \d+ (?:reports?|items?);", line) and not re.match(count_pattern.removeprefix("(?m)"), line):
                raise ValueError("Keep finding count identities intact or remove the complete finding when editing prose.")
        if report_kind == "rf":
            for prefix in ("Routine/other traffic:", "Additional detail:"):
                expected_line = next((line for line in expected.splitlines() if line.startswith(prefix)), None)
                actual_lines = [line for line in text.splitlines() if line.startswith(prefix)]
                if actual_lines != ([expected_line] if expected_line is not None else []):
                    raise ValueError("Keep calculated RF coverage counts intact. Change evidence inclusion to recalculate.")
        return
    # Header identity and interval remain structured as well as the totals.
    before = expected.split("Generated UTC:", 1)[0]
    if not text.startswith(before):
        raise ValueError("Keep the report identity, scope and receipt period intact. Edit the narrative below the counts.")


def require_editorial_review(snapshot,text,excluded_ids=(),*,report_kind='rf',target_minutes=None,coverage_mode='complete',editorial_review_hash='',operator_notes='',rf_style='standard'):
    """Changed factual wording needs exact, source-linked human acceptance."""
    if snapshot.schema_version<4:return
    expected=render_summary(snapshot,excluded_ids=excluded_ids,report_kind=report_kind,target_minutes=target_minutes,coverage_mode=coverage_mode,notes=operator_notes,rf_style=rf_style)
    if text==expected:return
    from freqinout.core.traffic_summary import reviewed_text_hash
    if editorial_review_hash!=reviewed_text_hash(snapshot,text):
        raise ValueError('Review edited factual wording against its source references for this exact text before export or staging')


def _report_io_path(path: str | Path) -> Path:
    """Use extended Windows paths without requiring a machine-wide policy change."""
    value = Path(path).expanduser()
    if sys.platform != "win32":
        return value
    rendered = str(value)
    if rendered.startswith("\\\\?\\"):
        return value
    rendered = os.path.abspath(value)
    if rendered.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + rendered[2:])
    return Path("\\\\?\\" + rendered)


def _report_display_path(path: Path) -> Path:
    """Keep saved paths portable/readable outside the filesystem boundary."""
    rendered = str(path)
    if sys.platform == "win32":
        if rendered.casefold().startswith("\\\\?\\unc\\"):
            return Path("\\\\" + rendered[8:])
        if rendered.startswith("\\\\?\\") and len(rendered) >= 7 and rendered[4].isalpha() and rendered[5:7] == ":\\":
            return Path(rendered[4:])
    return path


def _atomic_bytes(path: Path, data: bytes) -> None:
    """Exclusive publication; identical retry succeeds without another file."""
    path = _report_io_path(path)
    if path.is_symlink():
        raise ValueError("Report files cannot be symbolic links.")
    if path.exists():
        if path.read_bytes() != data:
            raise FileExistsError("An existing report artifact has different content.")
        return
    fd, name = tempfile.mkstemp(prefix=".summary-", dir=str(path.parent))
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise
        except OSError:
            # Exclusive creation is still no-overwrite on filesystems without links.
            try:
                with path.open("xb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError:
                if path.read_bytes() != data:
                    raise
    finally:
        temporary.unlink(missing_ok=True)


def revision_content(snapshot: SummarySnapshot, edited_text: str, excluded_ids=()) -> tuple[bytes, str]:
    if snapshot.schema_version >= 4:
        raise ValueError("Save current reports as an RF/Detailed bundle with every continuation")
    excluded = tuple(sorted(set(excluded_ids)))
    validate_review(snapshot, edited_text, excluded)
    data = {"format": "commsplan-traffic-summary", "version": 1,
            "snapshot": snapshot_dict(snapshot), "edited_text": edited_text,
            "excluded_ids": excluded}
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    return payload, hashlib.sha256(payload).hexdigest()


def save_summary_revision(report_root: str | Path, snapshot: SummarySnapshot, edited_text: str,
                          *, excluded_ids=(), intelligence_db_path='') -> Path:
    if snapshot.schema_version==7:
        from freqinout.core.traffic_summary_products_v1 import verify_product_current
        verify_product_current(intelligence_db_path, snapshot)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", snapshot.report_id):
        raise ValueError("Invalid report identity.")
    payload, digest = revision_content(snapshot, edited_text, excluded_ids)
    root = _report_io_path(report_root).resolve()
    directory = root / snapshot.report_id
    if directory.is_symlink() or not directory.resolve().is_relative_to(root):
        raise ValueError("Report revision directory leaves persistent report storage.")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (digest + ".json")
    _atomic_bytes(path, payload)
    _atomic_bytes(directory / (digest + ".txt"), edited_text.encode("utf-8"))
    return _report_display_path(path)


def _load_legacy_revision(path: str | Path) -> tuple[SummarySnapshot, str, tuple[str, ...]]:
    source = _report_io_path(path)
    if source.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("Report draft is too large.")
    raw = source.read_bytes()
    data = json.loads(raw)
    if data.get("format") != "commsplan-traffic-summary" or data.get("version") != 1:
        raise ValueError("Unsupported report draft format.")
    snapshot = snapshot_from_dict(data["snapshot"])
    text = data["edited_text"]
    excluded = tuple(data["excluded_ids"])
    validate_review(snapshot, text, excluded)
    _, digest = revision_content(snapshot, text, excluded)
    if source.stem != digest:
        raise ValueError("Report revision integrity check failed.")
    return snapshot, text, excluded


@dataclass(frozen=True)
class SummaryBundle:
    snapshot: SummarySnapshot
    rf_text: str
    detailed_text: str
    target_minutes: float = 3
    excluded_ids: tuple[str, ...] = ()
    active_kind: str = "rf"
    coverage_mode: str = "complete"
    continuations: tuple[str, ...] = ()
    operator_notes: str = ""
    rf_style: str = "standard"


def _bundle_content(snapshot, rf_text, detailed_text, *, target_minutes=None,
                    excluded_ids=(), active_kind="rf", coverage_mode="complete", continuations=(), operator_notes="", rf_style="standard"):
    from freqinout.core.traffic_summary_concise import validate_rf_style
    validate_rf_style(snapshot,rf_style)
    if target_minutes is None:
        target_minutes=1.5 if snapshot.schema_version>=4 else 3
    if snapshot.schema_version >= 4:
        return _bundle_v3_content(snapshot,rf_text,detailed_text,target_minutes=target_minutes,excluded_ids=excluded_ids,active_kind=active_kind,coverage_mode=coverage_mode,continuations=continuations,operator_notes=operator_notes,rf_style=rf_style)
    if coverage_mode != "complete" or continuations or operator_notes:
        raise ValueError("Historical reports do not support the new editorial policy")
    if type(target_minutes) is not int or target_minutes not in (3, 5, 10):
        raise ValueError("Choose a 3, 5 or 10 minute MFSK32 planning target.")
    if active_kind not in {"rf", "detailed"}:
        raise ValueError("Choose RF Brief or Detailed Report.")
    excluded = tuple(sorted(set(excluded_ids)))
    for kind, text in (("rf", rf_text), ("detailed", detailed_text)):
        validate_review(snapshot, text, excluded, report_kind=kind, target_minutes=target_minutes)
    data = {"format": "commsplan-traffic-summary", "version": 2,
            "snapshot": snapshot_dict(snapshot), "rf_text": rf_text,
            "detailed_text": detailed_text, "target_minutes": target_minutes,
            "excluded_ids": excluded, "active_kind": active_kind}
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    return payload, hashlib.sha256(payload).hexdigest()


def _bundle_v3_content(snapshot,rf_text,detailed_text,*,target_minutes,excluded_ids,active_kind,coverage_mode,continuations,operator_notes,rf_style="standard"):
    if type(target_minutes) not in (int,float) or target_minutes not in (1.5,3,5,10):
        raise ValueError('Choose Quick 90 seconds, 3, 5 or 10 minutes')
    if coverage_mode not in {'complete','overview'}:
        raise ValueError('Choose complete coverage or overview with continuations')
    from freqinout.core.traffic_summary_brief import render_brief
    from freqinout.core.traffic_summary import validate_frozen_facts
    if snapshot.schema_version not in (4,5,6,7):
        raise ValueError('Unsupported current report snapshot format')
    if snapshot.content_hash!=snapshot_digest(snapshot):
        raise ValueError('Report snapshot has changed; load a verified snapshot')
    validate_frozen_facts(snapshot)
    if snapshot.schema_version>=5:
        from freqinout.core.traffic_summary_narrative_v1 import validate_narrative_ledger
        validate_narrative_ledger(snapshot)
    if snapshot.schema_version==6:
        from freqinout.core.traffic_summary_incidents_v1 import validate_incident_context
        validate_incident_context(snapshot)
    if snapshot.schema_version==7:
        from freqinout.core.traffic_summary_products_v1 import validate_product_context
        validate_product_context(snapshot)
    result=render_brief(snapshot,target_minutes=target_minutes,excluded_ids=excluded_ids,coverage_mode=coverage_mode,notes=operator_notes,rf_style=rf_style)
    continuations=tuple(continuations)
    if len(continuations)!=len(result.continuations):
        raise ValueError('Keep every critical continuation in the report bundle')
    kinds={'rf','detailed',*(f'continuation:{n}' for n in range(1,len(continuations)+1))}
    if active_kind not in kinds:
        raise ValueError('Choose an available report output')
    excluded=tuple(sorted(set(excluded_ids)))
    expected_detailed=render_summary(snapshot,report_kind='detailed',excluded_ids=excluded,notes=operator_notes)
    outputs=[('rf',rf_text,result.text),('detailed',detailed_text,expected_detailed)]
    outputs.extend((f'continuation:{n}',text,expected) for n,(text,expected) in enumerate(zip(continuations,result.continuations),1))
    for kind,text,expected in outputs:
        _validate_review_text(snapshot,text,expected,kind,rf_style=rf_style,target_minutes=target_minutes)
    if sum(len(t.encode('utf-8')) for t in (rf_text,detailed_text,*continuations))>4*1024*1024:
        raise ValueError('Report pair and continuations exceed 4 MiB; narrow the period or filters')
    data={'format':'commsplan-traffic-summary','version':6 if snapshot.schema_version==7 else 5 if snapshot.schema_version==6 else 4 if snapshot.schema_version==5 else 3,'snapshot':snapshot_dict(snapshot),
          'rf_text':rf_text,'detailed_text':detailed_text,'target_minutes':target_minutes,
          'excluded_ids':excluded,'active_kind':active_kind,'coverage_mode':coverage_mode,'continuations':continuations}
    if rf_style != 'standard':
        data.update(version=8 if rf_style=='concise-v2' else 7,rf_style=rf_style)
    if operator_notes:
        data['operator_notes']=operator_notes
    payload=json.dumps(data,ensure_ascii=False,sort_keys=True,indent=2).encode('utf-8')
    return payload,hashlib.sha256(payload).hexdigest()


def save_summary_bundle(report_root, snapshot, rf_text, detailed_text, *,
                        target_minutes=None, excluded_ids=(), active_kind="rf", coverage_mode="complete", continuations=(), operator_notes="", intelligence_db_path='', rf_style="standard") -> Path:
    if snapshot.schema_version==7:
        from freqinout.core.traffic_summary_products_v1 import verify_product_current
        verify_product_current(intelligence_db_path, snapshot)
    payload, digest = _bundle_content(snapshot, rf_text, detailed_text,
        target_minutes=target_minutes, excluded_ids=excluded_ids, active_kind=active_kind, coverage_mode=coverage_mode, continuations=continuations, operator_notes=operator_notes,rf_style=rf_style)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", snapshot.report_id):
        raise ValueError("Invalid report identity.")
    root = _report_io_path(report_root).resolve()
    directory = root / snapshot.report_id
    if directory.is_symlink() or not directory.resolve().is_relative_to(root):
        raise ValueError("Report revision directory leaves persistent report storage.")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (digest + ".json")
    _atomic_bytes(path, payload)
    _atomic_bytes(directory / (digest + ".rf.txt"), rf_text.encode("utf-8"))
    _atomic_bytes(directory / (digest + ".detailed.txt"), detailed_text.encode("utf-8"))
    for number,text in enumerate(continuations,1):
        _atomic_bytes(directory / (digest + f".continuation-{number}.txt"), text.encode("utf-8"))
    return _report_display_path(path)


def load_summary_bundle(path) -> SummaryBundle:
    source = _report_io_path(path)
    if source.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("Report draft is too large.")
    data = json.loads(source.read_bytes())
    if data.get("format") != "commsplan-traffic-summary":
        raise ValueError("Unsupported report draft format.")
    if data.get("version") == 1:
        snapshot, text, excluded = _load_legacy_revision(path)
        return SummaryBundle(snapshot, text, text, 3, excluded, "legacy")
    if data.get("version") not in (2,3,4,5,6,7,8):
        raise ValueError("Unsupported report draft format.")
    snapshot = snapshot_from_dict(data["snapshot"])
    bundle = SummaryBundle(snapshot, data["rf_text"], data["detailed_text"],
                           data["target_minutes"], tuple(data["excluded_ids"]), data["active_kind"],data.get("coverage_mode","complete"),tuple(data.get("continuations",())),data.get("operator_notes",""),data.get("rf_style","standard"))
    expected_bundle_version=6 if snapshot.schema_version==7 else 5 if snapshot.schema_version==6 else 4 if snapshot.schema_version==5 else 3 if snapshot.schema_version==4 else 2
    if data["version"]==8:
        if bundle.rf_style != "concise-v2":raise ValueError("Concise2 bundle requires its recorded RF style")
        expected_bundle_version=8
    elif data["version"]==7:
        if bundle.rf_style != "concise":raise ValueError("Concise bundle requires its recorded RF style")
        expected_bundle_version=7
    elif "rf_style" in data:
        raise ValueError("Historical bundle cannot change its RF rendering style")
    if data["version"]!=expected_bundle_version:
        raise ValueError("Report bundle policy and snapshot format disagree")
    if data["version"]==2 and any(k in data for k in ("coverage_mode","continuations","operator_notes")):
        raise ValueError("Historical bundle contains unprotected editorial fields")
    _, digest = _bundle_content(snapshot, bundle.rf_text, bundle.detailed_text,
        target_minutes=bundle.target_minutes, excluded_ids=bundle.excluded_ids,
        active_kind=bundle.active_kind, coverage_mode=bundle.coverage_mode, continuations=bundle.continuations,operator_notes=bundle.operator_notes,rf_style=bundle.rf_style)
    if source.stem != digest:
        raise ValueError("Report revision integrity check failed.")
    return bundle


def load_summary_revision(path) -> tuple[SummarySnapshot, str, tuple[str, ...]]:
    bundle = load_summary_bundle(path)
    if bundle.active_kind.startswith("continuation:"):
        text = bundle.continuations[int(bundle.active_kind.partition(":")[2])-1]
    else:
        text = bundle.detailed_text if bundle.active_kind == "detailed" else bundle.rf_text
    return bundle.snapshot, text, bundle.excluded_ids


def export_summary_text(path, snapshot, text, *, report_kind="rf", target_minutes=None,
                        excluded_ids=(), coverage_mode="complete", editorial_review_hash="",operator_notes="",intelligence_db_path='',rf_style="standard") -> Path:
    if snapshot.schema_version==7:
        from freqinout.core.traffic_summary_products_v1 import verify_product_current
        verify_product_current(intelligence_db_path, snapshot)
    require_editorial_review(snapshot,text,excluded_ids,report_kind=report_kind,target_minutes=target_minutes,coverage_mode=coverage_mode,editorial_review_hash=editorial_review_hash,operator_notes=operator_notes,rf_style=rf_style)
    validate_review(snapshot, text, excluded_ids, report_kind=report_kind, target_minutes=target_minutes,coverage_mode=coverage_mode,operator_notes=operator_notes,rf_style=rf_style)
    destination = Path(path).expanduser().absolute()
    if not destination.parent.is_dir():
        raise ValueError("Choose an existing export folder.")
    _atomic_bytes(destination, text.encode("utf-8"))
    return destination
