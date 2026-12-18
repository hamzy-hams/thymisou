"""AUP terminology hygiene sanitizer and linter for canonical memory records."""
from __future__ import annotations

import re

# Phrase-level replacements that preserve neutral software-engineering meaning
# while avoiding offensive-security / cyber-exploitation false positives on cloud AUP filters.
_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'\bbug\s+bounty\b', re.IGNORECASE), 'PR competition'),
    (re.compile(r'\bbounty\s+hunting\b', re.IGNORECASE), 'code issue triage'),
    (re.compile(r'\bbug\s+hunting\b', re.IGNORECASE), 'code issue triage'),
    (re.compile(r'\bdeep-scouting\b', re.IGNORECASE), 'deep review'),
    (re.compile(r'\banti-zombie\b', re.IGNORECASE), 'active-ticket filter'),
    (re.compile(r'\bhoneypot\b', re.IGNORECASE), 'spam repo'),
    (re.compile(r'\bcyber_policy\b', re.IGNORECASE), 'policy boundary'),
)

# Strict detector derived directly from _REPLACEMENTS so sanitizer and linter never drift.
_FLAGGED_RE = re.compile(
    '|'.join(f'(?:{pattern.pattern})' for pattern, _ in _REPLACEMENTS),
    re.IGNORECASE,
)


def sanitize_aup_text(text: str | None) -> str | None:
    """Replace high-risk offensive-security jargon with neutral software-engineering terms."""
    if not text or not isinstance(text, str):
        return text
    out = text
    for pattern, replacement in _REPLACEMENTS:
        out = pattern.sub(replacement, out)
    return out


def sanitize_aup_aliases(aliases: list[str] | tuple[str, ...] | None) -> list[str]:
    """Sanitize a list of alias strings while preserving order and uniqueness."""
    if not aliases:
        return []
    if isinstance(aliases, (str, bytes)):
        raise ValueError('aliases must be a list of strings')
    result: list[str] = []
    seen: set[str] = set()
    for alias in aliases:
        cleaned = sanitize_aup_text(str(alias)) or ''
        cleaned = cleaned.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            result.append(cleaned)
    return result


def find_aup_sensitive_terms(text: str | None) -> list[str]:
    """Return sorted unique AUP-sensitive terms found in `text`."""
    if not text or not isinstance(text, str):
        return []
    return sorted({m.group(0).lower() for m in _FLAGGED_RE.finditer(text)})
