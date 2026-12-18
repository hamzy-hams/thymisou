"""Tests for modular memory engine, onboarding lifecycle, tools.local.json merge, and distribution export."""
from __future__ import annotations

import ast
import contextlib
from datetime import date, datetime
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from memory_engine.cli import myself_main
from memory_engine.composer import JAKARTA, compose_context, render_context
from memory_engine.dist import export_dist, init_bank, load_privacy_config, scan_privacy
from memory_engine.hooks import adapters, gate, install, runner
from memory_engine.store import Store
from memory_engine.tools_catalog import load_catalog, resolve_project_tools


class ModularDistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='myself-modular-ut-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_dynamic_owner_name_and_onboarding_lifecycle(self):
        # 1. Seed bank with templates/onboarding.md and AGENTS.md
        (self.root / 'templates').mkdir(parents=True)
        (self.root / 'templates/onboarding.md').write_text('# Onboarding Template\n', encoding='utf-8')
        (self.root / 'AGENTS.md').write_text('# Shared Rules\n', encoding='utf-8')
        res = init_bank(self.root)
        self.assertTrue(res['ok'])
        self.assertTrue(res['onboarding_active'])
        self.assertTrue((self.root / 'onboarding.md').is_file())

        # Default owner before onboarding is 'User'
        boot_before = (self.root / 'views/boot.md').read_text(encoding='utf-8')
        self.assertIn('# Core context: User', boot_before)

        # Hook session-start includes ONBOARDING notice while onboarding.md exists
        with tempfile.TemporaryDirectory() as state_tmp:
            with patch.dict('os.environ', {'MYSELF_HOOKS_STATE': state_tmp}):
                s_in = json.dumps({'session_id': 'onb-1', 'source': 'startup', 'cwd': '/tmp'})
                out_core = json.loads(runner.handle('claude', 'session-start', s_in, root=self.root, part='core'))
                self.assertIn('NEW USER ONBOARDING ACTIVE', out_core['hookSpecificOutput']['additionalContext'])

        # 2. Simulate completing onboarding: write source, remember identity.aliases, remove onboarding.md
        src = self.root / 'sources/onboarding/initial-setup.md'
        src.parent.mkdir(parents=True)
        src.write_text('User chose nickname Arka.\n', encoding='utf-8')

        store = Store(self.root, today=date(2026, 10, 30))
        store.remember(
            key='identity.aliases',
            title='Identity and aliases of Arka',
            topic='identity',
            kind='fact',
            basis='explicit',
            aliases=['Arka', 'arkadev'],
            pinned=True,
            summary='Nickname: Arka; software engineer.',
            sources=['../../sources/onboarding/initial-setup.md'],
            text='Nickname: Arka (arkadev).',
        )
        (self.root / 'onboarding.md').unlink()

        # Boot view and profile view now dynamically use 'Arka'
        boot_after = (self.root / 'views/boot.md').read_text(encoding='utf-8')
        profile_after = (self.root / 'views/profile.md').read_text(encoding='utf-8')
        self.assertIn('# Core context: Arka', boot_after)
        self.assertIn('# Arka Profile', profile_after)

        # Gate recognizes 'hello arka' as greeting (ack) via identity.aliases
        clean_env = {'MYSELF_HOOKS': '', 'MYSELF_SESSION_ROLE': ''}
        self.assertEqual(gate.decide('hello arka', 0, env=clean_env, root=self.root).reason, 'ack')

        # Hook session-start no longer shows onboarding notice
        with tempfile.TemporaryDirectory() as state_tmp:
            with patch.dict('os.environ', {'MYSELF_HOOKS_STATE': state_tmp}):
                s_in = json.dumps({'session_id': 'onb-2', 'source': 'startup', 'cwd': '/tmp'})
                out_core = json.loads(runner.handle('claude', 'session-start', s_in, root=self.root, part='core'))
                self.assertNotIn('NEW USER ONBOARDING ACTIVE', out_core['hookSpecificOutput']['additionalContext'])

    def test_tools_catalog_generic_vs_local_merge(self):
        init_bank(self.root)
        with patch.dict('os.environ', {'MYSELF_IGNORE_LOCAL_TOOLS': '1'}):
            tools, workflows, projects = load_catalog(self.root)
            self.assertEqual(projects, {})
            self.assertIn('new-tool-registration', workflows)
            self.assertIn('friction-retro', workflows)
            self.assertNotIn('wa-to-router', workflows)

        # Add custom tools.local.json in self.root
        local_cfg = {
            'schema': 'myself.tools.local/v1',
            'global_tools': [{
                'id': 'custom-runner',
                'name': 'Custom Runner',
                'tier': 'tier-1',
                'mode': 'cli',
                'command': 'custom-runner --run',
                'when_to_use': 'Runs a local project-specific runner.',
            }],
            'workflows': {},
            'project_catalogs': {
                'orion': {
                    'key': 'orion',
                    'name': 'Orion Project',
                    'aliases': ['orion'],
                    'repo_path': '/tmp/orion',
                    'catalog_path': '/tmp/orion/docs/developer-tools/README.md',
                    'inventory_path': None,
                    'rules_path': '/tmp/orion/AGENTS.md',
                    'summary': 'Orion developer tools.',
                }
            },
        }
        (self.root / 'rules').mkdir(parents=True, exist_ok=True)
        (self.root / 'rules/tools.local.json').write_text(json.dumps(local_cfg), encoding='utf-8')
        matched = resolve_project_tools('orion', root=self.root)
        self.assertIsNotNone(matched)
        self.assertEqual(matched['name'], 'Orion Project')

    def test_standalone_composer_and_unified_myself_cli(self):
        init_bank(self.root)
        store = Store(self.root)
        store.remember(
            key='project.orion',
            title='Orion Project Status',
            topic='projects',
            kind='state',
            basis='observed',
            scope='project:orion',
            sources=['conversation:test'],
            text='Orion is ready for testing.',
        )
        # Simulate standalone environment without personal_app
        with patch('memory_engine.composer._read_router_snapshot', None), \
             patch('memory_engine.composer._read_activity_snapshot', None):
            ctx = compose_context(self.root, 'Orion', now=datetime.now(JAKARTA), project='orion')
            self.assertEqual(ctx['status'], 'available')
            self.assertEqual(ctx['router']['status'], 'not_installed')
            self.assertEqual(ctx['activity']['status'], 'not_installed')
            rendered = render_context(ctx)
            self.assertIn('## Personal memory', rendered)
            self.assertIn('Orion Project Status', rendered)
            self.assertNotIn('## Router — active plan', rendered)

            ctx = compose_context(self.root, 'Orion', now=datetime.now(JAKARTA), project='orion', no_core=True)
            item = ctx['memory']['items'][0]
            item['content_truncated'] = True
            item['body'] = 'Orion is ready.\n[Excerpt truncated; open source for full text.]'
            compact = render_context(ctx, compact=True)
            meta = compact.split('### Orion Project Status\n', 1)[1].splitlines()[0]
            self.assertTrue(meta.startswith(f"{item['path']}:L{item['line']} · observed · "))
            self.assertIn('truncated: read ID --outline/--query', meta)
            self.assertNotIn(f"ID {item['id']}", meta)
            self.assertNotIn(item['digest'], compact)
            self.assertNotIn('Status: available', compact)
            self.assertNotIn('[Excerpt truncated', compact)
            self.assertIn('> Orion is ready.', compact)

        code = myself_main(['--root', str(self.root), 'memory', 'doctor'])
        self.assertEqual(code, 0)
        self.assertEqual(scan_privacy(self.root), [])

    def test_export_dist_privacy_and_layout(self):
        repo_root = Path(__file__).resolve().parents[1]
        if not (repo_root / 'templates/onboarding.md').is_file():
            self.skipTest('templates/onboarding.md not present in this root')
        with tempfile.TemporaryDirectory(prefix='myself-dist-ut-') as target_tmp:
            target = Path(target_tmp) / 'dist'
            res = export_dist(repo_root, target, run_tests=False)
            self.assertTrue(res['ok'])
            self.assertEqual(res['privacy_violations'], [])
            self.assertTrue((target / 'README.md').is_file())
            self.assertTrue((target / 'LICENSE').is_file())
            self.assertTrue((target / '.github/workflows/ci.yml').is_file())
            self.assertTrue((target / 'templates/AGENTS.md').is_file())
            self.assertTrue((target / 'templates/TOOLS.md').is_file())
            self.assertTrue((target / 'memory_engine/_bundled/templates/onboarding.md').is_file())
            self.assertTrue((target / 'memory_engine/_bundled/docs/system/hooks.md').is_file())
            for rel in ('docs/protocol/PROTOCOL.md', 'docs/protocol/DELEGATION.md',
                        'docs/system/hooks.md', 'docs/system/retrieval.md', 'docs/system/design.md'):
                self.assertTrue((target / rel).is_file(), f'Missing exported doc: {rel}')
            for absent in ('onboarding.md', 'AGENTS.md', 'views', 'facts', 'projects', 'episodes', 'sources',
                           'active_state.md', 'profile.md', 'preferences.md', 'projects.md', 'finance.md',
                           'interests.md', 'log_history.md', 'pending_questions.md', 'personal_app',
                           'memory/tools.local.json', '.index'):
                self.assertFalse((target / absent).exists(), f'{absent} must not exist in dist code repo')

            bank_out = Path(target_tmp) / 'bank'
            init_res = init_bank(bank_out, c_root=target)
            self.assertTrue(init_res['ok'])
            self.assertTrue((bank_out / '.myself-layout').is_file())
            self.assertTrue((bank_out / 'AGENTS.md').is_file())
            self.assertTrue((bank_out / 'rules/tools.md').is_file())
            self.assertTrue((bank_out / 'views/boot.md').is_file())
            self.assertTrue((bank_out / 'views/child.md').is_file())
            self.assertTrue((bank_out / 'myself.py').is_file())
            self.assertTrue((bank_out / 'onboarding.md').is_file())

    def test_hooks_installer_and_adapters_standalone(self):
        (self.root / 'AGENTS.md').write_text('# Shared Rules\n', encoding='utf-8')
        (self.root / 'memory').mkdir(parents=True, exist_ok=True)
        (self.root / 'memory/HOOKS.md').write_text('# Hook Protocol\n', encoding='utf-8')
        init_bank(self.root)
        for agent in ('claude', 'codex'):
            ev = adapters.parse(agent, 'prompt', json.dumps({'session_id': 's1', 'prompt': 'hello', 'cwd': '/tmp'}))
            self.assertEqual((ev.agent, ev.session_id, ev.prompt, ev.new_turn), (agent, 's1', 'hello', True))

        with tempfile.TemporaryDirectory(prefix='myself-home-ut-') as tmp:
            home = Path(tmp) / 'home'
            bdir = Path(tmp) / 'backup'
            (home / '.claude').mkdir(parents=True)
            (home / '.codex').mkdir(parents=True)
            (home / '.gemini/config').mkdir(parents=True)
            orig_claude = '{\n  "hooks": {}\n}\n'
            (home / '.claude/settings.json').write_text(orig_claude, encoding='utf-8')
            with patch.dict('os.environ', {'MYSELF_HOOKS_BACKUP_DIR': str(bdir),
                                           'MYSELF_HOOKS_STATE': str(Path(tmp) / 'state')}):
                res1 = install.install_agents(self.root, home=home)
                self.assertTrue(all(r['changed'] for r in res1))
                doc = install.run_doctor(self.root, home=home)
                self.assertTrue(doc['ok'], json.dumps(doc, indent=2))
                install.uninstall_agents(self.root, home=home)
                self.assertEqual((home / '.claude/settings.json').read_text(encoding='utf-8'), orig_claude)

    def test_export_dist_links_child_env_isolation_and_tools_cli_hardening(self):
        from memory_engine import tools_catalog
        from memory_engine.hooks import state as hook_state

        repo_root = Path(__file__).resolve().parents[1]
        if (repo_root / 'templates/onboarding.md').is_file():
            with tempfile.TemporaryDirectory(prefix='myself-dist-ut-') as target_tmp:
                target = Path(target_tmp) / 'dist'
                with patch.dict('os.environ', {'MYSELF_SESSION_ROLE': 'child', 'MYSELF_BANK_ROOT': ''}):
                    res = export_dist(repo_root, target, run_tests=(repo_root / 'personal_app').is_dir())
                self.assertTrue(res['ok'])
                deleg = (target / 'docs/protocol/DELEGATION.md').read_text(encoding='utf-8')
                self.assertIn('`views/child.md`', deleg)

        # Tools catalog: project priority, hyphen alias, minimal render, corrupt friction JSONL, unknown --project
        local_path = self.root / 'rules/tools.local.json'
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_text(json.dumps({
            'project_catalogs': {
                'aurora': {'repo_path': '/tmp/aurora-repo', 'aliases': ['aurora']},
                'delta-core': {'repo_path': '/tmp/delta-repo', 'aliases': ['delta-core', 'delta core']},
            }
        }), encoding='utf-8')
        with patch.dict('os.environ', {'MYSELF_IGNORE_LOCAL_TOOLS': '0'}):
            matched = resolve_project_tools(project='delta-core', query='aurora status', root=self.root)
            self.assertIsNotNone(matched)
            self.assertEqual(matched['key'], 'delta-core')
            matched_q = resolve_project_tools(query='check delta-core today', root=self.root)
            self.assertIsNotNone(matched_q)
            self.assertEqual(matched_q['key'], 'delta-core')
            rendered = tools_catalog.render_catalog({'project_catalog': matched})
            self.assertIn('delta-core', rendered)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tools_catalog.main(['--project', 'does-not-exist'], root=self.root), 1)

        fr_file = tools_catalog.friction_file(self.root)
        fr_file.parent.mkdir(parents=True, exist_ok=True)
        fr_file.write_text('{"id":"a1","status":"open","kind":"cli","level":"implementation","recorded_at":"2026-01-01T00:00:00+07:00","summary":"ok"}\n{corrupt\n', encoding='utf-8')
        self.assertEqual([x['id'] for x in tools_catalog.list_friction(self.root)], ['a1'])

        # CLI MYSELF_BANK_ROOT and --root after subcommand
        Store(self.root).sync()
        with patch.dict('os.environ', {'MYSELF_BANK_ROOT': str(self.root)}), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(myself_main(['doctor']), 0)
        with patch.dict('os.environ', {'MYSELF_BANK_ROOT': ''}), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(myself_main(['context', 'Status', '--root', str(self.root), '--no-core']), 0)

        # Hook adapters / install / state edge cases
        ev = adapters.parse('agy', 'prompt', json.dumps({'conversationId': 'c1', 'workspacePaths': 123}))
        self.assertEqual((ev.cwd, ev.cwds), ('', ()))
        with tempfile.TemporaryDirectory(prefix='myself-nullhooks-') as tmp:
            home = Path(tmp)
            (home / '.claude').mkdir()
            (home / '.claude/settings.json').write_text('{"hooks": null}\n', encoding='utf-8')
            install.install_agents(self.root, agents=('claude',), home=home)
            self.assertTrue(install.agent_status(self.root, 'claude', home=home)['hooks_installed'])

        # Hook state tail handles truncated first line & corrupt lines safely
        with tempfile.TemporaryDirectory(prefix='myself-tail-') as tmp_home:
            tx = Path(tmp_home) / '.gemini/antigravity-cli/brain/s_tail/.system_generated/logs/transcript.jsonl'
            tx.parent.mkdir(parents=True)
            pad = 'x' * 70000
            tx.write_text(
                f'{pad}\n'
                + json.dumps({'type': 'PLANNER_RESPONSE', 'input_tokens': 12345}) + '\n'
                + '{"type": "BROKEN", "input_tokens": 999\n',
                encoding='utf-8',
            )
            with patch('pathlib.Path.home', return_value=Path(tmp_home)), \
                 patch.dict('os.environ', {'MYSELF_CONTEXT_PRESSURE_FILE': ''}):
                st = hook_state.SessionState('agy', 's_tail')
                self.assertEqual(st.context_tokens(), 12345)

    @staticmethod
    def _extract_cli_subcommands(cli_path: Path, func_name: str) -> set[str]:
        tree = ast.parse(cli_path.read_text(encoding='utf-8'))
        found: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == func_name:
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == 'add_parser'
                            and sub.args
                            and isinstance(sub.args[0], ast.Constant)
                            and isinstance(sub.args[0].value, str)):
                        found.add(sub.args[0].value)
        return found

    def test_export_dist_sanitization_and_privacy_guard(self):
        repo_root = Path(__file__).resolve().parents[1]
        if not (repo_root / 'templates/onboarding.md').is_file():
            self.skipTest('templates/onboarding.md not present in this root')
        has_personal_app = (repo_root / 'personal_app').is_dir()

        with tempfile.TemporaryDirectory(prefix='myself-dist-drift-') as target_tmp:
            target = Path(target_tmp) / 'dist'
            res = export_dist(repo_root, target, run_tests=False)
            self.assertTrue(res['ok'])
            self.assertEqual(res['privacy_violations'], [])
            self.assertEqual(scan_privacy(target), [])
            if has_personal_app:
                self.assertTrue(res['privacy_config'])

            # Ensure legacy migration modules and docs are not exported
            self.assertFalse((target / 'memory_engine/migrate.py').exists())
            self.assertFalse((target / 'MIGRATION.md').exists())
            self.assertFalse((target / 'templates/MIGRATION.md').exists())

            # Ensure exported dist.py & test_modular_dist.py contain no hidden identity hex escapes
            hex_escape_re = re.compile(r'\\x[0-9a-fA-F]{2}')
            for rel_check in ('memory_engine/dist.py', 'tests/test_modular_dist.py'):
                src_text = (target / rel_check).read_text(encoding='utf-8')
                self.assertIsNone(
                    hex_escape_re.search(src_text),
                    f'Hidden hex escapes must not appear in {rel_check}',
                )

            for doc in (*sorted((target / 'docs').rglob('*.md')), *sorted((target / 'templates').glob('*.md'))):
                content = doc.read_text(encoding='utf-8')
                low = content.casefold()
                self.assertNotIn('<!-- local-only -->', low, f'local-only marker found in {doc.name}')
                self.assertNotIn('<!-- /local-only -->', low, f'/local-only marker found in {doc.name}')

            deleg_wajib = runner._wajib_block(target / 'docs/protocol/DELEGATION.md')
            self.assertTrue(deleg_wajib)
            self.assertNotIn('local-only', deleg_wajib)
            self.assertTrue(runner._wajib_block(target / 'templates/TOOLS.md'))

            proto_txt = (target / 'docs/protocol/PROTOCOL.md').read_text(encoding='utf-8')
            self.assertIn('(DELEGATION.md)', proto_txt)
            self.assertIn('(../system/retrieval.md)', proto_txt)
            hooks_txt = (target / 'docs/system/hooks.md').read_text(encoding='utf-8')
            self.assertIn('(retrieval.md)', hooks_txt)

        # Fail-closed: repo with personal_app/ must have a privacy config during export-dist
        if has_personal_app:
            with tempfile.TemporaryDirectory(prefix='myself-dist-failclosed-') as fc_tmp:
                empty_bank = Path(fc_tmp) / 'empty_bank'
                empty_cfg = Path(fc_tmp) / 'empty_cfg'
                empty_bank.mkdir()
                empty_cfg.mkdir()
                with patch.dict(
                    'os.environ',
                    {'MYSELF_BANK_ROOT': str(empty_bank), 'MYSELF_CONFIG_HOME': str(empty_cfg)},
                    clear=False,
                ):
                    os.environ.pop('MYSELF_DIST_PRIVACY_CONFIG', None)
                    with self.assertRaises(ValueError):
                        export_dist(repo_root, Path(fc_tmp) / 'dist_out', run_tests=False, bank=empty_bank)

        # Test custom privacy config: doc sanitization & scan_privacy catch synthetic violations
        cfg_path = self.root / 'dist-privacy.synthetic.json'
        cfg_path.write_text(json.dumps({
            'schema': 'myself.dist-privacy/v1',
            'forbidden_patterns': [
                {'rule': 'synthetic-workflow', 'pattern': r'\b(?:acme_secret_tool|secret_codename)\b', 'flags': ['IGNORECASE']},
            ],
            'doc_forbidden_patterns': [
                {'rule': 'synthetic-doc-tools', 'pattern': r'\binternal_helper\b|personal_app/data/private_schedule\.md', 'flags': ['IGNORECASE']},
            ],
            'doc_replacements': [
                {'literal': '/home/alice/Documents/myself', 'replacement': '/path/to/myself'},
                {'regex': r'\bproject:secretproj\b', 'replacement': 'project:atlas', 'flags': ['IGNORECASE']},
            ],
        }), encoding='utf-8')
        loaded = load_privacy_config(cfg_path)
        self.assertEqual(loaded['path'], cfg_path.resolve())
        self.assertEqual(len(loaded['forbidden_patterns']), 1)
        self.assertEqual(len(loaded['doc_forbidden_patterns']), 1)
        self.assertEqual(len(loaded['doc_replacements']), 2)

        from memory_engine.dist import _sanitize_doc_text
        sample_doc = (
            'Intro /home/alice/Documents/myself project:secretproj\n'
            '<!-- local-only -->\nSecret line\n<!-- /local-only -->\n'
            'End\n'
        )
        sanitized = _sanitize_doc_text(sample_doc, self.root, self.root, doc_replacements=loaded['doc_replacements'])
        self.assertIn('/path/to/myself', sanitized)
        self.assertIn('project:atlas', sanitized)
        self.assertNotIn('Secret line', sanitized)
        self.assertNotIn('local-only', sanitized)

        (self.root / 'leak_global.py').write_text('x = "acme_secret_tool secret_codename"\n', encoding='utf-8')
        (self.root / 'leak_doc.md').write_text(
            '<!-- local-only -->\ninternal_helper\npersonal_app/data/private_schedule.md\n',
            encoding='utf-8',
        )
        found_rules = {v['rule'] for v in scan_privacy(self.root, privacy_config=cfg_path)}
        self.assertIn('synthetic-workflow', found_rules)
        self.assertIn('local-only-marker', found_rules)
        self.assertIn('synthetic-doc-tools', found_rules)

    def test_templates_and_cli_docs_drift(self):
        repo_root = Path(__file__).resolve().parents[1]
        if not (repo_root / 'templates/AGENTS.md').is_file():
            self.skipTest('templates/ not present in this root')

        agents_path = repo_root / 'templates/AGENTS.md'
        agents_txt = agents_path.read_text(encoding='utf-8')
        self.assertLess(len(agents_txt), runner.PART_LIMIT)
        for token in ('Contextual SOPs', 'docs/protocol/PROTOCOL.md', 'docs/protocol/DELEGATION.md', 'rules/tools.md', 'required'):
            self.assertIn(token, agents_txt)
        self.assertEqual(runner._wajib_block(agents_path), '')

        tools_path = repo_root / 'templates/TOOLS.md'
        tools_txt = tools_path.read_text(encoding='utf-8')
        tools_wajib = runner._wajib_block(tools_path)
        self.assertTrue(tools_wajib)
        self.assertIn('Tier-1 Tools', tools_wajib)
        self.assertIn('Tier-2 Tools', tools_wajib)
        self.assertNotIn('myself.py preview', tools_txt)

        tpl_readme = (repo_root / 'templates/README.md').read_text(encoding='utf-8')
        for token in ('## Official Glossary', 'Session Hook', 'Prompt Gate', 'Tool Guard', 'Stop Check'):
            self.assertIn(token, tpl_readme)
        self.assertNotIn('93+', tpl_readme)
        self.assertNotIn('Hook L1', tpl_readme)
        dist_cmds = self._extract_cli_subcommands(repo_root / 'memory_engine/cli.py', 'myself_main')
        self.assertTrue(dist_cmds)
        for cmd in sorted(dist_cmds):
            self.assertRegex(tpl_readme, rf'\b{re.escape(cmd)}\b',
                             f'Dist subcommand `{cmd}` is not documented in templates/README.md')

        onboarding_txt = (repo_root / 'templates/onboarding.md').read_text(encoding='utf-8')
        self.assertNotIn('3-Layer', onboarding_txt)
        self.assertNotIn('<80k', onboarding_txt)
        for token in ('Session Hook', 'Prompt Gate', 'Tool Guard', '90k', '130k'):
            self.assertIn(token, onboarding_txt)

        hooks_doc = repo_root / 'docs/system/hooks.md'
        if hooks_doc.is_file():
            hooks_txt = hooks_doc.read_text(encoding='utf-8')
            self.assertNotIn('3-Layer Architecture', hooks_txt)
            self.assertEqual(runner._wajib_block(hooks_doc), '')

        prod_cli = repo_root / 'personal_app/cli.py'
        if prod_cli.is_file():
            root_readme = (repo_root / 'README.md').read_text(encoding='utf-8')
            self.assertTrue('## Official Glossary' in root_readme or '## Glosarium Resmi' in root_readme)
            prod_cmds = self._extract_cli_subcommands(prod_cli, 'main')
            self.assertTrue(prod_cmds)
            for cmd in sorted(prod_cmds):
                self.assertRegex(root_readme, rf'\b{re.escape(cmd)}\b',
                                 f'Production subcommand `{cmd}` is not documented in README.md')

    def test_orientation_deny_skips_without_configured_llm_worker(self):
        big_doc = self.root / 'guide.md'
        big_doc.write_text('\n'.join(f'line {i}' for i in range(450)) + '\n', encoding='utf-8')
        sid = f'ut-orient-dist-{self.root.name}'
        ev = adapters.HookEvent(
            agent='agy',
            kind='pre-tool-use',
            session_id=sid,
            cwd=str(self.root),
            tool_name='read_file',
            tool_input={'Path': str(big_doc)},
        )
        self.addCleanup(lambda: runner.SessionState('agy', sid).path.unlink(missing_ok=True))
        llm_config = self.root / 'llm.toml'
        with patch.dict(os.environ, {'MYSELF_LLM_CONFIG': str(llm_config), 'MYSELF_LLM_BASE_URL': ''}):
            self.assertEqual(runner._orientation_deny('agy', ev, self.root), '')
            self.assertIn('invoke_subagent', runner._context_warning(95000, 'agy'))
            self.assertNotIn('llm ask', runner._context_warning(95000, 'agy'))
            llm_config.write_text('[providers.local]\nbase_url = "http://127.0.0.1:11434/v1"\n', encoding='utf-8')
            deny_msg = runner._orientation_deny('agy', ev, self.root)
            self.assertIn('Frugal orientation', deny_msg)
            self.assertIn('llm ask', runner._context_warning(95000, 'agy', read_files=4))

    def test_orientation_deny_claude_read_offset_limit(self):
        big_doc = self.root / 'notes.md'
        big_doc.write_text('\n'.join(f'line {i}' for i in range(600)) + '\n', encoding='utf-8')
        sid = f'ut-orient-claude-{self.root.name}'
        self.addCleanup(lambda: runner.SessionState('claude', sid).path.unlink(missing_ok=True))

        def read(**tool_input):
            ev = adapters.HookEvent(agent='claude', kind='pre-tool-use', session_id=sid, cwd=str(self.root),
                                    tool_name='Read', tool_input={'file_path': str(big_doc), **tool_input})
            return runner._orientation_deny('claude', ev, self.root)

        llm_config = self.root / 'llm.toml'
        llm_config.write_text('[providers.local]\nbase_url = "http://127.0.0.1:11434/v1"\n', encoding='utf-8')
        with patch.dict(os.environ, {'MYSELF_LLM_CONFIG': str(llm_config), 'MYSELF_LLM_BASE_URL': ''}):
            self.assertEqual(read(offset=1, limit=250), '')
            deny_msg = read(offset=251, limit=250)
            self.assertIn('session total 500 lines', deny_msg)
            self.assertIn('`offset`/`limit`', deny_msg)
            self.assertIn('Frugal orientation', read())
            state = runner.SessionState('claude', sid)
            with state.locked():
                state.data['orient_llm_files'] = [os.path.realpath(big_doc)]
            self.assertIn('already queried', read())
            self.assertEqual(read(offset=251, limit=250), '')
            spill_dir = self.root / 'myself-llm'
            spill_dir.mkdir(exist_ok=True)
            spill_doc = spill_dir / 'llm-spill.raw.txt'
            spill_doc.write_text('\n'.join(f'line {i}' for i in range(600)) + '\n', encoding='utf-8')
            spill_ev = adapters.HookEvent(
                agent='agy', kind='pre-tool-use', session_id=sid, cwd=str(self.root),
                tool_name='read_file', tool_input={'Path': str(spill_doc)},
            )
            self.assertEqual(runner._orientation_deny('agy', spill_ev, self.root), '')

    def test_claude_post_tool_use_nudges_large_bash_output(self):
        def post(command, stdout, agent='claude'):
            return runner.handle(agent, 'post-tool-use', json.dumps({
                'session_id': f'ut-post-{self.root.name}', 'cwd': str(self.root), 'tool_name': 'Bash',
                'tool_input': {'command': command}, 'tool_response': {'stdout': stdout, 'stderr': ''},
            }), root=self.root)

        big = ('x' * 100 + '\n') * 200
        llm_config = self.root / 'llm.toml'
        with patch.dict(os.environ, {'MYSELF_LLM_CONFIG': str(llm_config), 'MYSELF_LLM_BASE_URL': ''}):
            self.assertEqual(post('cat big.log', big), '')
            llm_config.write_text('[providers.local]\nbase_url = "http://127.0.0.1:11434/v1"\n', encoding='utf-8')
            out = json.loads(post('cat big.log', big))['hookSpecificOutput']
            self.assertEqual(out['hookEventName'], 'PostToolUse')
            self.assertIn('llm pipe', out['additionalContext'])
            self.assertEqual(post('echo ok', 'ok\n'), '')
            self.assertEqual(post('cat big.log | python3 myself.py llm pipe -q "errors"', big), '')
            self.assertEqual(post('cat big.log', big, agent='codex'), '')

    def test_resolve_global_tools_and_tier1_guard_one_shot(self):
        from memory_engine.composer import compose_context, render_context
        from memory_engine.tools_catalog import resolve_global_tools

        rules_dir = self.root / 'rules'
        rules_dir.mkdir(parents=True, exist_ok=True)
        catalog = {
            'global_tools': [
                {
                    'id': 'sample-doc',
                    'name': 'sample doc cli',
                    'tier': 'tier-1',
                    'mode': 'build/read',
                    'command': 'python3 myself.py sample-doc build file.md',
                    'when_to_use': 'Build or read structured documents.',
                    'doc_path': 'docs/sample-doc.md',
                    'triggers': ['pdf', 'contact-sheet', 'create document'],
                    'guard': {
                        'unlock_patterns': ['myself.py sample-doc', 'docs/sample-doc.md'],
                        'shell_regex': r'\b(?:weasyprint|wkhtmltopdf)\b',
                        'write_path_regex': r'(?:^|/)(?:tmp|scratch)/.*\.py$',
                        'write_content_regex': r'\breportlab\b',
                        'message': 'Use sample-doc CLI first.',
                    },
                }
            ]
        }
        (rules_dir / 'tools.local.json').write_text(json.dumps(catalog), encoding='utf-8')

        matched = resolve_global_tools('please create document pdf and contact-sheet', root=self.root)
        self.assertEqual([m['id'] for m in matched], ['sample-doc'])
        self.assertEqual(resolve_global_tools('plain greeting without trigger', root=self.root), [])

        ctx = compose_context(self.root, 'create document pdf', no_core=True, profile='memory-only',
                              include_router=False, include_activity=False)
        self.assertEqual([g['id'] for g in ctx.get('global_tools', [])], ['sample-doc'])
        rendered = render_context(ctx, sections=('tools',))
        self.assertIn('## Relevant Tier-1 tools', rendered)
        self.assertIn('sample-doc build file.md', rendered)

        # Cross-agent render_pre_tool_deny schemas
        agy_d = json.loads(adapters.render_pre_tool_deny('agy', 'reason'))
        self.assertEqual(agy_d, {'decision': 'deny', 'reason': 'reason'})
        for ag in ('claude', 'codex'):
            cd = json.loads(adapters.render_pre_tool_deny(ag, 'reason'))
            self.assertEqual(cd['hookSpecificOutput']['permissionDecision'], 'deny')
            self.assertEqual(cd['hookSpecificOutput']['permissionDecisionReason'], 'reason')

        # One-shot PreToolUse soft-deny across agy, claude, codex
        for ag in ('agy', 'claude', 'codex'):
            sid = f'ut-t1-{ag}-{self.root.name}'
            self.addCleanup(lambda a=ag, s=sid: runner.SessionState(a, s).path.unlink(missing_ok=True))
            if ag == 'agy':
                payload = json.dumps({
                    'conversationId': sid, 'hookEventName': 'PreToolUse', 'cwd': str(self.root),
                    'toolCall': {'id': 'tc1', 'name': 'run_command', 'args': {'CommandLine': 'which weasyprint'}},
                })
            else:
                payload = json.dumps({
                    'session_id': sid, 'hook_event_name': 'PreToolUse', 'cwd': str(self.root),
                    'tool_name': 'Bash', 'tool_input': {'command': 'which weasyprint'},
                })
            first = json.loads(runner.handle(ag, 'pre-tool-use', payload, root=self.root))
            if ag == 'agy':
                self.assertEqual(first['decision'], 'deny')
                self.assertIn('sample-doc CLI', first['reason'])
                second = json.loads(runner.handle(ag, 'pre-tool-use', payload, root=self.root))
                self.assertEqual(second['decision'], 'allow')
            else:
                self.assertEqual(first['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertIn('sample-doc CLI', first['hookSpecificOutput']['permissionDecisionReason'])
                second = runner.handle(ag, 'pre-tool-use', payload, root=self.root)
                self.assertEqual(second, '')

        # Unlock before ad-hoc script avoids any deny
        sid_u = f'ut-t1-unlock-{self.root.name}'
        self.addCleanup(lambda: runner.SessionState('agy', sid_u).path.unlink(missing_ok=True))
        unlock_payload = json.dumps({
            'conversationId': sid_u, 'hookEventName': 'PreToolUse', 'cwd': str(self.root),
            'toolCall': {'id': 'tc1', 'name': 'run_command', 'args': {'CommandLine': 'python3 myself.py sample-doc build a.md'}},
        })
        write_payload = json.dumps({
            'conversationId': sid_u, 'hookEventName': 'PreToolUse', 'cwd': str(self.root),
            'toolCall': {'id': 'tc2', 'name': 'write_file', 'args': {'Path': '/tmp/gen.py', 'Content': 'import reportlab\n'}},
        })
        self.assertEqual(json.loads(runner.handle('agy', 'pre-tool-use', unlock_payload, root=self.root))['decision'], 'allow')
        self.assertEqual(json.loads(runner.handle('agy', 'pre-tool-use', write_payload, root=self.root))['decision'], 'allow')

    def test_memory_show_read_nudge_one_shot(self):
        def bash(sid, cmd):
            return json.dumps({'session_id': sid, 'hook_event_name': 'PreToolUse', 'cwd': str(self.root),
                               'tool_name': 'Bash', 'tool_input': {'command': cmd}})

        sid = f'ut-show-{self.root.name}'
        self.addCleanup(lambda: runner.SessionState('claude', sid).path.unlink(missing_ok=True))
        self.assertEqual(runner.handle('claude', 'pre-tool-use', bash(sid, 'python3 myself.py memory show abc --json'),
                                       root=self.root), '')
        multi = bash(sid, 'python3 myself.py memory show abc def')
        first = json.loads(runner.handle('claude', 'pre-tool-use', multi, root=self.root))
        self.assertIn('memory read', first['hookSpecificOutput']['permissionDecisionReason'])
        self.assertEqual(runner.handle('claude', 'pre-tool-use', multi, root=self.root), '')

        sid_r = f'ut-show-read-{self.root.name}'
        self.addCleanup(lambda: runner.SessionState('claude', sid_r).path.unlink(missing_ok=True))
        runner.handle('claude', 'pre-tool-use', bash(sid_r, 'python3 myself.py memory read abc --outline'), root=self.root)
        self.assertEqual(runner.handle('claude', 'pre-tool-use', bash(sid_r, 'python3 myself.py memory show abc | head -n 40'),
                                       root=self.root), '')


if __name__ == '__main__':
    unittest.main()
