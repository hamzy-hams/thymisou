"""Bounded, source-addressable reading. Full show remains the revision interface."""
import json

from .passages import chunks, headings


def read(store, identifier, *, outline=False, section=None, query=None, line=None, offset=0,
         history=False, budget_bytes=8000):
    from .store import bounded, normalize, read_document, STOPWORDS, WORD_RE
    if budget_bytes < 1024:
        raise ValueError('budget-bytes must be at least 1024')
    if sum((bool(outline), section is not None, query is not None, line is not None)) > 1:
        raise ValueError('Choose one: outline, section, query, or line')
    if offset < 0 or offset and line is None:
        raise ValueError('offset must be non-negative and requires --line')
    try:
        rows = store.show(identifier, history=history)
    except ValueError as exc:
        if not str(exc).startswith('Memory not found:'):
            raise
        # Only unindexed reference Markdown gets a direct-file fallback. Never
        # reinterpret an invalid/filtered canonical record as a plain reference.
        path = store.files.read_alias(identifier)
        if (path.suffix != '.md' or path.parts[0] in ('facts', 'projects', 'episodes')
                or any(part.startswith('.') for part in path.parts)):
            raise
        doc = read_document(store.root, store.root / path, managed=False, files=store.files)
        store.metrics['canonical_reads'] = store.metrics.get('canonical_reads', 0) + 1
        rows = [{'path': doc.path, 'digest': doc.digest, 'metadata': doc.metadata,
                 'body': doc.body, 'effective_status': doc.metadata['status'],
                 'freshness': 'unknown'}]
    if len(rows) != 1:
        raise ValueError('Multiple revisions found; choose an exact revision ID from history')
    row = rows[0]
    # Locate the body without rereading metadata or the underlying file.
    # show carries body_line explicitly; plain files start at 1.
    first = row.get('body_line', 1)
    body = row.pop('body')
    hs = headings(body, first)
    result = dict(row, schema='memory.read/v1', partial=True, mode='outline' if outline else 'passage',
                  complete_document=False, content_truncated=False,
                  instruction='For revisions, read full show output; digest covers the entire source.')
    if outline:
        result['headings'] = list(hs)
        result['omitted_headings'] = 0
        result['continue'] = {'identifier': identifier, 'option': '--section TITLE or --line N'}
    else:
        lines = body.splitlines(keepends=True)
        start, end = first, max(first, first + len(lines) - 1)
        query_passage = None
        if section is not None:
            selected = [h for h in hs if normalize(h['title']) == normalize(section)]
            if len(selected) != 1:
                raise ValueError('Section not found or ambiguous; run read --outline then --line N')
            start, end = selected[0]['line'], selected[0]['end_line']
        elif line is not None:
            if not first <= line <= end:
                raise ValueError('Line number outside source body')
            start = line
        elif query is not None:
            terms = set(WORD_RE.findall(normalize(query))) - STOPWORDS
            candidates = chunks(body, first, heading_lines={h['line'] for h in hs})
            scored = [(len(terms & set(WORD_RE.findall(normalize(text)))), n, text)
                      for n, text in candidates]
            scored.sort(key=lambda x: (-x[0], x[1]))
            if not terms or not scored or not scored[0][0]:
                raise ValueError('No matching passage found; run read --outline')
            _, start, text = scored[0]
            end = start + len(text.splitlines()) - 1
            query_passage = text
            offset = max(0, lines[start - first].find(text.splitlines(keepends=True)[0]))
        selected_text = ''.join(lines[start - first:end - first + 1])
        if offset > (len(lines[start - first]) if lines else 0):
            raise ValueError('offset out of line bounds')
        selected_text = query_passage if query_passage is not None else selected_text[offset:]
        result.update(line_start=start, line_end=end, character_offset=offset, body=selected_text,
                      complete_document=selected_text == body)
        result['continue'] = {'identifier': identifier, 'option': '--line', 'line': end + 1,
                              'full': 'show'}
        if query_passage is not None and not selected_text.endswith('\n'):
            column = len(selected_text.rsplit('\n', 1)[-1]) + (offset if '\n' not in selected_text else 0)
            if column < len(lines[end - first]):
                result['continue'].update(line=end, character_offset=column, offset_option='--offset')
    def serialize():
        return json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    # Drop only displayed content; provenance, conflict warnings and digest stay.
    while len(serialize().encode()) > budget_bytes:
        if outline and result['headings']:
            result['headings'].pop()
            result['omitted_headings'] += 1
            result['content_truncated'] = True
            result['continue'] = {'identifier': identifier, 'option': '--line',
                                  'line': hs[len(result['headings'])]['line']}
        elif not outline and result['body']:
            excess = len(serialize().encode()) - budget_bytes
            raw = result['body']
            available = max(0, len(raw.encode()) - max(excess, 128))
            result['body'] = bounded(raw, available)
            result['content_truncated'] = True
            result['complete_document'] = False
            # Resume at the last physical line touched, not past a partial line.
            displayed = result['body'].split('\n[Excerpt truncated;', 1)[0]
            last = result['line_start'] + displayed.count('\n')
            result['line_end'] = last
            result['continue']['line'] = last
            result['continue']['character_offset'] = (len(displayed.rsplit('\n', 1)[-1])
                                                       + (offset if '\n' not in displayed else 0))
            result['continue']['offset_option'] = '--offset'
            if not displayed:
                raise ValueError('Budget too small for content and metadata; increase --budget-bytes')
        else:
            raise ValueError('Budget too small for required metadata/evidence; increase --budget-bytes')
    return result
