"""Per-session state and hook decision log. Stored locally outside the bank (cache, safe to delete)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import time

LOG_NAME = 'decisions.jsonl'
LOG_MAX_BYTES = 5 * 1024 * 1024
PREVIEW_CHARS = 120
STALE_DAYS = 14
MAX_INJECTED = 400


def state_dir() -> Path:
    from ..brand import env_get
    base = env_get('HOOKS_STATE')
    if base:
        return Path(base)
    cache = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    return Path(cache) / 'myself' / 'hooks'


def _safe(value: str) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_.-]', '_', value or 'unknown')[:80]
    return cleaned or 'unknown'


class SessionState:
    """Fields: core_sha, turns, injected (id:digest), protocol_sent."""

    def __init__(self, agent: str, session_id: str):
        self.agent = agent
        self.session_id = session_id or 'unknown'
        self.path = state_dir() / f'{_safe(agent)}-{_safe(self.session_id)}.json'
        self.data = {'version': 1, 'agent': agent, 'session': self.session_id,
                     'created': _now(), 'turns': 0, 'core_sha': None, 'injected': [],
                     'protocol_sent': False}

    def load(self):
        try:
            loaded = json.loads(self.path.read_text())
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass
        return self

    def save(self):
        self.data['updated'] = _now()
        self.data['injected'] = self.data['injected'][-MAX_INJECTED:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix='.state-')
        with os.fdopen(fd, 'w') as handle:
            json.dump(self.data, handle, ensure_ascii=False)
        os.replace(tmp, self.path)

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix('.lock'), 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self.load()
                yield self
                self.save()
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def seen(self, item) -> bool:
        return f"{item.get('id') or item.get('path')}:{item.get('digest')}" in self.data['injected']

    def remember_items(self, items):
        for item in items:
            key = f"{item.get('id') or item.get('path')}:{item.get('digest')}"
            if key not in self.data['injected']:
                self.data['injected'].append(key)

    def seen_tool(self, project_key: str) -> bool:
        return f'tool:{project_key}' in self.data['injected']

    def remember_tool(self, project_key: str):
        key = f'tool:{project_key}'
        if key not in self.data['injected']:
            self.data['injected'].append(key)

    def _agy_transcript_tail(self, *, max_age_seconds: int | None = None) -> tuple[float, list[str]]:
        tx_path = (Path.home() / '.gemini' / 'antigravity-cli' / 'brain'
                   / _safe(self.session_id) / '.system_generated' / 'logs' / 'transcript.jsonl')
        try:
            st = tx_path.stat()
            if max_age_seconds is not None and time.time() - st.st_mtime > max_age_seconds:
                return 0.0, []
            with open(tx_path, 'rb') as fh:
                offset = max(0, st.st_size - 262144)
                fh.seek(offset)
                tail = fh.read().decode('utf-8', errors='replace')
            if offset > 0 and '\n' in tail:
                tail = tail.split('\n', 1)[1]
            return st.st_mtime, tail.splitlines()
        except OSError:
            return 0.0, []

    @staticmethod
    def _parse_checkpoint_line(line: str) -> tuple[int, float] | None:
        if 'CHECKPOINT' not in line:
            return None
        try:
            obj = json.loads(line)
        except ValueError:
            return None
        if not isinstance(obj, dict) or obj.get('type') != 'CHECKPOINT':
            return None
        step = int(obj.get('step_index') or 0)
        ts = 0.0
        raw_ts = obj.get('created_at')
        if isinstance(raw_ts, str) and raw_ts:
            try:
                ts = datetime.fromisoformat(raw_ts.replace('Z', '+00:00')).timestamp()
            except ValueError:
                ts = 0.0
        return step, ts

    def context_tokens(self) -> int:
        """Estimated/latest context token count for this session (from state, proxy telemetry, or AGY transcript)."""
        local_tok = int(self.data.get('context_tokens') or 0)
        if self.agent != 'agy':
            return local_tok
        best_tok, best_ts = 0, 0.0
        from ..brand import env_get
        pressure_path = Path(
            env_get('CONTEXT_PRESSURE_FILE')
            or (Path.home() / '.config' / 'agy-vertex' / 'context_pressure.json')
        )
        try:
            if pressure_path.is_file():
                payload = json.loads(pressure_path.read_text())
                sessions = payload.get('sessions') if isinstance(payload, dict) else None
                entry = sessions.get(self.session_id) if isinstance(sessions, dict) else None
                if isinstance(entry, dict):
                    ts = float(entry.get('ts') or 0)
                    if time.time() - ts <= 21600:
                        best_tok, best_ts = int(entry.get('tokens') or 0), ts
        except (OSError, ValueError, TypeError):
            pass
        if not os.environ.get('MYSELF_CONTEXT_PRESSURE_FILE'):
            mtime, lines = self._agy_transcript_tail(max_age_seconds=21600)
            if lines:
                for line in reversed(lines):
                    cp = self._parse_checkpoint_line(line)
                    if cp is not None:
                        _, cp_ts = cp
                        if mtime > best_ts or (cp_ts > 0 and cp_ts >= best_ts):
                            best_tok = 0
                        break
                    if '"input_tokens"' in line:
                        try:
                            obj = json.loads(line)
                            tok = int(obj.get('input_tokens') or 0) + int(obj.get('cache_read_tokens') or 0)
                        except (ValueError, TypeError):
                            continue
                        if tok > 0:
                            if mtime > best_ts:
                                best_tok = tok
                            break
        return max(local_tok, best_tok)

    def has_unannounced_compaction(self) -> tuple[bool, int]:
        """Detect whether a new CHECKPOINT (compaction) step appeared in the AGY transcript that has not had core context reinjected."""
        if self.agent != 'agy':
            return False, 0
        _, lines = self._agy_transcript_tail()
        for line in reversed(lines):
            cp = self._parse_checkpoint_line(line)
            if cp is not None:
                step, _ = cp
                last_step = int(self.data.get('last_checkpoint_step') or 0)
                return (step > last_step, step)
        return False, 0


def log_decision(record: dict):
    """Local log for gate calibration; prompt previews are truncated to 120 characters."""
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LOG_NAME
    lock_path = directory / '.decisions.lock'
    record = dict(record, ts=_now())
    with open(lock_path, 'a') as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        try:
            try:
                if path.stat().st_size > LOG_MAX_BYTES:
                    os.replace(path, path.with_suffix('.jsonl.1'))
            except OSError:
                pass
            with open(path, 'a') as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
                handle.flush()
        finally:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)


def preview(prompt: str) -> str:
    return ' '.join((prompt or '').split())[:PREVIEW_CHARS]


def cleanup_stale(now=None):
    """Remove session state untouched for > 14 days (called on session-start)."""
    limit = (now or time.time()) - STALE_DAYS * 86400
    directory = state_dir()
    if not directory.is_dir():
        return 0
    removed = 0
    for path in directory.glob('*-*.json'):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
                path.with_suffix('.lock').unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def read_log(days: float = 7, directory: Path | None = None):
    path = (directory or state_dir()) / LOG_NAME
    if not path.is_file():
        return []
    since = datetime.now(timezone.utc) - timedelta(days=days)
    records = []
    for line in path.read_text(errors='replace').splitlines():
        try:
            record = json.loads(line)
            if datetime.fromisoformat(record['ts']) >= since:
                records.append(record)
        except (ValueError, KeyError, TypeError):
            continue
    return records


# Hook health thresholds (fail-open must not become fail-silent).
ERROR_RATE_WARN = 0.05      # > 5% prompt errors within window
ERROR_REPEAT_WARN = 3       # or >= 3 errors with identical message
ERROR_WINDOW_DAYS = 1       # 24-hour window
ERROR_RECENT_PROMPTS = 10   # still ongoing if an error occurred in the last 10 prompts


def error_health(records, *, rate_warn=ERROR_RATE_WARN, repeat_warn=ERROR_REPEAT_WARN,
                 recent=ERROR_RECENT_PROMPTS) -> dict:
    """Summarize prompt hook errors. `alert` is raised only when thresholds are breached AND
    an error still occurred within the last `recent` prompts, so landed fixes stop alarming."""
    prompts = [r for r in records if r.get('kind') == 'prompt']
    errors = [r for r in prompts if r.get('error')]
    messages = {}
    for r in errors:
        key = str(r['error'])[:160]
        messages[key] = messages.get(key, 0) + 1
    top = max(messages.items(), key=lambda kv: kv[1]) if messages else (None, 0)
    rate = len(errors) / len(prompts) if prompts else 0.0
    ongoing = any(r.get('error') for r in prompts[-recent:])
    breach = bool(errors) and (rate > rate_warn or top[1] >= repeat_warn)
    by_agent = {}
    for r in errors:
        by_agent[r.get('agent', 'unknown')] = by_agent.get(r.get('agent', 'unknown'), 0) + 1
    return {
        'prompts': len(prompts),
        'errors': len(errors),
        'error_rate': round(rate, 4),
        'top_error': top[0],
        'top_error_count': top[1],
        'by_error': dict(sorted(messages.items(), key=lambda kv: -kv[1])),
        'by_agent': by_agent,
        'first_error_at': errors[0].get('ts') if errors else None,
        'last_error_at': errors[-1].get('ts') if errors else None,
        'ongoing': ongoing,
        'alert': breach and ongoing,
    }


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')
