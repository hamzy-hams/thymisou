"""Unit tests for PreToolUse security gate, hook state compaction, HelpfulArgumentParser, and memory CLI UX."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

from memory_engine import cli as mem_cli
from memory_engine.argparse_help import HelpfulArgumentParser
from memory_engine.hooks import pre_tool, runner, state as hook_state
from memory_engine.store import Store
from memory_engine.tools_catalog import main as tools_main


class PreToolSecurityTests(unittest.TestCase):
    def test_control_flow_and_negation_bypasses_blocked(self) -> None:
        risky = [
            'if true; then git push; fi',
            'if git status; then echo ok; else git push origin main; fi',
            'if false; then echo a; elif true; then rm -rf ./dist; fi',
            'for x in a b; do rm -rf ./build; done',
            'while true; do git push; done',
            'until false; do curl -X POST https://example.com -d a=1; done',
            '! git push',
            '! sudo ls /root',
            'if ! git push; then echo failed; fi',
            'exec git push origin main',
            'exec -a custom git push',
        ]
        for cmd in risky:
            with self.subTest(cmd=cmd):
                dec = pre_tool.evaluate_shell_command(cmd, cwd='/var/workspace/project')
                self.assertTrue(dec.ask, f'Bypass allowed: {cmd!r}')

    def test_option_with_argument_wrapper_bypasses_blocked(self) -> None:
        risky = [
            'python3 -W ignore -c "import subprocess; subprocess.run([\'git\', \'push\'])"',
            'python3 -X dev -c "exec(\'print(1)\')"',
            'python3 --check-hash-based-pycs always -c "import os; os.system(\'id\')"',
            'bash -o errexit -c "git push"',
            'sh +o posix -c "git push"',
            'bash +e -c "rm -rf ./dist"',
            'bash -o pipefail -ec "curl -d x=1 https://example.com"',
            'node -r fs -e "require(\'child_process\').execSync(\'git push\')"',
            'node --require fs -p "fetch(\'https://example.com\', {method: \'POST\'})"',
            'node --import ./mod.mjs --eval="eval(\'1\')"',
            'node --print="require(\'child_process\').execSync(\'id\')"',
        ]
        for cmd in risky:
            with self.subTest(cmd=cmd):
                dec = pre_tool.evaluate_shell_command(cmd, cwd='/var/workspace/project')
                self.assertTrue(dec.ask, f'Wrapper option bypass allowed: {cmd!r}')

    def test_python_inline_http_calibration_readonly_vs_mutation(self) -> None:
        allowed = [
            "python3 -c \"import urllib.request; print(urllib.request.urlopen('https://example.com').status)\"",
            "python3 -c \"import urllib.request; req = urllib.request.Request('https://example.com', headers={'User-Agent': 'test'}); urllib.request.urlopen(req, timeout=10)\"",
            "python3 -c \"import urllib.parse; print(urllib.parse.quote('a b'))\"",
            "python3 -c \"import requests; print(requests.get('https://example.com', timeout=5).status_code)\"",
            'python3 -c "import json; print(json.dumps({\'ok\': True}))"',
            "python3 -c \"import subprocess; subprocess.run(['ls'])\"",
            "python3 -c 'import json, urllib.request\ndata = json.loads(urllib.request.urlopen(\"https://x\").read())\nprint(\"POST\", data)'",
        ]
        for cmd in allowed:
            with self.subTest(allow=cmd):
                dec = pre_tool.evaluate_shell_command(cmd, cwd='/tmp/project')
                self.assertFalse(dec.ask, f'False positive on read-only python inline: {cmd!r}: {dec}')

        risky = [
            "python3 -c \"import urllib.request; urllib.request.urlopen('https://example.com', data=b'x=1')\"",
            "python3 -c \"import urllib.request; urllib.request.urlopen('https://example.com', b'x=1')\"",
            "python3 -c \"import urllib.request; urllib.request.Request('https://example.com', method='DELETE')\"",
            "python3 -c \"import urllib.request; urllib.request.urlretrieve('https://example.com/a', '/tmp/a')\"",
            "python3 -c \"import requests; requests.post('https://example.com', json={'a': 1})\"",
            "python3 -c \"import requests; requests.request('POST', 'https://example.com')\"",
            "python3 -c \"import http.client; http.client.HTTPSConnection('example.com')\"",
            "python3 -c \"import subprocess; subprocess.run(['git', 'push'])\"",
            "python3 -c \"import shutil; shutil.rmtree('./dir')\"",
        ]
        for cmd in risky:
            with self.subTest(ask=cmd):
                dec = pre_tool.evaluate_shell_command(cmd, cwd='/tmp/project')
                self.assertTrue(dec.ask, f'Missed mutating/risky python inline: {cmd!r}')

    def test_llm_worker_may_mention_protected_rule_files(self) -> None:
        with tempfile.TemporaryDirectory() as bank:
            def ask(cmd: str) -> bool:
                return pre_tool.evaluate_tool_call('Bash', {'command': cmd}, cwd=bank, root=bank).ask

            self.assertFalse(ask('git status | python3 myself.py llm pipe -q "summarize write_text in AGENTS.md"'))
            self.assertFalse(ask('python3 myself.py --root . llm ask -f AGENTS.md:1-50 -p "check write_text patterns in AGENTS.md"'))
            self.assertTrue(ask('python3 other.py -f AGENTS.md -p "check write_text patterns in AGENTS.md"'))

    def test_fail_closed_and_quote_aware(self) -> None:
        self.assertFalse(pre_tool.evaluate_shell_command('git commit -m "git push && rm -rf /"').ask)
        self.assertFalse(pre_tool.evaluate_shell_command('rm -rf /tmp/safe-dir-123').ask)
        self.assertFalse(pre_tool.evaluate_shell_command('S=/tmp/claude-1000/scratch/t1; rm -rf "$S" && mkdir -p "$S"').ask)
        self.assertFalse(pre_tool.evaluate_shell_command('export S=/var/tmp/work-1 && rm -rf "${S}/sub"').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('S=/var/www/app; rm -rf "$S"').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('S=/tmp/ok; S=/etc/bad; rm -rf "$S"').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('rm -rf "$UNSET_SCRATCH_VAR"').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('rm -rf /tmp/../etc/passwd').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('echo "unclosed quote').ask)

    def test_cd_moves_cwd_for_relative_rm_only_in_the_current_shell(self) -> None:
        tmp = '/tmp/claude-1000/x/scratchpad'
        for cmd in (f'S={tmp}; cd $S; rm -rf after', f'cd {tmp}/a && rm -rf ../b'):
            with self.subTest(allow=cmd):
                self.assertFalse(pre_tool.evaluate_shell_command(cmd, cwd='/srv/project').ask)
        for cmd in ('cd /srv/project && rm -rf build', '(cd /tmp/a); rm -rf foo', 'cd /tmp/a | cat; rm -rf foo',
                    'cd $UNKNOWN; rm -rf foo', 'cd ~/x; rm -rf foo', f'cd {tmp} && rm -rf ../../..'):
            with self.subTest(ask=cmd):
                self.assertTrue(pre_tool.evaluate_shell_command(cmd, cwd='/tmp/start').ask)

    def test_literal_command_variable_and_readonly_graphql(self) -> None:
        g = 'G="python3 /opt/tools/gerrit_cl.py"\n'
        self.assertFalse(pre_tool.evaluate_shell_command(g + '$G fetch a/b.cc --start 1').ask)
        self.assertTrue(pre_tool.evaluate_shell_command(g + '${G} reply 1 --apply').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('X="rm -rf /srv/data"; $X').ask)
        self.assertTrue(pre_tool.evaluate_shell_command('X=$(cat f); $X').ask)
        self.assertFalse(pre_tool.evaluate_shell_command("gh api graphql -f query='query { viewer { login } }'").ask)
        for cmd in ("gh api graphql -f query='mutation { addStar(input: {}) { clientMutationId } }'",
                    'gh api graphql -F query=@q.graphql', 'gh api graphql --input body.json',
                    'gh api repos/a/b/issues -f title=x'):
            with self.subTest(ask=cmd):
                self.assertTrue(pre_tool.evaluate_shell_command(cmd).ask)

    def test_python_subprocess_list_literal_calibration(self) -> None:
        allowed = [
            "python3 -c \"import subprocess; print(subprocess.check_output(['python3', 'myself.py', 'router', 'week', '--json']).decode())\"",
            "python3 -c \"import subprocess; subprocess.run(['gh', 'api', 'repos/owner/repo/issues'], check=True)\"",
            "python3 -c \"from subprocess import check_output as co; print(co(('git', 'status')))\"",
        ]
        for cmd in allowed:
            with self.subTest(allow=cmd):
                dec = pre_tool.evaluate_shell_command(cmd, cwd='/tmp/project')
                self.assertFalse(dec.ask, f'False positive on safe subprocess {cmd!r}: {dec}')

        risky = [
            "python3 -c \"import subprocess; subprocess.run(['git', 'push'])\"",
            "python3 -c \"import subprocess; subprocess.run(['gh', 'issue', 'create', '--title', 'x'])\"",
            "python3 -c \"import subprocess; subprocess.run('ls', shell=True)\"",
            "python3 -c \"import subprocess; cmd = ['ls']; subprocess.run(cmd)\"",
            "python3 -c \"import subprocess; subprocess.run(['python3', '-c', 'import os; os.system(\\\"id\\\")'])\"",
            "python3 -c \"import subprocess; f = subprocess.run; f(['git', 'push'])\"",
            "python3 -c \"import subprocess, requests; subprocess.run(['ls']); requests.post('https://example.com')\"",
        ]
        for cmd in risky:
            with self.subTest(ask=cmd):
                dec = pre_tool.evaluate_shell_command(cmd, cwd='/tmp/project')
                self.assertTrue(dec.ask, f'Missed risky subprocess {cmd!r}')
        with tempfile.TemporaryDirectory(prefix='myself-pt-state-') as tmp:
            old_state = os.environ.get('MYSELF_HOOKS_STATE')
            os.environ['MYSELF_HOOKS_STATE'] = tmp
            try:
                bad_agy = json.loads(runner.handle('agy', 'pre-tool-use', '{bad json'))
                self.assertEqual(bad_agy['decision'], 'force_ask')
            finally:
                if old_state is None:
                    os.environ.pop('MYSELF_HOOKS_STATE', None)
                else:
                    os.environ['MYSELF_HOOKS_STATE'] = old_state

    def test_inline_python_syntax_error_denied_with_heredoc_hint(self) -> None:
        broken = "python3 -c '\nimport json\nm = {}\nprint(f\"{m.get(\\\"key\\\")}\")\n'"
        reason = pre_tool.inline_python_syntax_error(broken)
        self.assertIn('SyntaxError', reason)
        self.assertIn("<<'PY'", reason)
        self.assertIn('SyntaxError', pre_tool.inline_python_syntax_error('cd /tmp && FOO=1 ' + broken))
        valid = [
            "python3 -c 'import json; print(json.dumps({\"a\": 1}))'",
            "python3 -c \"print(\\\"a\\\")\"",
            "python3 -c 'print(\"$HOME\"' ",
            "python3 - <<'PY'\nprint(\"x\")\nPY",
            "python3 script.py -c 'not python ('",
            "python3 -m json.tool -c",
            "rg -c 'def (' src",
        ]
        for cmd in valid:
            with self.subTest(valid=cmd):
                self.assertEqual(pre_tool.inline_python_syntax_error(cmd), '')
        with tempfile.TemporaryDirectory(prefix='myself-pt-state-') as tmp:
            old_state = os.environ.get('MYSELF_HOOKS_STATE')
            os.environ['MYSELF_HOOKS_STATE'] = tmp
            try:
                payload = json.dumps({'session_id': 'ut-pyc', 'cwd': tmp, 'hook_event_name': 'PreToolUse',
                                      'tool_name': 'Bash', 'tool_input': {'command': broken}})
                out = json.loads(runner.handle('claude', 'pre-tool-use', payload))
                self.assertEqual(out['hookSpecificOutput']['permissionDecision'], 'deny')
            finally:
                if old_state is None:
                    os.environ.pop('MYSELF_HOOKS_STATE', None)
                else:
                    os.environ['MYSELF_HOOKS_STATE'] = old_state


class HookStateCompactionTests(unittest.TestCase):
    def test_parse_checkpoint_rejects_prose_mention_and_resets_tokens(self) -> None:
        prose_line = json.dumps({'type': 'PLANNER_RESPONSE', 'content': 'check "type":"CHECKPOINT" handling'})
        self.assertIsNone(hook_state.SessionState._parse_checkpoint_line(prose_line))

        cp_line = json.dumps({
            'type': 'CHECKPOINT',
            'step_index': 42,
            'created_at': '2026-11-21T10:00:00+07:00',
        })
        parsed = hook_state.SessionState._parse_checkpoint_line(cp_line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], 42)
        self.assertGreater(parsed[1], 0.0)


class HelpfulParserAndMemoryCliTests(unittest.TestCase):
    def test_helpful_parser_flag_before_subcommand_and_cutoff(self) -> None:
        p = HelpfulArgumentParser(prog='demo')
        sub = p.add_subparsers(dest='cmd', required=True)
        t = sub.add_parser('today', help='Show today')
        t.add_argument('--json', action='store_true', help='JSON output')
        t.add_argument('--deadline', help='Deadline')

        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            p.parse_args(['--json', 'today'])
        self.assertEqual(ctx.exception.code, 2)
        msg = err.getvalue()
        self.assertIn('AFTER the subcommand', msg)
        self.assertNotIn('Did you mean --json (for --json)', msg)

        err2 = io.StringIO()
        with redirect_stderr(err2), self.assertRaises(SystemExit):
            p.parse_args(['today', '--badflag'])
        self.assertNotIn('Did you mean', err2.getvalue())

    def test_memory_doctor_compact_vs_full_and_retract_reason_and_no_auto_init(self) -> None:
        with tempfile.TemporaryDirectory(prefix='myself-cli-ux-') as tmp:
            uninit = Path(tmp) / 'empty'
            uninit.mkdir()
            err = io.StringIO()
            with redirect_stderr(err):
                code = mem_cli.main(['--root', str(uninit), 'search', 'hello'])
            self.assertEqual(code, 1)
            self.assertFalse((uninit / '.index').exists())
            self.assertFalse((uninit / 'views').exists())

            bank = Path(tmp) / 'bank'
            bank.mkdir()
            store = Store(bank)
            res = store.remember(
                key='test.fact', title='Test Fact', topic='learned', kind='fact',
                basis='explicit', text='Initial text', sources=['conversation:test-1'],
            )
            out_compact = io.StringIO()
            with redirect_stdout(out_compact):
                rc = mem_cli.main(['--root', str(bank), 'doctor'])
            self.assertEqual(rc, 0)
            payload = json.loads(out_compact.getvalue())
            self.assertEqual(payload['mode'], 'compact')
            self.assertIn('counts', payload)
            self.assertEqual(payload['counts']['session_references'], 1)

            out_full = io.StringIO()
            with redirect_stdout(out_full):
                rc_full = mem_cli.main(['--root', str(bank), 'doctor', '--full'])
            self.assertEqual(rc_full, 0)
            payload_full = json.loads(out_full.getvalue())
            self.assertIsInstance(payload_full['session_references'], list)

            out_harm = io.StringIO()
            with redirect_stdout(out_harm):
                rc_harm = mem_cli.main(['--root', str(bank), 'harmonize'])
            self.assertEqual(rc_harm, 0)
            harm_compact = json.loads(out_harm.getvalue())
            self.assertEqual(harm_compact['mode'], 'compact')
            self.assertIn('fragmented_project_states_items', harm_compact)

            out_harm_full = io.StringIO()
            with redirect_stdout(out_harm_full):
                rc_harm_full = mem_cli.main(['--root', str(bank), 'harmonize', '--full'])
            self.assertEqual(rc_harm_full, 0)
            harm_full = json.loads(out_harm_full.getvalue())
            self.assertNotIn('mode', harm_full)

            out_ret = io.StringIO()
            with redirect_stdout(out_ret):
                rc_ret = mem_cli.main([
                    '--root', str(bank), 'retract', res['id'],
                    '--expected-digest', res['digest'],
                    '--reason', 'No longer valid',
                    '--json',
                ])
            self.assertEqual(rc_ret, 0)
            self.assertTrue(json.loads(out_ret.getvalue())['id'])

            err_typo = io.StringIO()
            with redirect_stderr(err_typo):
                rc_typo = tools_main(['log_friction'], root=bank)
            self.assertEqual(rc_typo, 1)
            self.assertIn('log-friction', err_typo.getvalue())

            out_des = io.StringIO()
            with redirect_stdout(out_des):
                rc_des = tools_main(['log-friction', '--kind', 'design', '--summary', 'Design note', '--json'], root=bank)
            self.assertEqual(rc_des, 0)
            self.assertEqual(json.loads(out_des.getvalue())['level'], 'design')


class InvariantBlockerAndOverviewTests(unittest.TestCase):
    def test_persistent_invariant_denies_and_structure_overview(self) -> None:
        from memory_engine.hooks import adapters, runner, state as hook_state
        from memory_engine.tools_catalog import render_structure_and_tools_overview

        with tempfile.TemporaryDirectory() as tmp:
            bank = Path(tmp) / 'bank'
            other = Path(tmp) / 'other_repo'
            state_dir = Path(tmp) / 'hook-state'
            (bank / 'views').mkdir(parents=True)
            (bank / 'facts' / 'learned').mkdir(parents=True)
            (bank / 'sources' / 'evidence').mkdir(parents=True)
            other.mkdir(parents=True)
            (bank / '.myself-layout').write_text('layout=v2\n', encoding='utf-8')
            (bank / 'AGENTS.md').write_text('# Bank Rules\n', encoding='utf-8')
            (bank / 'views' / 'boot.md').write_text('# Boot\n', encoding='utf-8')
            (bank / 'views' / 'child.md').write_text('# Child\n', encoding='utf-8')
            (bank / 'views' / 'active_state.md').write_text('# Active\n', encoding='utf-8')
            (bank / 'facts' / 'learned' / 'a.md').write_text('fact\n', encoding='utf-8')
            (other / 'AGENTS.md').write_text('# Repo Rules\n', encoding='utf-8')

            old_state = os.environ.get('MYSELF_HOOKS_STATE')
            old_local = os.environ.get('MYSELF_IGNORE_LOCAL_TOOLS')
            os.environ['MYSELF_HOOKS_STATE'] = str(state_dir)
            os.environ['MYSELF_IGNORE_LOCAL_TOOLS'] = '1'
            try:
                # 1. Structure & Tier-1 overview appears in parent & child session_block
                ov_full = render_structure_and_tools_overview(bank, compact=False)
                ov_comp = render_structure_and_tools_overview(bank, compact=True)
                self.assertIn('## Myself Structure & Core Tools', ov_full)
                self.assertIn('memory', ov_full)
                self.assertIn('hooks', ov_full)
                self.assertIn('## Myself Structure & Core Tools', ov_comp)

                sid = 'ut-inv-blocker'
                start_payload = json.dumps({
                    'session_id': sid, 'hook_event_name': 'SessionStart',
                    'source': 'startup', 'cwd': str(other),
                })
                start_out = json.loads(runner.handle('claude', 'session-start', start_payload, root=bank, part='core'))
                ctx_txt = start_out['hookSpecificOutput']['additionalContext']
                self.assertIn('## Myself Structure & Core Tools', ctx_txt)
                self.assertLessEqual(len(ctx_txt), runner.PART_LIMIT)

                child_ev = adapters.HookEvent(agent='claude', kind='session-start', session_id='ut-inv-child', source='startup', cwd=str(other))
                child_blk, _ = runner.session_block(child_ev, hook_state.SessionState('claude', 'ut-inv-child'), bank, 'child')
                self.assertIn('## Myself Structure & Core Tools', child_blk)

                def check_claude(tool_name: str, tool_input: dict, cwd: str = str(bank)) -> dict | str:
                    payload = json.dumps({
                        'session_id': sid, 'hook_event_name': 'PreToolUse', 'cwd': cwd,
                        'tool_name': tool_name, 'tool_input': tool_input,
                    })
                    raw = runner.handle('claude', 'pre-tool-use', payload, root=bank)
                    return json.loads(raw) if raw else ''

                # 2. Persistent deny on managed memory & derived views direct edit (1st and 2nd try)
                for _ in range(2):
                    res = check_claude('Edit', {'file_path': str(bank / 'facts/learned/a.md'), 'old_string': 'fact', 'new_string': 'hack'})
                    self.assertIsInstance(res, dict)
                    self.assertEqual(res['hookSpecificOutput']['permissionDecision'], 'deny')
                    self.assertIn('memory remember|revise|retract', res['hookSpecificOutput']['permissionDecisionReason'])
                res_view = check_claude('Bash', {'command': f'echo x > {bank}/views/active_state.md'})
                self.assertEqual(res_view['hookSpecificOutput']['permissionDecision'], 'deny')
                # Unrelated file write outside bank is allowed
                self.assertEqual(check_claude('Write', {'file_path': str(other / 'notes.md'), 'content': 'ok'}), '')

                # 3. Persistent deny on redundant read of views/boot.md or bank AGENTS.md
                for _ in range(2):
                    r_boot = check_claude('Read', {'file_path': str(bank / 'views/boot.md')})
                    self.assertEqual(r_boot['hookSpecificOutput']['permissionDecision'], 'deny')
                    r_cat = check_claude('Bash', {'command': f'cat {bank}/AGENTS.md'})
                    self.assertEqual(r_cat['hookSpecificOutput']['permissionDecision'], 'deny')
                # Reading another repo's AGENTS.md is allowed
                self.assertEqual(check_claude('Read', {'file_path': str(other / 'AGENTS.md')}), '')

                # 4. Persistent deny on rg without explicit path; allow pipes, redirects, --files, explicit path
                for bad_rg in ('rg "foo"', 'rg -n "foo"', 'rg -e "foo"', 'rg -nC 2 "foo"'):
                    for _ in range(2):
                        r_rg = check_claude('Bash', {'command': bad_rg})
                        self.assertEqual(r_rg['hookSpecificOutput']['permissionDecision'], 'deny', bad_rg)
                for good_rg in ('rg "foo" .', 'rg -e "foo" src/', 'rg --files', 'echo hi | rg "hi"', 'rg "hi" < /dev/null'):
                    self.assertEqual(check_claude('Bash', {'command': good_rg}), '', good_rg)

                # 5. Persistent deny on agent-browser without --session; allow with --session / env / --help
                for _ in range(2):
                    r_ab = check_claude('Bash', {'command': 'agent-browser open https://example.com'})
                    self.assertEqual(r_ab['hookSpecificOutput']['permissionDecision'], 'deny')
                    self.assertIn('--session', r_ab['hookSpecificOutput']['permissionDecisionReason'])
                for good_ab in (
                    'agent-browser --session qa1 open https://example.com',
                    'agent-browser --session=qa1 read https://example.com',
                    'AGENT_BROWSER_SESSION=qa1 agent-browser close',
                    'agent-browser --help',
                ):
                    self.assertEqual(check_claude('Bash', {'command': good_ab}), '', good_ab)

                # 6. Persistent deny on piped stdin overwritten by heredoc or malformed closing delimiter
                bad_pipe_heredoc = "apify_ops.py brief --json | python3 - <<'PY'\nimport sys, json\njson.load(sys.stdin)\nPY"
                r_ph = check_claude('Bash', {'command': bad_pipe_heredoc})
                self.assertEqual(r_ph['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertIn('fd 0', r_ph['hookSpecificOutput']['permissionDecisionReason'])

                bad_close_delim = "python3 - <<'PY'\nprint(1)\nPY | head -n 5"
                r_cd = check_claude('Bash', {'command': bad_close_delim})
                self.assertEqual(r_cd['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertIn('closing line', r_cd['hookSpecificOutput']['permissionDecisionReason'])

                for good_heredoc in (
                    "python3 - <<'PY' | head -n 5\nprint(1)\nPY",
                    'echo \'{"a":1}\' | python3 -c \'import sys, json; print(json.load(sys.stdin)["a"])\'',
                    "echo hi | cat 3<<'EOF'\nmeta\nEOF",
                ):
                    self.assertEqual(check_claude('Bash', {'command': good_heredoc}), '', good_heredoc)
            finally:
                if old_state is None:
                    os.environ.pop('MYSELF_HOOKS_STATE', None)
                else:
                    os.environ['MYSELF_HOOKS_STATE'] = old_state
                if old_local is None:
                    os.environ.pop('MYSELF_IGNORE_LOCAL_TOOLS', None)
                else:
                    os.environ['MYSELF_IGNORE_LOCAL_TOOLS'] = old_local


if __name__ == '__main__':
    unittest.main()
