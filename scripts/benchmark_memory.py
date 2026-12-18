#!/usr/bin/env python3
"""Deterministic synthetic retrieval benchmark. Temporary banks only; never a normal read hook.

Use --engine-root to compare a saved implementation with the same harness/fixtures.
Latency samples use fresh Store instances and include filesystem metadata reconciliation.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import platform
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)]


def run(args):
    engine_root = args.engine_root.resolve()
    sys.path.insert(0, str(engine_root))
    import memory_engine.store as engine
    revision = hashlib.sha256(b''.join(p.read_bytes() for p in sorted(
        (engine_root / 'memory_engine').glob('*')) if p.is_file())).hexdigest()
    report = {'recorded_at': datetime.now().astimezone().isoformat(), 'fixture_version': 1,
              'engine_root': str(engine_root), 'engine_sha256': revision,
              'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'python': platform.python_version(), 'sqlite': sqlite3.sqlite_version,
              'seed': args.seed, 'samples': args.samples, 'sizes': [],
              'note': 'Synthetic lexical source retrieval, not semantic/model answer quality. '
                      'p95 uses nearest rank. Stat counts describe canonical documents; '
                      'token counts are estimates unless an explicit tokenizer is supplied.'}
    encoder = None
    if args.tokenizer:
        import tiktoken  # Optional existing installation; never installed by this script.
        encoder = tiktoken.get_encoding(args.tokenizer)
    report['token_method'] = args.tokenizer or 'estimate: Unicode characters / 4'
    original_read = engine.read_document
    counters = {'canonical_reads': 0, 'sql_updates': 0, 'sql_mutations': 0}

    def measured_read(*a, **kw):
        counters['canonical_reads'] += 1
        return original_read(*a, **kw)

    class MeasuredStore(engine.Store):
        def connect(self, *a, **kw):
            conn = super().connect(*a, **kw)
            def trace(sql):
                if sql.startswith('UPDATE documents'):
                    counters['sql_updates'] += 1
                if sql.lstrip().split(' ', 1)[0].upper() in ('UPDATE', 'INSERT', 'DELETE', 'REPLACE'):
                    counters['sql_mutations'] += 1
            conn.set_trace_callback(trace)
            return conn

    engine.read_document = measured_read
    try:
        for size in args.sizes:
            with tempfile.TemporaryDirectory(prefix='memory-benchmark-', dir=args.temp_dir) as folder:
                root = Path(folder)
                eligible = []
                for i in range(size):
                    position = i % 20
                    status = 'retracted' if position == 16 else 'active'
                    kind = 'event' if position == 7 else 'state' if position == 6 else 'fact'
                    key = f'pair{i//20}' if position in (18, 19) else f'item{i}'
                    m = dict(id=f'r{i}', key=key, scope='global', title=f'Synthetic item {i}',
                             topic='synthetic', kind=kind, basis='observed', status=status,
                             recorded_at='2026-10-22T00:00:00+07:00', sources=['conversation:synthetic'],
                             valid_from='2026-11-01' if position == 17 else None)
                    if position == 19:
                        m['supersedes'] = f'r{i-1}'
                    if position == 6:
                        m['aliases'] = [f'alias{i:08d}', f'needle{i:08d}']
                    directory = root / ('episodes/2026/10/synthetic' if kind == 'event' else
                                        'projects/synthetic' if kind == 'state' else 'facts/synthetic')
                    directory.mkdir(parents=True, exist_ok=True)
                    body = f'needle{i:08d} category{i%13} deterministic evidence ' + 'payload ' * 50
                    (directory / f'{i}.md').write_text(engine.encode_record(m, body))
                    if position not in (16, 17, 18):
                        eligible.append((i, key))
                store = MeasuredStore(root, today=date(2026, 10, 22))
                started = time.perf_counter()
                store.sync()
                indexing_ms = (time.perf_counter() - started) * 1000
                # Same deterministic queries for both engines, including projects and episodes.
                rng = random.Random(args.seed)
                queries = [eligible[6], eligible[7]] + rng.choices(eligible, k=max(0, args.samples - 2))
                queries = queries[:args.samples]
                elapsed, reads, updates, mutations, matches, forwarded, stats = [], [], [], [], [], [], []
                for i, key in queries:
                    for field in counters:
                        counters[field] = 0
                    fresh = MeasuredStore(root, today=date(2026, 10, 22))
                    started = time.perf_counter()
                    results = fresh.search(f'needle{i:08d}', limit=5)
                    elapsed.append((time.perf_counter() - started) * 1000)
                    reads.append(counters['canonical_reads'])
                    updates.append(counters['sql_updates'])
                    mutations.append(counters['sql_mutations'])
                    forwarded.append(len(results))
                    stats.append(getattr(fresh, 'metrics', {}).get('files_statted'))
                    matches.append(key in [r['key'] for r in results])
                stale_checks = []
                for i in (16, 17, 18):
                    stale_checks.append(not MeasuredStore(root, today=date(2026, 10, 22)).search(f'needle{i:08d}'))
                # Measure actual CLI output, including the runtime context and its byte budget.
                query = f'needle{queries[0][0]:08d}'
                process_start = time.perf_counter()
                process = subprocess.run([sys.executable, str(engine_root / 'memory.py'), '--root',
                                          str(root), 'context', query], cwd='/', text=True,
                                         capture_output=True, timeout=args.process_timeout)
                if process.returncode:
                    raise RuntimeError(process.stderr)
                context_ms = (time.perf_counter() - process_start) * 1000
                text = process.stdout
                entry = {'documents': size, 'indexing_ms': round(indexing_ms, 3),
                         'search_median_ms': round(statistics.median(elapsed), 3),
                         'search_p95_ms': round(percentile(elapsed, .95), 3),
                         'latency_samples_ms': [round(v, 3) for v in elapsed],
                         'canonical_reads': reads, 'update_statements': updates,
                         'sql_mutations': mutations, 'canonical_files_statted': stats,
                         'results_forwarded': forwarded, 'recall_at_5': sum(matches) / len(matches),
                         'stale_or_future_false_positives': len(stale_checks) - sum(stale_checks),
                         'context_process_ms': round(context_ms, 3), 'context_bytes': len(text.encode()),
                         'context_tokens': len(encoder.encode(text)) if encoder else math.ceil(len(text) / 4),
                         'boot_bytes': (root / 'views/boot.md').stat().st_size,
                         'queries': [{'query': f'needle{i:08d}', 'expected': key, 'hit': hit}
                                     for (i, key), hit in zip(queries, matches)]}
                report['sizes'].append(entry)
                print(json.dumps({k: entry[k] for k in ('documents', 'search_median_ms', 'search_p95_ms',
                                  'recall_at_5', 'context_bytes', 'context_tokens')}), flush=True)
                if args.output:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    # Results survive interruption between sizes; the completed-size list is explicit.
                    engine.atomic_write(args.output, json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    finally:
        engine.read_document = original_read
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine-root', type=Path, default=ROOT)
    parser.add_argument('--sizes', nargs='+', type=int, default=[1000, 10000, 100000])
    parser.add_argument('--samples', type=int, default=21)
    parser.add_argument('--seed', type=int, default=20261022)
    parser.add_argument('--temp-dir', type=Path)
    parser.add_argument('--process-timeout', type=int, default=120)
    parser.add_argument('--tokenizer', help='Existing tiktoken encoding name; no installation/network')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.samples < 2 or any(n < 20 for n in args.sizes):
        parser.error('samples >= 2 and every size >= 20 required')
    run(args)
