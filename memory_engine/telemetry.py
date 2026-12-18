"""Opt-in retrieval receipts, outside searchable memory; no source-body copies."""
from datetime import datetime
import fcntl
import json
import os
import time


def receipt(output, *, command, query=None, sources=(), metrics=None, started=None,
            exit_code=0, error=None):
    return dict(schema='memory.retrieval/v1', command=command, query=query,
                recorded_at=datetime.now().astimezone().isoformat(timespec='seconds'),
                exit_code=exit_code, error=error, sources=list(sources), metrics=metrics or {},
                output_bytes=len(output.encode('utf-8')),
                estimated_tokens=(len(output) + 3) // 4,
                token_method='estimate: Unicode characters / 4; not model tokens',
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3) if started is not None else None)


def parameters(args):
    return {key: getattr(args, key) for key in ('identifier', 'detail', 'profile', 'limit',
            'budget_bytes', 'max_expansions', 'outline', 'section', 'query', 'queries', 'line', 'offset',
            'history', 'scope', 'kind', 'basis', 'status', 'source', 'as_of', 'expand_query',
            'known_core', 'no_core', 'json', 'project', 'task', 'memory_limit', 'task_limit', 'now')
            if hasattr(args, key)}


def source_refs(items):
    refs = []
    for item in items:
        meta = item.get('metadata')
        meta_dict = meta if isinstance(meta, dict) else {}
        refs.append({k: item.get(k, meta_dict.get(k))
                     for k in ('id', 'key', 'path', 'digest', 'line', 'line_start', 'line_end',
                               'content_truncated', 'content_origin', 'match', 'requires_reconciliation')
                     if k in item or k in meta_dict})
    return refs


def trace_path(store, filename):
    path = store.files.relative(filename)
    if (path.parts[:2] != ('history', 'evaluations') or len(path.parts) < 4
            or path.suffix != '.jsonl' or path.name in ('cases.jsonl',)
            or any(p.startswith('.') for p in path.parts)):
        raise ValueError('trace-file must be a separate JSONL file under history/evaluations/<SESSION>/, not cases.jsonl')
    return path


def append_trace(store, filename, event):
    path = trace_path(store, filename)
    with store.files.parent('.index/.trace.lock', create=True) as (directory, name):
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                try:
                    old = store.files.read(path)[0]
                except FileNotFoundError:
                    old = b''
                if old and not old.endswith(b'\n'):
                    raise ValueError('Existing trace file does not end with a newline; refusing to overwrite damaged data')
                store.files.write_bytes(path, old + (json.dumps(event, ensure_ascii=False) + '\n').encode())
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
