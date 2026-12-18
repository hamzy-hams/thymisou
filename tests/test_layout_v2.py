"""Tests for layout v2 root resolution, fail-closed v1 detection, and bank shim."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from memory_engine.dist import SCRIPT_FILES, TEST_FILES
from memory_engine.filesystem import LAYOUT_MARKER, bank_root, code_root
from memory_engine.store import Store


def _copy_code_tree(dst: Path) -> None:
    src = code_root()
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src / 'memory_engine', dst / 'memory_engine',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'))
    for entry in ('myself.py', 'memory.py'):
        shutil.copy2(src / entry, dst / entry)
        (dst / entry).chmod(0o755)
    shutil.copytree(src / 'templates', dst / 'templates')
    if (src / 'docs').is_dir():
        shutil.copytree(src / 'docs', dst / 'docs')


class LayoutV2Tests(unittest.TestCase):
    def test_bank_root_resolution_order(self):
        with tempfile.TemporaryDirectory(prefix='myself-root-order-') as tmp:
            t = Path(tmp)
            cfg_dir = t / 'cfg'
            cfg_dir.mkdir()
            ptr_bank = t / 'ptr_bank'
            env_bank = t / 'env_bank'
            ptr_bank.mkdir()
            env_bank.mkdir()
            (cfg_dir / 'bank').write_text(str(ptr_bank) + '\n', encoding='utf-8')

            with patch.dict('os.environ', {'MYSELF_BANK_ROOT': str(env_bank), 'MYSELF_CONFIG_HOME': str(cfg_dir)}):
                self.assertEqual(bank_root(), env_bank.resolve())

            with patch.dict('os.environ', {'MYSELF_BANK_ROOT': '', 'MYSELF_CONFIG_HOME': str(cfg_dir)}):
                self.assertEqual(bank_root(), ptr_bank.resolve())

            (cfg_dir / 'bank').unlink()
            with patch.dict('os.environ', {'MYSELF_BANK_ROOT': '', 'MYSELF_CONFIG_HOME': str(cfg_dir)}):
                self.assertEqual(bank_root(), code_root().resolve())

    def test_v1_layout_is_fail_closed_for_normal_commands_and_hooks_warn(self):
        with tempfile.TemporaryDirectory(prefix='myself-v1-fail-') as tmp:
            t = Path(tmp)
            v1 = t / 'repo_v1'
            cfg = t / 'cfg'
            hstate = t / 'hstate'
            cfg.mkdir()
            hstate.mkdir()
            _copy_code_tree(v1)
            (v1 / 'AGENTS.md').write_text('# Rules\n', encoding='utf-8')
            store = Store(v1)
            store.remember(
                key='note.v1',
                title='Note v1',
                topic='personal',
                kind='fact',
                basis='explicit',
                sources=['conversation:test'],
                text='Fact v1.',
            )
            env = {
                **os.environ,
                'MYSELF_BANK_ROOT': '',
                'MYSELF_CONFIG_HOME': str(cfg),
                'MYSELF_HOOKS_STATE': str(hstate),
            }
            for cmd in (
                [sys.executable, str(v1 / 'myself.py'), 'memory', 'search', 'Note'],
                [sys.executable, str(v1 / 'myself.py'), 'context', 'Note'],
                [sys.executable, str(v1 / 'memory.py'), 'search', 'Note'],
            ):
                proc = subprocess.run(cmd, cwd=str(v1), env=env, capture_output=True, text=True, check=False)
                self.assertNotEqual(proc.returncode, 0, f'Expected fail-closed for {cmd}')
                self.assertIn('v1 layout detected', proc.stderr)

            for ok_cmd in (
                [sys.executable, str(v1 / 'myself.py'), 'memory', 'doctor'],
                [sys.executable, str(v1 / 'myself.py'), 'hooks', 'status'],
            ):
                proc = subprocess.run(ok_cmd, cwd=str(v1), env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, f'{ok_cmd} stderr: {proc.stderr}')

            hook_in = json.dumps({'conversationId': 'v1-s1', 'source': 'startup', 'workspacePaths': [str(v1)]})
            h_proc = subprocess.run(
                [sys.executable, str(v1 / 'myself.py'), 'hook', 'session-start', '--agent', 'agy'],
                cwd=str(v1), env=env, input=hook_in, capture_output=True, text=True, check=False,
            )
            self.assertEqual(h_proc.returncode, 0, h_proc.stderr)
            self.assertIn('v1 layout detected', h_proc.stdout)

    def test_init_bank_shim_and_export_dist_excludes_legacy_migrate(self):
        with tempfile.TemporaryDirectory(prefix='myself-v2-init-') as tmp:
            t = Path(tmp)
            code_dst = t / 'code'
            bank = t / 'bank'
            cfg = t / 'cfg'
            cfg.mkdir()
            _copy_code_tree(code_dst)
            (code_dst / 'scripts').mkdir(exist_ok=True)
            for s in SCRIPT_FILES:
                shutil.copy2(code_root() / 'scripts' / s, code_dst / 'scripts' / s)
            (code_dst / 'tests').mkdir(exist_ok=True)
            for tf in TEST_FILES:
                shutil.copy2(code_root() / 'tests' / tf, code_dst / 'tests' / tf)

            env = {
                **os.environ,
                'MYSELF_BANK_ROOT': '',
                'MYSELF_CONFIG_HOME': str(cfg),
            }
            env.pop('MYSELF_DIST_PRIVACY_CONFIG', None)

            init_proc = subprocess.run(
                [sys.executable, str(code_dst / 'myself.py'), 'init', '--to', str(bank), '--json'],
                cwd=str(t), env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(init_proc.stdout)['ok'])
            self.assertTrue((bank / LAYOUT_MARKER).is_file())
            self.assertTrue((bank / 'myself.py').is_file())
            self.assertEqual((cfg / 'bank').read_text(encoding='utf-8').strip(), str(bank.resolve()))

            Store(bank).remember(
                key='fact.shim', title='Shim Fact', topic='personal', kind='fact',
                basis='explicit', sources=['conversation:test'], text='Shim fact content.',
            )
            shim = subprocess.run(
                [sys.executable, str(bank / 'myself.py'), 'memory', 'search', 'shim', '--json'],
                cwd=str(t), env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(shim.stdout))

            # Ensure the `migrate` subcommand is absent from the standalone distribution CLI
            mig = subprocess.run(
                [sys.executable, str(code_dst / 'myself.py'), 'migrate', '--help'],
                cwd=str(t), env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(mig.returncode, 0)

            for launcher in (code_dst / 'myself.py', bank / 'myself.py'):
                exp_dir = t / f'exp_{launcher.parent.name}'
                subprocess.run(
                    [sys.executable, str(launcher), 'export-dist', str(exp_dir), '--no-tests'],
                    cwd=str(t), env=env, capture_output=True, text=True, check=True,
                )
                self.assertFalse((exp_dir / 'MIGRATION.md').exists())
                self.assertFalse((exp_dir / 'memory_engine/migrate.py').exists())


if __name__ == '__main__':
    unittest.main()
