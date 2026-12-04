"""Portable, human-readable views of a validated working SOP.

These views never serialize station setup or change the working model. JSON is
still the normative interchange format; a PDF is not an import source.
"""
from io import BytesIO
from pathlib import Path
from threading import RLock
from xml.sax.saxutils import escape

from freqinout.core import sop_procedure_service as procedures
from freqinout.core.sop_content_catalog import CatalogError


_LABELS = {
    'review_selected': 'Review selected destination',
    'primary_declared_unreachable': 'If the primary route is declared unreachable',
    'both_declared_unreachable': 'If primary and fallback routes are declared unreachable',
    'manual_review': 'Manual review',
}


def _label(value):
    return _LABELS.get(value, str(value).replace('_', ' '))


def _value(value):
    if isinstance(value, list):
        return ', '.join(_value(item) for item in value)
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    return str(value)


def _names(values):
    return ', '.join(_label(value) for value in values)


def _fields(lines, fields, *, indent='  '):
    for key, value in fields.items():
        if isinstance(value, dict):
            lines.append(indent + _label(key) + ':')
            _fields(lines, value, indent=indent + '  ')
        elif isinstance(value, list) and any(isinstance(item, dict) for item in value):
            lines.append(indent + _label(key) + ':')
            for item in value:
                if isinstance(item, dict):
                    _fields(lines, item, indent=indent + '  ')
                else:
                    lines.append(indent + '  ' + _value(item))
        else:
            lines.append(indent + _label(key) + ': ' + (_label(value) if key in {'when', 'kind', 'target_binding', 'binding', 'weekdays_binding', 'local_time_binding', 'timezone_binding'} else _value(value)))


def render_text(model):
    """Return complete portable wording, never actual station binding values."""
    document = procedures.share_entry(model).document()
    lines = [
        'PORTABLE SOP - INACTIVE HUMAN-READABLE COPY',
        'Local bindings are unresolved in this portable copy; review local setup before adoption.',
        'JSON is the normative interchange format. This document is not an import source.',
        'Content: ' + document['content_id'],
        'Revision: ' + document['content_version'],
        'Language: ' + document['language'],
        'Minimum compatible JSON reader: version ' + str(document['minimum_reader']),
        '', 'Source and authority',
        document['authority']['adoption'],
        'Printed draft labels retained: ' + _value(document['authority']['printed_draft_labels_retained']),
        'Compatibility: ' + document['compatibility']['purpose'],
    ]
    for source in document['authority']['source_documents']:
        lines.append('Source: ' + source['filename'] + ' | SHA256: ' + source['sha256'])
    lines.extend(['', 'Common instructions', document['common_instructions']])
    for procedure in document['procedures']:
        lines.extend(['', 'PROCEDURE: ' + procedure['name'],
                      'Category: ' + procedure['category'], 'Purpose: ' + procedure['summary'],
                      'Responsibilities: ' + _names(procedure['responsibilities'])])
        for role, guidance in procedure.get('responsibility_guidance', {}).items():
            lines.extend(['Responsibility guidance - ' + _label(role) + ':', guidance])
        lines.append('Local binding requirements (values unresolved):')
        for key in procedure['binding_keys']:
            definition = document['binding_definitions'][key]
            lines.append('  ' + _label(key) + ':')
            _fields(lines, definition, indent='    ')
        for action in procedure['actions']:
            levels = action['condition_levels']
            lines.extend(['', 'ACTION: ' + action['title'], 'Action key: ' + action['key'],
                          'Purpose: ' + action['purpose'],
                          'Responsibilities: ' + _names(action['responsibilities']),
                          'Applicability: ' + ('All conditions' if levels == 'ALL' else 'Condition levels ' + _value(levels)),
                          'Cadence and local time basis:'])
            _fields(lines, action['cadence'])
            if action.get('route_policy'):
                lines.append('Route and fallback:')
                _fields(lines, document['route_policies'][action['route_policy']])
            else:
                lines.append('Route: No route policy specified.')
            lines.extend(['Instructions:', action['instructions'], 'Completion guidance:', action['completion_text']])
    lines.extend(['', 'Condition guidance'])
    for level, guidance in document['posture_guidance'].items():
        lines.append('Condition ' + level + ':')
        _fields(lines, guidance)
    if document['binding_notes']:
        lines.extend(['', 'Binding guidance', *document['binding_notes']])
    # Legacy text is portable review evidence, never an activated schedule.
    if document.get('legacy_review'):
        lines.extend(['', 'Legacy source details - review required'])
        _fields(lines, document['legacy_review'])
    return '\n'.join(lines) + '\n'


_FONT_CANDIDATES = (
    '/Library/Fonts/Arial Unicode.ttf',
    '/System/Library/Fonts/Supplemental/Arial Unicode.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
    '/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf',
)
_FONT_LOCK = RLock()


def _pdf_font(text):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont, TTFError

    needed = {ord(ch) for ch in text if ch not in '\n\r\t'}
    for index, filename in enumerate(_FONT_CANDIDATES):
        if not Path(filename).is_file():
            continue
        name = 'SOPPortable' + str(index)
        try:
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, filename))
            face = pdfmetrics.getFont(name).face
            if all(char in face.charWidths and char <= 0xFFFF for char in needed):
                return name
        except (OSError, ValueError, KeyError, TTFError):
            continue
    raise CatalogError('PDF cannot represent all characters with an available font. Export text or JSON instead.')


def render_pdf(model):
    """Return a paginated PDF; refuse characters the installed font cannot render."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer

    text = render_text(model)
    # ReportLab's TrueType font registry is process-global; serialize selection
    # and document construction so simultaneous workers do not race registration.
    with _FONT_LOCK:
        font = _pdf_font(text + 'Portable copy - Page 0123456789')
        body = ParagraphStyle('SOP body', fontName=font, fontSize=9.5, leading=13,
                              alignment=TA_LEFT, textColor=colors.HexColor('#202d35'),
                              splitLongWords=True, spaceAfter=2)
        title = ParagraphStyle('SOP heading', parent=body, fontSize=12, leading=16,
                               textColor=colors.HexColor('#133c52'), spaceBefore=8, spaceAfter=5, keepWithNext=True)
        label = ParagraphStyle('SOP field label', parent=body, keepWithNext=True)
        story = []
        for line in text.split('\n'):
            if not line:
                story.append(Spacer(1, 5))
            else:
                style = (title if line.startswith(('PORTABLE SOP', 'PROCEDURE:', 'ACTION:'))
                         or line in {'Source and authority', 'Common instructions', 'Condition guidance',
                                     'Binding guidance', 'Legacy source details - review required'}
                         else label if line.rstrip().endswith(':') else body)
                story.append(Paragraph(escape(line.expandtabs(4)), style))
        output = BytesIO()
        doc = SimpleDocTemplate(output, pagesize=letter, leftMargin=48, rightMargin=48,
                                topMargin=48, bottomMargin=48, title='Portable SOP')
        def footer(canvas, document):
            canvas.saveState()
            canvas.setFont(font, 8)
            canvas.setFillColor(colors.HexColor('#526571'))
            canvas.drawString(48, 25, 'Portable copy - Page ' + str(document.page))
            canvas.restoreState()

        doc.build(story, onFirstPage=footer, onLaterPages=footer)
        return output.getvalue()
