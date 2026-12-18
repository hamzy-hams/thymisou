"""Tests for the read-only cross-agent transcript extractor (`myself.py tools transcripts`)."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
import re
from pathlib import Path
import sqlite3
import tempfile
import unittest

from memory_engine import tools_catalog, transcripts


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        part = value & 0x7F
        value >>= 7
        if value:
            out.append(part | 0x80)
        else:
            out.append(part)
            return bytes(out)


def _pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb_bytes(field_num: int, data: bytes | str) -> bytes:
    raw = data.encode('utf-8') if isinstance(data, str) else data
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def _make_agy_db(path: Path, base_ts: int) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute('CREATE TABLE steps (idx INTEGER, step_type INTEGER, status INTEGER, step_payload BLOB, error_details BLOB)')
        conn.execute('CREATE TABLE gen_metadata (idx INTEGER, data BLOB)')

        # Step 1: user turn
        p1 = _pb_bytes(5, _pb_bytes(1, _pb_varint(1, base_ts))) + _pb_bytes(19, _pb_bytes(2, 'Run quick search and check tests'))
        conn.execute('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', (1, 14, 1, p1, b''))

        # Step 2: benign rg exit 1 (empty output)
        tc2 = _pb_bytes(2, 'run_command') + _pb_bytes(3, json.dumps({'CommandLine': 'rg foo /tmp/demo'}))
        out2 = 'Command exited with code 1.\n\nNo output from the command.'
        # Actually empty command output body -> benign
        out2_empty = 'Command exited with code 1.\n\nCommand output:\n'
        p2 = (
            _pb_bytes(5, _pb_bytes(1, _pb_varint(1, base_ts + 5)) + _pb_bytes(4, tc2) + _pb_bytes(8, _pb_varint(1, base_ts + 6)))
            + _pb_bytes(140, _pb_bytes(2, _pb_bytes(1, out2_empty)))
        )
        conn.execute('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', (2, 132, 1, p2, b''))

        # Step 3: real python SyntaxError failure
        tc3 = _pb_bytes(2, 'run_command') + _pb_bytes(3, json.dumps({'CommandLine': "python3 -c 'print(\\\"hi\\\")'"}))
        out3 = 'Command exited with code 1.\n\nCommand output:\n  File "<string>", line 1\nSyntaxError: unexpected character after line continuation character\n'
        p3 = (
            _pb_bytes(5, _pb_bytes(1, _pb_varint(1, base_ts + 15)) + _pb_bytes(4, tc3) + _pb_bytes(8, _pb_varint(1, base_ts + 16)))
            + _pb_bytes(140, _pb_bytes(2, _pb_bytes(1, out3)))
        )
        conn.execute('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', (3, 132, 2, p3, b''))

        # Step 4: read_file with large output to measure carry-forward
        tc4 = _pb_bytes(2, 'read_file') + _pb_bytes(3, json.dumps({'Path': '/tmp/notes.md'}))
        out4 = 'x' * 3600  # 1000 est tokens
        p4 = (
            _pb_bytes(5, _pb_bytes(1, _pb_varint(1, base_ts + 20)) + _pb_bytes(4, tc4) + _pb_bytes(8, _pb_varint(1, base_ts + 21)))
            + _pb_bytes(140, _pb_bytes(2, _pb_bytes(1, out4)))
        )
        conn.execute('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', (4, 132, 1, p4, b''))

        # Step 5 & 6 timestamps for later generations (step 5 also carries an assistant reply, step_type=15)
        p5 = _pb_bytes(5, _pb_bytes(1, _pb_varint(1, base_ts + 30))) + _pb_bytes(
            20,
            _pb_bytes(1, 'AGY resolved the Wasmtime overflow issue in cranelift/codegen/src/isa/riscv64/inst.isle.'),
        )
        conn.execute('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', (5, 15, 1, p5, b''))
        for idx, offset in ((6, 40), (7, 50)):
            p = _pb_bytes(5, _pb_bytes(1, _pb_varint(1, base_ts + offset)))
            conn.execute('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', (idx, 20, 1, p, b''))

        # Generations: gen1 at step 5 (ctx 100k), gen2 at step 6 (ctx 110k), gen3 at step 7 (ctx 40k -> compaction!)
        for gidx, step_i, ctx, out_t, cached in (
            (1, 5, 100_000, 500, 80_000),
            (2, 6, 110_000, 600, 90_000),
            (3, 7, 40_000, 400, 30_000),
        ):
            usage = _pb_varint(2, ctx - cached) + _pb_varint(3, out_t) + _pb_varint(5, cached)
            ctx_msg = _pb_bytes(9, _pb_bytes(10, _pb_varint(1, ctx)))
            meta = _pb_bytes(1, _pb_bytes(4, usage) + ctx_msg + _pb_bytes(21, 'gemini-test'))
            packed_steps = _encode_varint(step_i)
            data = meta + _pb_bytes(2, packed_steps)
            conn.execute('INSERT INTO gen_metadata VALUES (?, ?)', (gidx, data))

        conn.commit()
    finally:
        conn.close()


def _make_claude_jsonl(path: Path, base_ts: int) -> None:
    def iso(off: int) -> str:
        return datetime.fromtimestamp(base_ts + off, tz=timezone.utc).isoformat()

    rows = [
        {
            'type': 'user',
            'sessionId': 'cl-sess-1',
            'uuid': 'u1',
            'timestamp': iso(0),
            'message': {'content': [{'type': 'text', 'text': 'Check repo status'}]},
        },
        # Streaming duplicate message id -> deduplicated by (sid, mid)
        {
            'type': 'assistant',
            'sessionId': 'cl-sess-1',
            'timestamp': iso(2),
            'message': {
                'id': 'msg-1',
                'model': 'claude-test',
                'usage': {'input_tokens': 1000, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 50000, 'output_tokens': 50},
                'content': [{'type': 'tool_use', 'id': 'tu-1', 'name': 'Bash', 'input': {'command': 'git status'}}],
            },
        },
        {
            'type': 'assistant',
            'sessionId': 'cl-sess-1',
            'timestamp': iso(3),
            'message': {
                'id': 'msg-1',
                'model': 'claude-test',
                'usage': {'input_tokens': 1000, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 99000, 'output_tokens': 120},
                'content': [{'type': 'tool_use', 'id': 'tu-1', 'name': 'Bash', 'input': {'command': 'git status'}}],
            },
        },
        {
            'type': 'user',
            'sessionId': 'cl-sess-1',
            'timestamp': iso(4),
            'message': {
                'content': [{'type': 'tool_result', 'tool_use_id': 'tu-1', 'is_error': True, 'content': 'fatal: not a git repository'}],
            },
        },
        {
            'type': 'assistant',
            'sessionId': 'cl-sess-1',
            'timestamp': iso(10),
            'message': {
                'id': 'msg-2',
                'model': 'claude-test',
                'usage': {'input_tokens': 1000, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 39000, 'output_tokens': 200},
                'content': [{'type': 'text', 'text': 'Claude confirmed sidebar card layout bug was in app/ui/cards.py.'}],
            },
        },
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')


def _make_codex_jsonl(path: Path, base_ts: int) -> None:
    def iso(off: int) -> str:
        return datetime.fromtimestamp(base_ts + off, tz=timezone.utc).isoformat()

    rows = [
        {'timestamp': iso(0), 'type': 'session_meta', 'payload': {'session_id': 'cx-sess-1'}},
        {'timestamp': iso(1), 'type': 'turn_context', 'payload': {'model': 'gpt-codex-test'}},
        {'timestamp': iso(1), 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'id': 'm0', 'content': [{'type': 'input_text', 'text': '# AGENTS.md instructions for /tmp/demo\nBoilerplate rules with Wasmtime keyword'}]}},
        {'timestamp': iso(2), 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'id': 'm1', 'content': [{'type': 'input_text', 'text': 'Run unittest'}]}},
        {'timestamp': iso(3), 'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c1', 'name': 'exec_command', 'arguments': json.dumps({'cmd': 'python3 -m unittest'})}},
        {'timestamp': iso(5), 'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': 'Process exited with code 1\nFAILED (failures=1)\nAssertionError: boom'}},
        {'timestamp': iso(8), 'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'id': 'm2', 'content': [{'type': 'output_text', 'text': 'Codex fixed statusbar tray spacing at x=1066 in desktop-panel.'}]}},
        # Duplicate consecutive token_count with same total_token_usage should dedupe
        {'timestamp': iso(6), 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'total_tokens': 50500, 'input_tokens': 50000, 'output_tokens': 500}, 'last_token_usage': {'input_tokens': 50000, 'cached_input_tokens': 40000, 'cache_write_input_tokens': 0, 'output_tokens': 500}}}},
        {'timestamp': iso(7), 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'total_token_usage': {'total_tokens': 50500, 'input_tokens': 50000, 'output_tokens': 500}, 'last_token_usage': {'input_tokens': 50000, 'cached_input_tokens': 40000, 'cache_write_input_tokens': 0, 'output_tokens': 500}}}},
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')


class TranscriptsTest(unittest.TestCase):
    def test_protobuf_decoder_handles_valid_and_malformed_bytes(self):
        blob = _pb_varint(1, 42) + _pb_bytes(2, _pb_bytes(3, 'hello'))
        self.assertEqual(transcripts.proto_first(blob, 1), 42)
        self.assertEqual(transcripts.proto_str(transcripts.proto_first(blob, 2, 3)), 'hello')
        self.assertIsNone(transcripts.parse_proto(b'\x00\x01'))  # field 0 invalid
        self.assertIsNone(transcripts.parse_proto(b'\x12\x05ab'))  # truncated length-delimited

    def test_timestamp_parsing(self):
        ref = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        self.assertAlmostEqual(transcripts.parse_timestamp_arg('24h', now=ref), ref.timestamp() - 86400, places=3)
        self.assertAlmostEqual(transcripts.parse_timestamp_arg('2026-12-08T12:00:00Z', now=ref), ref.timestamp(), places=3)
        with self.assertRaises(ValueError):
            transcripts.parse_timestamp_arg('not-a-date', now=ref)

    def test_end_to_end_cli_and_dump_across_all_agents(self):
        base_ts = int(datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy_dir = root / 'agy'
            agy_dir.mkdir()
            _make_agy_db(agy_dir / 'conv-1.db', base_ts)

            claude_dir = root / 'claude'
            _make_claude_jsonl(claude_dir / 'proj' / 'cl-sess-1.jsonl', base_ts)

            codex_dir = root / 'codex'
            _make_codex_jsonl(codex_dir / '2026' / '12' / '07' / 'rollout-1.jsonl', base_ts)

            dump_dir = root / 'dump'
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tools_catalog.main(
                    [
                        'transcripts',
                        '--agy-dir', str(agy_dir),
                        '--claude-dir', str(claude_dir),
                        '--codex-dir', str(codex_dir),
                        '--dump-dir', str(dump_dir),
                        '--json',
                    ],
                    root=root,
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['schema'], transcripts.SCHEMA)

            # AGY: 1 user turn, 3 tool calls, only 1 real error (rg exit 1 excluded), 3 gens, 1 compaction (110k -> 40k)
            agy = payload['agents']['agy']
            self.assertEqual(agy['sessions'], 1)
            self.assertEqual(agy['user_turns'], 1)
            self.assertEqual(agy['tool_calls'], 3)
            self.assertEqual(agy['real_errors'], 1)
            self.assertEqual(agy['generations'], 3)
            self.assertEqual(agy['compactions'], 1)

            # Claude: 1 user turn, 1 call (git_error), 2 deduped gens, 1 compaction (100k -> 40k)
            cl = payload['agents']['claude']
            self.assertEqual(cl['sessions'], 1)
            self.assertEqual(cl['user_turns'], 1)
            self.assertEqual(cl['tool_calls'], 1)
            self.assertEqual(cl['real_errors'], 1)
            self.assertEqual(cl['generations'], 2)
            self.assertEqual(cl['compactions'], 1)

            # Codex: 2 raw user records (1 boilerplate + 1 real), 1 assistant reply, 1 call (test_assertion_failure), 1 deduped gen
            cx = payload['agents']['codex']
            self.assertEqual(cx['sessions'], 1)
            self.assertEqual(cx['user_turns'], 2)
            self.assertEqual(cx['assistant_replies'], 1)
            self.assertEqual(cx['tool_calls'], 1)
            self.assertEqual(cx['real_errors'], 1)
            self.assertEqual(cx['generations'], 1)
            self.assertEqual(payload['agents']['agy']['assistant_replies'], 1)
            self.assertEqual(payload['agents']['claude']['assistant_replies'], 1)

            # Error categories present
            err_cats = {e['category']: e['count'] for e in payload['top_errors']}
            self.assertEqual(err_cats.get('python_syntax_quote_escape'), 1)
            self.assertEqual(err_cats.get('git_error'), 1)
            self.assertEqual(err_cats.get('test_assertion_failure'), 1)

            # Carry-forward: AGY read_file (3600 chars = 1000 tok) at ts+21 sits before 2 gens (step 5 @ +30, step 6 @ +40) before compaction at step 7 @ +50 -> ~2000 carried tokens
            read_lbl = next(item for item in payload['top_labels'] if item['label'] == 'READ tmp/scratch')
            self.assertEqual(read_lbl['raw_tokens'], 1000)
            self.assertEqual(read_lbl['carried_tokens'], 2000)

            # Dumped files exist and match counts
            for fname, expected in (('calls.jsonl', 5), ('gens.jsonl', 6), ('users.jsonl', 4), ('replies.jsonl', 3)):
                lines = (dump_dir / fname).read_text(encoding='utf-8').strip().splitlines()
                self.assertEqual(len(lines), expected)
            self.assertTrue((dump_dir / 'summary.json').is_file())

            dirs = ['--agy-dir', str(agy_dir), '--claude-dir', str(claude_dir), '--codex-dir', str(codex_dir)]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tools_catalog.main(['transcripts', *dirs, '--session', 'conv-1', '--json'], root=root)
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['totals']['sessions'], 1)
            self.assertEqual([r['kind'] for r in payload['timeline']].count('user'), 1)
            self.assertEqual([r['kind'] for r in payload['timeline']].count('assistant'), 1)
            self.assertEqual([r['kind'] for r in payload['timeline']].count('call'), 3)

            # Cross-agent conversation content search across assistant replies + user prompts (filtering AGENTS.md boilerplate)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tools_catalog.main(
                    ['transcripts', *dirs, '--since', 'all', '--search', r'Wasmtime|sidebar card|x=1066', '--json'],
                    root=root,
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['search']['total_hits'], 3)
            by_agent = {m['agent']: m for m in payload['search']['matches']}
            self.assertEqual(set(by_agent), {'agy', 'claude', 'codex'})
            self.assertIn('inst.isle', by_agent['agy']['excerpt'])
            self.assertEqual(by_agent['agy']['prompt_preview'], 'Run quick search and check tests')
            self.assertIn('app/ui/cards.py', by_agent['claude']['excerpt'])
            self.assertIn('desktop-panel', by_agent['codex']['excerpt'])
            self.assertEqual(by_agent['codex']['prompt_preview'], 'Run unittest')

            # User-role search links forward to the assistant's reply preview
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tools_catalog.main(
                    ['transcripts', *dirs, '--since', 'all', '--search', 'Run unittest', '--role', 'user', '--json'],
                    root=root,
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['search']['total_hits'], 1)
            self.assertIn('x=1066', payload['search']['matches'][0]['reply_preview'])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tools_catalog.main(['transcripts', *dirs, '--grep', r'git status|^nomatch', '--json'], root=root)
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload['grep']['agents']['claude'], {'calls': 1, 'sessions_hit': 1, 'sessions_total': 1})
            self.assertEqual(payload['grep']['agents']['agy']['calls'], 0)
            self.assertEqual(payload['totals']['tool_calls'], 1)
            self.assertEqual([r['tool'] for r in payload['timeline']], ['Bash'])

    def test_catalog_guard_targets_adhoc_transcript_parsing_only(self):
        guard = next(t for t in tools_catalog.BASE_GLOBAL_TOOLS if t['id'] == 'transcripts')['guard']
        shell = re.compile(guard['shell_regex'])
        for cmd in (
            "python3 -c 'import json; open(\"/x/brain/ab/.system_generated/logs/transcript.jsonl\")'",
            "python3 - <<'PY'\nimport glob; glob.glob('/home/z/.claude/projects/**/*.jsonl')\nPY",
            "sqlite3 ~/.gemini/antigravity-cli/conversations/ab.db 'select 1'",
            "tail -n 30 /x/logs/transcript.jsonl | python3 -c 'import sys'",
        ):
            self.assertTrue(shell.search(cmd), cmd)
        for cmd in (
            'python3 myself.py tools transcripts --session ab12',
            'rg -n transcript.jsonl docs/',
            'rg -l x ~/.claude/projects | python3 myself.py llm pipe -q errors',
            'python3 scratch/zd.py dump/calls.jsonl',
        ):
            self.assertFalse(shell.search(cmd), cmd)
        self.assertTrue(re.search(guard['write_path_regex'], '/tmp/scratch/parse.py'))
        self.assertFalse(re.search(guard['write_path_regex'], '/repo/memory_engine/transcripts.py'))


if __name__ == '__main__':
    unittest.main()
