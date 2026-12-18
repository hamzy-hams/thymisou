"""Deterministic Markdown passages; no generated facts or semantic model."""
import re

CHUNK_VERSION = 3
_FENCE_RE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_HEADING_RE = re.compile(r'^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$')
_LIST_OR_BLANK_RE = re.compile(r'^(?:[-*+] |\d+[.)] )')
_PLAIN_HEADING_RE = re.compile(r'^ {0,3}#{1,6}\s+')


def _toggle_fence(line: str, fence: str | None) -> tuple[bool, str | None]:
    marker = _FENCE_RE.match(line)
    if not marker:
        return False, fence
    token = marker[1]
    if fence is None:
        return True, token
    if token[0] == fence[0] and len(token) >= len(fence):
        return True, None
    return True, fence


def headings(text, first_line=1):
    lines = text.splitlines()
    result, fence = [], None
    for number, line in enumerate(lines, first_line):
        is_fence, fence = _toggle_fence(line, fence)
        if is_fence:
            continue
        match = _HEADING_RE.match(line)
        if match and fence is None:
            result.append({'title': match[2], 'level': len(match[1]), 'line': number})
    end = first_line + len(lines) - 1
    for i, item in enumerate(result):
        item['end_line'] = next((h['line'] - 1 for h in result[i + 1:]
                                 if h['level'] <= item['level']), end)
    return result


def chunks(text, first_line=1, max_chars=2600, heading_lines: set[int] | None = None):
    """Separate headings/paragraphs/top-level list items; retain physical line refs."""
    output, pending, size, start, fence = [], [], 0, first_line, None
    has_non_heading = False
    if heading_lines is None:
        heading_lines = {h['line'] for h in headings(text, first_line)}
    for number, line in enumerate(text.splitlines(keepends=True), first_line):
        boundary = fence is None and (number in heading_lines or not line.strip()
                                      or bool(_LIST_OR_BLANK_RE.match(line)))
        if boundary and pending and (has_non_heading or number in heading_lines):
            output.append((start, ''.join(pending)))
            pending, size, has_non_heading = [], 0, False
        _, fence = _toggle_fence(line, fence)
        if not line.strip() and not pending and fence is None:
            continue
        parts = [line[i:i + max_chars] for i in range(0, len(line), max_chars)] or ['']
        if len(parts) > 1 and parts[-1] == '\n':
            parts[-2] += '\n'
            parts.pop()
        for part in parts:
            if pending and size + len(part) > max_chars:
                output.append((start, ''.join(pending)))
                pending, size, has_non_heading = [], 0, False
            if not pending:
                start = number
            pending.append(part)
            size += len(part)
            if part.strip() and not _PLAIN_HEADING_RE.match(part):
                has_non_heading = True
    if pending:
        output.append((start, ''.join(pending)))
    return output or [(first_line, '')]


def has_phrase(text, phrase):
    return bool(phrase and re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', text))
