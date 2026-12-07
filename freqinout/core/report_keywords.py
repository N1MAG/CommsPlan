"""Bounded, literal keyword sets for worker-owned Intelligence queries."""
from __future__ import annotations


def parse_keywords(search, mode='literal', *, legacy_literal=False):
    if mode not in ('any','all','literal'):
        raise ValueError('Choose Any keyword, All keywords or Exact phrase.')
    text=str(search or '').strip()
    if len(text)>512:
        raise ValueError('Keywords must be 512 characters or fewer.')
    if not text:return ()
    if mode=='literal':
        if not legacy_literal and text.startswith('"'):
            if len(text)<3 or not text.endswith('"') or text.count('"')!=2:
                raise ValueError('Use one complete quoted phrase, or enter the phrase without quotes.')
            text=text[1:-1]
        return (text.casefold(),)
    words=[];part=[];quoted=False;closed=False
    def finish():
        nonlocal closed
        word=''.join(part);was_quoted=closed;part.clear();closed=False
        if word and (word!='+' or was_quoted):words.append(word.casefold())
    for char in text:
        if char=='"':
            if quoted:
                if not ''.join(part).strip():raise ValueError('Enter a word or phrase between double quotes.')
                quoted=False;closed=True
            else:
                if part or closed:raise ValueError('Separate keywords and quoted phrases with spaces.')
                quoted=True
        elif char.isspace() and not quoted:finish()
        else:
            if closed:raise ValueError('Separate keywords and quoted phrases with spaces.')
            part.append(char)
    if quoted:raise ValueError('Close the double quote around the exact phrase.')
    finish()
    words=tuple(dict.fromkeys(words))
    if not words:raise ValueError('Enter at least one keyword or quoted phrase.')
    if len(words)>32:raise ValueError('Use 32 keywords or fewer.')
    return words
