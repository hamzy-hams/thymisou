"""Clean memory-engine distribution exporter and new user bank initializer."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from .argparse_help import HelpfulArgumentParser
from .filesystem import (
    LAYOUT_MARKER,
    LAYOUT_SCHEMA,
    bank_pointer_file,
    bank_root,
    code_root,
)
from .brand import env_get
from .store import Store, URI_RE

CODE_DOC_FILES = (
    'docs/protocol/PROTOCOL.md',
    'docs/protocol/DELEGATION.md',
    'docs/system/design.md',
    'docs/system/hooks.md',
    'docs/system/retrieval.md',
)

TEST_FILES = (
    'test_memory.py',
    'test_evidence.py',
    'test_integrity.py',
    'test_crash_recovery.py',
    'test_modular_dist.py',
    'test_hook_strong_match.py',
    'test_pre_tool.py',
    'test_layout_v2.py',
    'test_llm.py',
    'test_transcripts.py',
    'test_mcp.py',
)

SCRIPT_FILES = (
    'audit_memory.py',
    'benchmark_memory.py',
)

EMPTY_BANK_DIRS = (
    'facts',
    'projects',
    'episodes',
    'sources',
    'views',
    'rules/agents',
    'data',
)

PRIVACY_CONFIG_REL = Path('data/dist-privacy.json')
PRIVACY_CONFIG_SCHEMA = 'myself.dist-privacy/v1'

# Default generic privacy patterns; owner-local patterns are loaded from data/dist-privacy.json during export-dist.
FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = ()

DOC_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('local-only-marker', re.compile(r'<!--\s*/?local-only\s*-->', re.IGNORECASE)),
)

_LOCAL_ONLY_BLOCK_RE = re.compile(
    r'^[ \t]*<!--\s*local-only\s*-->[ \t]*\n.*?'
    r'^[ \t]*<!--\s*/local-only\s*-->[ \t]*\n?',
    re.S | re.M,
)
_LOCAL_ONLY_INLINE_RE = re.compile(
    r'<!--\s*local-only\s*-->.*?'
    r'<!--\s*/local-only\s*-->',
    re.S,
)

_GENERIC_DOC_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ('personal_app/agent_hooks/', 'memory_engine/hooks/'),
    ('personal_app/tools_catalog.py', 'memory_engine/tools_catalog.py'),
    ('from personal_app.context import', 'from memory_engine.composer import'),
)

_ALLOWED_REGEX_FLAGS = {
    'IGNORECASE': re.IGNORECASE,
    'MULTILINE': re.MULTILINE,
    'DOTALL': re.DOTALL,
}

DIST_GITIGNORE = """# SQLite index, bank data, and derived views (ignored in the code repo)
.index/
__pycache__/
*.py[cod]
/facts/
/projects/
/episodes/
/sources/
/views/
/rules/
/reference/
/history/
/data/
/onboarding.md
/.myself-layout
/AGENTS.md
/active_state.md
/profile.md
/preferences.md
/projects.md
/finance.md
/interests.md
/log_history.md
/pending_questions.md
/memory/tools.local.json
/memory/audits/*.local.json
/memory/audits/memory-v3.json
/memory/evaluations/
/history/evaluations/
"""


def _compile_regex_flags(flag_names) -> int:
    flags = 0
    for name in flag_names or ():
        if name not in _ALLOWED_REGEX_FLAGS:
            raise ValueError(f'Unsupported privacy regex flag: {name!r}')
        flags |= _ALLOWED_REGEX_FLAGS[name]
    return flags


def _compile_pattern_entries(entries, field_name: str) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for idx, entry in enumerate(entries or ()):
        if not isinstance(entry, dict) or not entry.get('rule') or not entry.get('pattern'):
            raise ValueError(f'Entry {field_name}[{idx}] must include "rule" and "pattern"')
        compiled.append((
            str(entry['rule']),
            re.compile(str(entry['pattern']), _compile_regex_flags(entry.get('flags'))),
        ))
    return tuple(compiled)


def _compile_replacement_entries(entries) -> tuple[tuple, ...]:
    compiled: list[tuple] = []
    for idx, entry in enumerate(entries or ()):
        if not isinstance(entry, dict) or 'replacement' not in entry:
            raise ValueError(f'Entry doc_replacements[{idx}] must include "replacement"')
        has_literal = 'literal' in entry
        has_regex = 'regex' in entry
        if has_literal == has_regex:
            raise ValueError(f'Entry doc_replacements[{idx}] must include exactly one of "literal" or "regex"')
        repl = str(entry['replacement'])
        if has_literal:
            compiled.append(('literal', str(entry['literal']), repl))
        else:
            compiled.append(('regex', re.compile(str(entry['regex']), _compile_regex_flags(entry.get('flags'))), repl))
    return tuple(compiled)


def load_privacy_config(
    privacy_config: Path | str | None = None,
    *,
    bank: Path | None = None,
) -> dict:
    """Load local privacy and sanitization rules from an unexported JSON config (optional in dist repos)."""
    resolved: Path | None = None
    explicit = False
    if privacy_config is not None:
        resolved = Path(privacy_config).expanduser().resolve()
        explicit = True
    else:
        env_cfg = env_get('DIST_PRIVACY_CONFIG')
        if env_cfg:
            resolved = Path(env_cfg).expanduser().resolve()
            explicit = True
        else:
            candidates: list[Path] = []
            if bank is not None:
                candidates.append(Path(bank).expanduser().resolve() / PRIVACY_CONFIG_REL)
            candidates.append(bank_root() / PRIVACY_CONFIG_REL)
            for cand in candidates:
                if cand.is_file():
                    resolved = cand
                    break

    if resolved is None:
        return {
            'path': None,
            'forbidden_patterns': (),
            'doc_forbidden_patterns': (),
            'doc_replacements': (),
        }
    if not resolved.is_file():
        if explicit:
            raise FileNotFoundError(f'Distribution privacy config not found: {resolved}')
        return {
            'path': None,
            'forbidden_patterns': (),
            'doc_forbidden_patterns': (),
            'doc_replacements': (),
        }

    raw = json.loads(resolved.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError(f'Distribution privacy config must be a JSON object: {resolved}')
    schema = raw.get('schema')
    if schema is not None and schema != PRIVACY_CONFIG_SCHEMA:
        raise ValueError(f'Unrecognized privacy config schema: {schema!r}')
    return {
        'path': resolved,
        'forbidden_patterns': _compile_pattern_entries(raw.get('forbidden_patterns'), 'forbidden_patterns'),
        'doc_forbidden_patterns': _compile_pattern_entries(raw.get('doc_forbidden_patterns'), 'doc_forbidden_patterns'),
        'doc_replacements': _compile_replacement_entries(raw.get('doc_replacements')),
    }


def _sanitize_doc_text(
    text: str,
    doc_dir: Path,
    target_root: Path,
    *,
    doc_replacements: tuple[tuple, ...] = (),
) -> str:
    out = _LOCAL_ONLY_BLOCK_RE.sub('', text)
    out = _LOCAL_ONLY_INLINE_RE.sub('', out)
    for src, dst in _GENERIC_DOC_REPLACEMENTS:
        out = out.replace(src, dst)
    for kind, needle, repl in doc_replacements:
        if kind == 'literal':
            out = out.replace(needle, repl)
        else:
            out = needle.sub(repl, out)

    def _fix_link(match: re.Match[str]) -> str:
        label, link = match.group(1), match.group(2)
        if link.startswith(('#', '/', '~')) or URI_RE.match(link):
            return match.group(0)
        rel_part = link.split('#', 1)[0]
        if not rel_part:
            return match.group(0)
        resolved = Path(os.path.abspath(doc_dir / rel_part))
        try:
            resolved.relative_to(target_root)
        except ValueError:
            return f'{label} (`{rel_part}`)'
        if not resolved.exists():
            return f'{label} (`{rel_part}`)'
        return match.group(0)

    out = re.sub(r'\[([^\]]+)\]\(([^\s)]+)\)', _fix_link, out)
    return out


def scan_privacy(
    target_dir: Path,
    *,
    privacy_config: Path | str | None = None,
    rules: dict | None = None,
    bank: Path | None = None,
) -> list[dict]:
    """Scan all text files under `target_dir` for personal string leaks."""
    target_dir = Path(target_dir).resolve()
    cfg = rules if rules is not None else load_privacy_config(privacy_config, bank=bank)
    global_patterns = FORBIDDEN_PATTERNS + cfg['forbidden_patterns']
    doc_patterns = DOC_FORBIDDEN_PATTERNS + cfg['doc_forbidden_patterns']
    violations: list[dict] = []
    for path in sorted(target_dir.rglob('*')):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(target_dir)
        if any(part in ('.git', '.index', '__pycache__') for part in rel.parts):
            continue
        try:
            content = path.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue
        patterns = global_patterns + (doc_patterns if path.suffix.lower() == '.md' else ())
        for lineno, line in enumerate(content.splitlines(), start=1):
            for label, pattern in patterns:
                m = pattern.search(line)
                if m:
                    violations.append({
                        'file': str(rel),
                        'line': lineno,
                        'rule': label,
                        'matched': m.group(0),
                    })
    return violations


def write_bank_shim(bank: Path, c_root: Path, *, name: str = 'myself.py') -> Path:
    """Write `<bank>/<name>` shim forwarding execution to `<code>/<name>`."""
    shim = Path(bank).resolve() / name
    target_entry = str((Path(c_root).resolve() / name))
    bank_str = str(Path(bank).resolve())
    content = (
        '#!/usr/bin/env python3\n'
        'import os\n'
        'import sys\n'
        f'CODE = {target_entry!r}\n'
        f'BANK = {bank_str!r}\n'
        'args = sys.argv[1:]\n'
        "has_root = any(a == '--root' or a.startswith('--root=') for a in args)\n"
        "extra = [] if has_root else ['--root', BANK]\n"
        "try:\n"
        "    # /proc/self/exe is immune to forged argv[0] (e.g. ARGV0 from zsh/ZCode).\n"
        "    exe = os.readlink('/proc/self/exe')\n"
        "except OSError:\n"
        "    exe = sys.executable\n"
        'os.execv(exe, [exe, CODE, *extra, *args])\n'
    )
    shim.write_text(content, encoding='utf-8')
    shim.chmod(0o755)
    return shim


def write_bank_module_shim(bank: Path, *, name: str = 'myself.py') -> Path:
    """Write `<bank>/<name>` shim invoking `memory_engine.cli:myself_main` inside the installed environment."""
    shim = Path(bank).resolve() / name
    bank_str = str(Path(bank).resolve())
    exe_str = os.path.abspath(sys.executable)
    content = (
        f'#!{exe_str}\n'
        'import sys\n'
        'from memory_engine.cli import myself_main\n'
        f'BANK = {bank_str!r}\n'
        'args = sys.argv[1:]\n'
        "has_root = any(a == '--root' or a.startswith('--root=') for a in args)\n"
        "extra = [] if has_root else ['--root', BANK]\n"
        'raise SystemExit(myself_main([*extra, *args]))\n'
    )
    shim.write_text(content, encoding='utf-8')
    shim.chmod(0o755)
    return shim


def init_bank(
    root: Path,
    *,
    reset_onboarding: bool = False,
    c_root: Path | None = None,
    set_default: bool = False,
) -> dict:
    """Initialize a layout v2 memory bank directory, rule templates, initial views, and onboarding.md."""
    root = Path(root).resolve()
    src_code = Path(c_root).resolve() if c_root is not None else code_root()
    created_dirs = []
    for name in EMPTY_BANK_DIRS:
        d = root / name
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created_dirs.append(name)

    def _pick_template(rel_name: str) -> Path:
        local = root / 'templates' / rel_name
        return local if local.is_file() else (src_code / 'templates' / rel_name)

    target_agents = root / 'AGENTS.md'
    tpl_agents = _pick_template('AGENTS.md')
    if not target_agents.is_file() and tpl_agents.is_file():
        shutil.copy2(tpl_agents, target_agents)

    target_tools = root / 'rules/tools.md'
    tpl_tools = _pick_template('TOOLS.md')
    if not target_tools.is_file() and tpl_tools.is_file():
        target_tools.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tpl_tools, target_tools)

    marker = root / LAYOUT_MARKER
    if not marker.is_file():
        marker.write_text(json.dumps({'schema': LAYOUT_SCHEMA}, indent=2) + '\n', encoding='utf-8')

    if (c_root is not None or set_default) and root != src_code:
        for shim_name in ('myself.py', 'tymis.py'):
            if not (root / shim_name).exists():
                if (src_code / shim_name).is_file():
                    write_bank_shim(root, src_code, name=shim_name)
                else:
                    write_bank_module_shim(root, name=shim_name)

    if set_default:
        ptr = bank_pointer_file()
        ptr.parent.mkdir(parents=True, exist_ok=True)
        ptr.write_text(str(root) + '\n', encoding='utf-8')

    store = Store(root)
    sync_res = store.sync()
    boot_path = root / 'views/boot.md'
    core_rev = hashlib.sha256(boot_path.read_bytes()).hexdigest() if boot_path.is_file() else ''
    docs = store.load()
    has_identity = any(d.metadata.get('key') == 'identity.aliases' and d.metadata.get('status') == 'active'
                       for d in docs)

    onboarding_seeded = False
    template_onboarding = _pick_template('onboarding.md')
    target_onboarding = root / 'onboarding.md'
    if reset_onboarding and not template_onboarding.is_file():
        raise FileNotFoundError(f'Onboarding template not found: {template_onboarding}')
    if template_onboarding.is_file() and (reset_onboarding or (not has_identity and not target_onboarding.exists())):
        shutil.copy2(template_onboarding, target_onboarding)
        onboarding_seeded = True

    return {
        'ok': True,
        'root': str(root),
        'created_dirs': created_dirs,
        'has_identity': has_identity,
        'onboarding_active': target_onboarding.is_file(),
        'onboarding_seeded': onboarding_seeded,
        'core_revision': core_rev,
        'synced_documents': sync_res.get('documents', 0),
    }


def export_dist(
    source_root: Path,
    target_dir: Path,
    *,
    run_tests: bool = True,
    privacy_config: Path | str | None = None,
    bank: Path | None = None,
) -> dict:
    """Export the clean code-only memory engine to `target_dir`, scan privacy, and run tests."""
    source_root = Path(source_root).resolve()
    target_dir = Path(target_dir).resolve()
    rules = load_privacy_config(privacy_config, bank=bank)
    if (source_root / 'personal_app').is_dir() and rules['path'] is None:
        raise ValueError(
            f'Distribution privacy config ({PRIVACY_CONFIG_REL}) is required when exporting from a repo '
            'containing personal_app/; provide it in the bank or via --privacy-config / MYSELF_DIST_PRIVACY_CONFIG'
        )
    if (target_dir == source_root or source_root in target_dir.parents
            or target_dir in source_root.parents):
        raise ValueError('target_dir must be outside the source directory hierarchy')
    if (target_dir / LAYOUT_MARKER).is_file():
        raise ValueError(f'Refusing to export into an active bank directory ({LAYOUT_MARKER} found): {target_dir}')
    for data_dir_name in ('facts', 'projects', 'episodes', 'sources'):
        data_sub = target_dir / data_dir_name
        if data_sub.is_dir() and any(p.is_file() and p.name != '.gitkeep' for p in data_sub.rglob('*')):
            raise ValueError(f'Refusing to export into a directory containing bank data ({data_dir_name}/): {target_dir}')

    target_dir.mkdir(parents=True, exist_ok=True)
    for legacy_file in (
        'AGENTS.md', 'onboarding.md', 'MIGRATION.md', 'active_state.md', 'profile.md', 'preferences.md',
        'projects.md', 'finance.md', 'interests.md', 'log_history.md', 'pending_questions.md',
    ):
        lf = target_dir / legacy_file
        if lf.is_file() or lf.is_symlink():
            lf.unlink()
    for legacy_dir in ('views', 'memory', 'facts', 'projects', 'episodes', 'sources', '.index'):
        ld = target_dir / legacy_dir
        if ld.is_dir():
            shutil.rmtree(ld)

    # 1. Copy memory_engine/ package (excluding __pycache__ and generated _bundled/)
    dst_engine = target_dir / 'memory_engine'
    if dst_engine.exists():
        shutil.rmtree(dst_engine)
    shutil.copytree(
        source_root / 'memory_engine',
        dst_engine,
        ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', '_bundled'),
    )

    # 2. Copy CLI entrypoints, LICENSE, and packaging metadata
    for entry in ('memory.py', 'myself.py'):
        src = source_root / entry
        dst = target_dir / entry
        shutil.copy2(src, dst)
        dst.chmod(0o755)
    src_tymis = source_root / 'tymis.py'
    if src_tymis.is_file():
        dst_tymis = target_dir / 'tymis.py'
        shutil.copy2(src_tymis, dst_tymis)
        dst_tymis.chmod(0o755)
    for root_meta in ('pyproject.toml', 'LICENSE'):
        src_meta = source_root / root_meta
        if src_meta.is_file():
            shutil.copy2(src_meta, target_dir / root_meta)
    src_ci = (source_root / 'templates/ci.yml'
              if (source_root / 'templates/ci.yml').is_file()
              else source_root / '.github/workflows/ci.yml')
    if src_ci.is_file():
        dst_ci = target_dir / '.github/workflows/ci.yml'
        dst_ci.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_ci, dst_ci)

    # 3. Copy templates/ and install code-repo README.md & CHANGELOG.md (no bank/derived files in repo)
    dst_templates = target_dir / 'templates'
    dst_templates.mkdir(parents=True, exist_ok=True)
    stale_migration = dst_templates / 'MIGRATION.md'
    if stale_migration.is_file() or stale_migration.is_symlink():
        stale_migration.unlink()
    for tpl_name in ('onboarding.md', 'AGENTS.md', 'README.md', 'TOOLS.md', 'CHANGELOG.md'):
        src_tpl = source_root / 'templates' / tpl_name
        if not src_tpl.is_file():
            raise FileNotFoundError(f'Distribution template not found: {src_tpl}')
        shutil.copy2(src_tpl, dst_templates / tpl_name)
    for root_doc in ('README.md', 'CHANGELOG.md'):
        shutil.copy2(dst_templates / root_doc, target_dir / root_doc)

    # 4. Copy tests and audit/benchmark scripts
    dst_tests = target_dir / 'tests'
    dst_tests.mkdir(parents=True, exist_ok=True)
    for test_name in TEST_FILES:
        src_test = source_root / 'tests' / test_name
        if not src_test.is_file():
            raise FileNotFoundError(f'Distribution test not found: {src_test}')
        shutil.copy2(src_test, dst_tests / test_name)

    dst_scripts = target_dir / 'scripts'
    dst_scripts.mkdir(parents=True, exist_ok=True)
    for script_name in SCRIPT_FILES:
        src_script = source_root / 'scripts' / script_name
        if not src_script.is_file():
            raise FileNotFoundError(f'Distribution script not found: {src_script}')
        dst_script = dst_scripts / script_name
        shutil.copy2(src_script, dst_script)
        dst_script.chmod(0o755)

    # 5. Copy and sanitize generic documentation to docs/protocol/ & docs/system/
    doc_targets: list[tuple[Path, Path]] = []
    for doc_rel in CODE_DOC_FILES:
        src_doc = source_root / doc_rel
        if not src_doc.is_file():
            raise FileNotFoundError(f'Distribution document not found: {src_doc}')
        dst_doc = target_dir / doc_rel
        dst_doc.parent.mkdir(parents=True, exist_ok=True)
        dst_doc.touch(exist_ok=True)
        doc_targets.append((src_doc, dst_doc))
    for src_doc, dst_doc in doc_targets:
        raw = src_doc.read_text(encoding='utf-8')
        cleaned = _sanitize_doc_text(raw, dst_doc.parent, target_dir, doc_replacements=rules['doc_replacements'])
        dst_doc.write_text(cleaned, encoding='utf-8')

    # 5b. Bundle templates/ and sanitized docs/ inside memory_engine/_bundled/ for pipx/uv wheel installs
    bundled_dir = dst_engine / '_bundled'
    (bundled_dir / 'templates').mkdir(parents=True, exist_ok=True)
    for tpl_name in ('onboarding.md', 'AGENTS.md', 'TOOLS.md'):
        shutil.copy2(dst_templates / tpl_name, bundled_dir / 'templates' / tpl_name)
    for doc_rel in CODE_DOC_FILES:
        b_doc = bundled_dir / doc_rel
        b_doc.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target_dir / doc_rel, b_doc)

    # 6. Write code-only .gitignore (without creating views/ or bank data in target_dir)
    (target_dir / '.gitignore').write_text(DIST_GITIGNORE, encoding='utf-8')

    # 7. Automated privacy scan
    violations = scan_privacy(target_dir, rules=rules)
    if violations:
        raise ValueError(f'Privacy scan failed ({len(violations)} findings): '
                         + json.dumps(violations[:5], ensure_ascii=False))

    # 8. Run standalone test suite + isolated bank init & doctor checks in temporary directories
    test_summary = {'ran': False, 'ok': True}
    if run_tests:
        with tempfile.TemporaryDirectory(prefix='myself-dist-bank-') as bank_tmp, \
             tempfile.TemporaryDirectory(prefix='myself-dist-cfg-') as cfg_tmp:
            env = dict(os.environ, MYSELF_BANK_ROOT='', MYSELF_CONFIG_HOME=cfg_tmp)
            env.pop('TYMIS_BANK_ROOT', None)
            env.pop('TYMIS_CONFIG_HOME', None)
            for prefix in ('MYSELF_', 'TYMIS_'):
                for suffix in (
                    'IGNORE_LOCAL_TOOLS', 'SESSION_ROLE', 'PARENT',
                    'HOOKS', 'HOOKS_STATE', 'OWNER_NAME',
                    'AGY_SUMMARIES_DB', 'CONTEXT_PRESSURE_FILE',
                    'DIST_PRIVACY_CONFIG',
                ):
                    env.pop(f'{prefix}{suffix}', None)
            env.pop('PYTHONPATH', None)
            try:
                proc = subprocess.run(
                    [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py'],
                    cwd=str(target_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                entry_script = target_dir / 'tymis.py'
                if not entry_script.is_file():
                    entry_script = target_dir / 'myself.py'
                init_proc = subprocess.run(
                    [sys.executable, str(entry_script), '--root', bank_tmp, 'init'],
                    cwd=str(target_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                doc_proc = subprocess.run(
                    [sys.executable, str(entry_script), '--root', bank_tmp, 'memory', 'doctor'],
                    cwd=str(target_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except subprocess.SubprocessError as exc:
                raise ValueError(f'Distribution repo test suite failed to run: {exc}') from exc
            test_ok = proc.returncode == 0 and init_proc.returncode == 0 and doc_proc.returncode == 0
            test_summary = {
                'ran': True,
                'ok': test_ok,
                'unittest_returncode': proc.returncode,
                'init_returncode': init_proc.returncode,
                'doctor_returncode': doc_proc.returncode,
                'unittest_tail': (proc.stderr or proc.stdout).strip().splitlines()[-5:],
            }
            if not test_ok:
                raise ValueError(
                    f'Distribution repo test suite failed:\n{proc.stderr}\n{init_proc.stderr}\n{doc_proc.stderr}\n{doc_proc.stdout}'
                )

    exported_files = sorted(
        str(p.relative_to(target_dir))
        for p in target_dir.rglob('*')
        if p.is_file() and not any(part in ('.git', '.index', '__pycache__') for part in p.relative_to(target_dir).parts)
    )
    return {
        'ok': True,
        'source_root': str(source_root),
        'target_dir': str(target_dir),
        'files_count': len(exported_files),
        'files': exported_files,
        'privacy_config': str(rules['path']) if rules['path'] else None,
        'privacy_violations': violations,
        'tests': test_summary,
    }


def main_export(argv=None, root: Path | None = None) -> int:
    parser = HelpfulArgumentParser(
        prog='myself.py export-dist',
        description='Export clean memory-engine framework to a distribution repo directory',
    )
    parser.add_argument('target_dir', type=Path, help='Destination directory for the distribution repo')
    parser.add_argument('--privacy-config', type=Path, default=None,
                        help='Local privacy & sanitization JSON config (default: <bank>/data/dist-privacy.json)')
    parser.add_argument('--no-tests', action='store_true', help='Skip running automated unittest in target_dir')
    parser.add_argument('--json', action='store_true', help='JSON output')
    args = parser.parse_args(argv)
    candidate = Path(root).resolve() if root is not None else code_root()
    source_root = candidate if (candidate / 'memory_engine').is_dir() else code_root()
    bank_dir = Path(root).resolve() if root is not None else bank_root()
    res = export_dist(
        source_root,
        args.target_dir,
        run_tests=not args.no_tests,
        privacy_config=args.privacy_config,
        bank=bank_dir,
    )
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(f"Distribution exported successfully to: {res['target_dir']}")
        print(f"- Exported files: {res['files_count']} files (0 privacy violations)")
        if res['tests']['ran']:
            print("- Standalone test suite, init, and doctor verification: PASSED")
    return 0


def main_init(argv=None, root: Path | None = None) -> int:
    parser = HelpfulArgumentParser(
        prog='myself.py init',
        description='Initialize a memory bank directory, initial views, and onboarding.md',
    )
    parser.add_argument('--to', type=Path, help='Target directory for the new memory bank (e.g. ~/Documents/myself-bank)')
    parser.add_argument('--set-default', action='store_true', help='Save this bank path as the default in user config')
    parser.add_argument('--reset-onboarding', action='store_true',
                        help='Re-copy onboarding.md from templates/onboarding.md')
    parser.add_argument('--json', action='store_true', help='JSON output')
    args = parser.parse_args(argv)
    bank = Path(args.to).expanduser().resolve() if args.to is not None else (Path(root).resolve() if root is not None else bank_root())
    res = init_bank(bank, reset_onboarding=args.reset_onboarding, c_root=code_root(), set_default=args.set_default or args.to is not None)
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(f"Memory bank ready at: {res['root']} (core: {res['core_revision'][:12]})")
        if res['onboarding_active']:
            print("onboarding.md is active. Open your AI agent and ask: 'read onboarding.md and start onboarding'.")
    return 0
