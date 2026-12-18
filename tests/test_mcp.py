"""Tests for Thymisou (`tymis`) MCP stdio server, branding/env fallback, and gemini/cursor/windsurf installers."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from memory_engine import brand
from memory_engine.dist import init_bank
from memory_engine.filesystem import bank_root, config_dir
from memory_engine.hooks import adapters, install, runner
from memory_engine.mcp_server import McpServer

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestMcpServerAndIntegrations(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='thymisou-mcp-test-')
        self.root = Path(self._tmp.name) / 'bank'
        init_bank(self.root, c_root=REPO_ROOT)

    def tearDown(self):
        self._tmp.cleanup()

    def test_ndjson_handshake_resources_and_crud_flow(self):
        server = McpServer(self.root)
        long_body = (
            'This architecture note documents the Markdown-first storage design, '
            'deterministic SQLite FTS5 indexing, cryptographic SHA-256 provenance snapshots, '
            'and compare-and-swap revision locking across parallel coding agents. '
            'All derived views can be rebuilt deterministically from canonical Markdown files.'
        )
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26'}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized', 'params': {}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'ping', 'params': {}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'resources/list', 'params': {}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'resources/read', 'params': {'uri': 'thymisou://bank/boot'}},
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/list', 'params': {}},
            {
                'jsonrpc': '2.0',
                'id': 6,
                'method': 'tools/call',
                'params': {
                    'name': 'memory_remember',
                    'arguments': {
                        'key': 'architecture.storage',
                        'title': 'Markdown-first storage architecture',
                        'body': long_body,
                        'kind': 'decision',
                        'scope': 'project:thymisou',
                        'basis': 'explicit',
                    },
                },
            },
        ]
        in_buf = io.BytesIO(
            b''.join(json.dumps(r).encode('utf-8') + b'\n' for r in requests)
        )
        out_buf = io.BytesIO()
        rc = server.serve(in_buf, out_buf)
        self.assertEqual(rc, 0)

        lines = [json.loads(line) for line in out_buf.getvalue().decode('utf-8').splitlines() if line.strip()]
        # Notification emits no response, so 6 responses for 6 requests with ids.
        self.assertEqual(len(lines), 6)
        by_id = {m['id']: m for m in lines}

        self.assertEqual(by_id[1]['result']['protocolVersion'], '2025-03-26')
        self.assertEqual(by_id[1]['result']['serverInfo']['name'], 'thymisou')
        self.assertEqual(by_id[2]['result'], {})
        res_uris = {r['uri'] for r in by_id[3]['result']['resources']}
        self.assertIn('thymisou://bank/boot', res_uris)
        self.assertIn('thymisou://bank/agents', res_uris)
        self.assertIn('Core context', by_id[4]['result']['contents'][0]['text'])
        tool_names = {t['name'] for t in by_id[5]['result']['tools']}
        self.assertTrue({'memory_context', 'memory_search', 'memory_read', 'memory_remember',
                         'memory_revise', 'memory_retract', 'llm_ask'} <= tool_names)

        rem_res = by_id[6]['result']
        self.assertFalse(rem_res['isError'], rem_res)
        created = json.loads(rem_res['content'][0]['text'])
        rec_id = created['id']

        # Search -> Read (get digest) -> Revise (stale digest fails, sharp shrink fails, valid succeeds) -> Context -> Retract
        search_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
            'params': {'name': 'memory_search', 'arguments': {'queries': ['Markdown-first storage']}},
        })
        self.assertFalse(search_resp['result']['isError'])
        self.assertIn(rec_id, search_resp['result']['content'][0]['text'])

        read_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call',
            'params': {'name': 'memory_read', 'arguments': {'target': rec_id, 'show_meta': True}},
        })
        self.assertFalse(read_resp['result']['isError'])
        meta_rows = json.loads(read_resp['result']['content'][0]['text'])
        digest = meta_rows[0]['digest']

        shrink_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
            'params': {
                'name': 'memory_revise',
                'arguments': {
                    'record_id_or_key': rec_id,
                    'expected_digest': digest,
                    'body': 'Too short.',
                },
            },
        })
        self.assertTrue(shrink_resp['result']['isError'])

        rev_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call',
            'params': {
                'name': 'memory_revise',
                'arguments': {
                    'record_id_or_key': 'architecture.storage',
                    'expected_digest': digest,
                    'body': long_body + ' Revised via MCP with valid CAS digest.',
                },
            },
        })
        self.assertFalse(rev_resp['result']['isError'], rev_resp)
        rev_data = json.loads(rev_resp['result']['content'][0]['text'])
        new_id = rev_data['id']

        ctx_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call',
            'params': {'name': 'memory_context', 'arguments': {'topic': 'Markdown-first storage'}},
        })
        self.assertFalse(ctx_resp['result']['isError'])
        self.assertIn('Revised via MCP', ctx_resp['result']['content'][0]['text'])

        read_new = server.handle_message({
            'jsonrpc': '2.0', 'id': 12, 'method': 'tools/call',
            'params': {'name': 'memory_read', 'arguments': {'target': new_id, 'show_meta': True}},
        })
        new_digest = json.loads(read_new['result']['content'][0]['text'])[0]['digest']

        stale_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 13, 'method': 'tools/call',
            'params': {
                'name': 'memory_revise',
                'arguments': {
                    'record_id_or_key': new_id,
                    'expected_digest': '0' * 64,
                    'body': long_body + ' Stale digest should create conflict proposal.',
                },
            },
        })
        self.assertTrue(stale_resp['result']['isError'])
        self.assertIn('conflict proposal', stale_resp['result']['content'][0]['text'])

        retract_resp = server.handle_message({
            'jsonrpc': '2.0', 'id': 14, 'method': 'tools/call',
            'params': {
                'name': 'memory_retract',
                'arguments': {
                    'record_id': new_id,
                    'expected_digest': new_digest,
                    'reason': 'Superseded by newer design test.',
                },
            },
        })
        self.assertFalse(retract_resp['result']['isError'], retract_resp)

    def test_content_length_framing(self):
        server = McpServer(self.root)
        payload = json.dumps({'jsonrpc': '2.0', 'id': 'cl-1', 'method': 'ping', 'params': {}}).encode('utf-8')
        raw_in = f'Content-Length: {len(payload)}\r\n\r\n'.encode('ascii') + payload
        out_buf = io.BytesIO()
        self.assertEqual(server.serve(io.BytesIO(raw_in), out_buf), 0)
        raw_out = out_buf.getvalue().decode('utf-8')
        self.assertTrue(raw_out.startswith('Content-Length: '))
        _, body = raw_out.split('\r\n\r\n', 1)
        self.assertEqual(json.loads(body), {'jsonrpc': '2.0', 'id': 'cl-1', 'result': {}})

    def test_gemini_cursor_windsurf_install_status_doctor_uninstall(self):
        home = Path(self._tmp.name) / 'home'
        bdir = Path(self._tmp.name) / 'backup'
        sdir = Path(self._tmp.name) / 'state'
        (home / '.gemini').mkdir(parents=True)
        (home / '.cursor').mkdir(parents=True)
        (home / '.codeium/windsurf/memories').mkdir(parents=True)

        orig_cursor_mcp = '{\n  "mcpServers": {\n    "other": {"command": "echo", "args": ["ok"]}\n  }\n}\n'
        orig_windsurf_rules = '# Existing Windsurf Rules\nKeep diffs small.\n'
        (home / '.cursor/mcp.json').write_text(orig_cursor_mcp, encoding='utf-8')
        (home / '.codeium/windsurf/memories/global_rules.md').write_text(orig_windsurf_rules, encoding='utf-8')

        saved = {k: os.environ.get(k) for k in ('MYSELF_HOOKS_BACKUP_DIR', 'MYSELF_HOOKS_STATE', 'TYMIS_HOOKS_STATE')}
        os.environ['MYSELF_HOOKS_BACKUP_DIR'] = str(bdir)
        os.environ['MYSELF_HOOKS_STATE'] = str(sdir)
        os.environ.pop('TYMIS_HOOKS_STATE', None)
        try:
            targets = ('gemini', 'cursor', 'windsurf')
            res1 = install.install_agents(self.root, agents=targets, home=home, c_root=REPO_ROOT)
            self.assertTrue(all(r['changed'] for r in res1), res1)
            res2 = install.install_agents(self.root, agents=targets, home=home, c_root=REPO_ROOT)
            self.assertTrue(all(not r['changed'] for r in res2), res2)

            for ag in targets:
                st = install.agent_status(self.root, ag, home=home)
                self.assertTrue(st['hooks_installed'] and st['bridge_installed'], st)

            # Preserves existing MCP server and Windsurf rules
            cur_mcp = json.loads((home / '.cursor/mcp.json').read_text(encoding='utf-8'))
            self.assertIn('other', cur_mcp['mcpServers'])
            self.assertIn('thymisou', cur_mcp['mcpServers'])
            self.assertIn('Keep diffs small.', (home / '.codeium/windsurf/memories/global_rules.md').read_text(encoding='utf-8'))

            # Doctor passes for gemini, cursor, and windsurf
            doc = install.run_doctor(self.root, agents=targets, home=home)
            self.assertTrue(doc['ok'], json.dumps(doc, indent=2))

            # Uninstall restores seeded files and removes newly generated files
            install.uninstall_agents(self.root, agents=targets, home=home)
            self.assertEqual((home / '.cursor/mcp.json').read_text(encoding='utf-8'), orig_cursor_mcp)
            self.assertEqual((home / '.codeium/windsurf/memories/global_rules.md').read_text(encoding='utf-8'), orig_windsurf_rules)
            self.assertFalse((home / '.cursor/rules/thymisou.mdc').exists())
            self.assertFalse((home / '.gemini/settings.json').exists())
        finally:
            for k, val in saved.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    def test_tymis_env_fallback_and_cli_entrypoint(self):
        alt_bank = Path(self._tmp.name) / 'alt-bank'
        alt_cfg = Path(self._tmp.name) / 'alt-cfg'
        alt_bank.mkdir()
        alt_cfg.mkdir()

        saved = {
            k: os.environ.get(k)
            for k in ('TYMIS_BANK_ROOT', 'MYSELF_BANK_ROOT', 'TYMIS_CONFIG_HOME', 'MYSELF_CONFIG_HOME')
        }
        try:
            os.environ['TYMIS_BANK_ROOT'] = str(alt_bank)
            os.environ['MYSELF_BANK_ROOT'] = str(self.root)
            os.environ['TYMIS_CONFIG_HOME'] = str(alt_cfg)
            os.environ['MYSELF_CONFIG_HOME'] = str(self.root)
            self.assertEqual(bank_root(), alt_bank.resolve())
            self.assertEqual(config_dir(), alt_cfg.resolve())

            os.environ.pop('TYMIS_BANK_ROOT', None)
            self.assertEqual(bank_root(), self.root.resolve())
        finally:
            for k, val in saved.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

        tymis_script = REPO_ROOT / 'tymis.py'
        self.assertTrue(tymis_script.is_file())
        proc = subprocess.run(
            [sys.executable, str(tymis_script), '--root', str(self.root), 'memory', 'doctor'],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == '__main__':
    unittest.main()
