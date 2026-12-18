#!/usr/bin/env python3
"""Audit sources, retrieval, context size, and local latency without model calls."""
from __future__ import annotations

from datetime import datetime
import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import time

CODE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE_ROOT))
from memory_engine.filesystem import bank_root
from memory_engine.store import Store, atomic_write

ROOT = bank_root()


def _load_cases(root: Path, store: Store) -> tuple[list[tuple[str, str, str | None]], str]:
    local_cases_file = root / 'history/audits/retrieval_cases.local.json'
    if not local_cases_file.is_file():
        local_cases_file = root / 'memory/audits/retrieval_cases.local.json'
    if local_cases_file.is_file():
        data = json.loads(local_cases_file.read_text(encoding='utf-8'))
        cases = [(str(row[0]), str(row[1]), row[2]) for row in data.get('cases', [])]
        ctx_query = str(data.get('context_query') or 'project status')
        return cases, ctx_query

    # Generic fallback for distributed repos or new users: build cases from active facts in the bank
    cases: list[tuple[str, str, str | None]] = []
    for doc in store.load():
        m = doc.metadata
        if m.get('status') == 'active' and m.get('key') and m.get('title'):
            cases.append((str(m['key']), str(m['title']), str(m['key'])))
        if len(cases) >= 15:
            break
    cases.extend([
        ('unknown_passport', 'passport number', None),
        ('unknown_unique', 'zqxvmissingrecord90001', None),
    ])
    return cases, (cases[0][1] if cases and cases[0][2] else 'project status')


def audit(root=ROOT, output=None):
    root = Path(root).resolve()
    store = Store(root)
    doctor = store.doctor()
    checks, snapshot_reports = [], []
    migrations_dir = root / 'sources/migrations'
    if migrations_dir.is_dir():
        for manifest_path in sorted(migrations_dir.glob('*/manifest.json')):
            snapshot = manifest_path.parent
            entries = json.loads(manifest_path.read_text())
            errors = []
            for entry in entries:
                path = snapshot / entry['snapshot']
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                    errors.append(entry['snapshot'])
            migration_path = snapshot / 'migration.json'
            migrated = []
            if migration_path.exists():
                migrated = json.loads(migration_path.read_text())['records']
                for record in migrated:
                    path = root / record['path']
                    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != record['sha256']:
                        errors.append(record['path'])
            snapshot_reports.append({'path': str(snapshot.relative_to(root)), 'originals': len(entries),
                                     'migrated_records': len(migrated), 'errors': errors})
    cases, ctx_query = _load_cases(root, store)
    elapsed, retrieval_metrics = [], []
    for name, query, expected in cases:
        start = time.perf_counter()
        result = store.search(query, limit=3)
        elapsed.append((time.perf_counter() - start) * 1000)
        retrieval_metrics.append(dict(store.metrics))
        found = [item['key'] or item['path'] for item in result]
        passed = expected in found if expected else not found
        checks.append({'case': name, 'query': query, 'expected': expected, 'top3': found, 'pass': passed})
    # This measurement covers Python startup, indexing, and local context composition, not model inference.
    process_ms = []
    for _ in range(3):
        start = time.perf_counter()
        result = subprocess.run([sys.executable, str(CODE_ROOT / 'memory.py'), '--root', str(root),
                                 'context', ctx_query, '--stats'],
                                cwd='/', capture_output=True, text=True, timeout=15)
        if result.returncode:
            raise RuntimeError(result.stderr)
        process_ms.append((time.perf_counter() - start) * 1000)
    startup_files = ['active_state.md', 'AGENTS.md', 'profile.md', 'preferences.md', 'projects.md']
    snapshot = root / 'sources/migrations/20261018-223939'
    after = sum((root / p).stat().st_size for p in ['AGENTS.md', 'views/boot.md'] if (root / p).is_file())
    if snapshot.is_dir() and all((snapshot / p).is_file() for p in startup_files):
        before = sum((snapshot / p).stat().st_size for p in startup_files)
        reduction = round((1 - after / before) * 100, 2)
    else:
        before = None
        reduction = None
    ok = doctor['ok'] and all(c['pass'] for c in checks) and not any(x['errors'] for x in snapshot_reports)
    report = {'recorded_at': datetime.now().astimezone().isoformat(), 'ok': ok,
              'doctor': doctor, 'snapshots': snapshot_reports,
              'startup': {'before_bytes': before, 'after_bytes': after,
                          'reduction_percent': reduction,
                          'boot_bytes': (root / 'views/boot.md').stat().st_size,
                          'active_state_bytes': (root / 'views/active_state.md').stat().st_size},
              'retrieval': {'passed': sum(x['pass'] for x in checks), 'total': len(checks), 'cases': checks,
                            'metrics': retrieval_metrics,
                            'note': 'Retrieval test over user sources, not a model answer benchmark or guarantee across all paraphrases.'},
              'latency_local_ms': {'search_median': round(statistics.median(elapsed), 2) if elapsed else 0,
                                   'search_max': round(max(elapsed), 2) if elapsed else 0,
                                   'search_p95': round(sorted(elapsed)[max(0, math.ceil(.95 * len(elapsed)) - 1)], 2) if elapsed else 0,
                                   'context_process_median': round(statistics.median(process_ms), 2),
                                   'note': 'Local wall-clock latency during audit; does not measure external model response time.'},
              'runtime_context': json.loads(result.stderr.strip().splitlines()[-1])}
    default_out = root / ('history/audits/memory-v3.json' if (root / 'history/audits').is_dir() else 'memory/audits/memory-v3.json')
    atomic_write(output or default_out, json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=bank_root())
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = audit(root=args.root, output=args.output)
    print(json.dumps({k: v for k, v in result.items() if k != 'retrieval'}, ensure_ascii=False, indent=2))
    print(f"Retrieval: {result['retrieval']['passed']}/{result['retrieval']['total']}")
    for case in result['retrieval']['cases']:
        if not case['pass']:
            print(json.dumps(case, ensure_ascii=False))
    raise SystemExit(0 if result['ok'] else 1)
