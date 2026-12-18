"""Consistency/security regressions; isolated canonical banks, no live user files."""
from datetime import date
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from memory_engine.cli import main
from memory_engine.filesystem import BankFiles
from memory_engine.store import Store, RevisionConflict, encode_record


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root, today=date(2026, 10, 22))

    def put(self, text='oldvalue', **kw):
        fields = dict(key='test', title='Test', text=text, kind='fact', topic='test',
                      basis='explicit', sources=['conversation:test'], actor='test-agent')
        fields.update(kw)
        return self.store.remember(**fields)

    def raw(self, i, body='needle', **changes):
        meta = dict(id=f'r{i}', key=f'key{i}', scope='global', title='Needle', topic='test',
                    kind='fact', basis='observed', status='active',
                    recorded_at='2026-10-22T00:00:00+07:00', sources=['conversation:test'])
        meta.update(changes)
        path = self.root / 'facts' / f'{i}.md'
        path.parent.mkdir(exist_ok=True)
        path.write_text(encode_record(meta, body))
        return path

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--root', str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_same_id_external_edit_creates_proposal_instead_of_overwrite(self):
        first = self.put()
        path = self.root / first['path']
        path.write_text(path.read_text().replace('oldvalue', 'externalvalue'))
        edited = path.read_bytes()
        with self.assertRaises(RevisionConflict) as ctx:
            self.put('proposedvalue', previous=first['id'], expected_digest=first['digest'])
        proposal = self.store.show(ctx.exception.proposal['id'])[0]
        self.assertEqual(proposal['metadata']['status'], 'disputed')
        self.assertIn('proposedvalue', proposal['body'])
        self.assertEqual(proposal['metadata']['conflict']['expected_digest'], first['digest'])
        self.assertEqual(path.read_bytes(), edited)
        self.assertEqual(self.store.search('proposedvalue'), [])
        self.assertEqual(len(self.store.search('proposedvalue', status='disputed')), 1)
        self.assertEqual(len(self.store.search('externalvalue')), 1)
        self.assertFalse(self.store.audit()['ok'])

    def test_revision_requires_digest_at_python_boundary(self):
        first = self.put()
        with self.assertRaisesRegex(ValueError, 'expected-digest'):
            self.put(previous=first['id'])
        self.assertEqual(len(self.store.load()), 1)

    def test_new_records_ignore_unmanaged_references_when_selecting_directory(self):
        files = BankFiles(self.root)
        files.write('reference/knowledge/README.md', '# Unmanaged reference\n')
        files.write('sources/evidence.md', 'Observed evidence\n')
        cases = [('fact', 'new.fact', 'facts/learned'),
                 ('state', 'project.new', 'projects'),
                 ('event', 'new.event', 'episodes/2026/10')]
        for kind, key, expected in cases:
            with self.subTest(kind=kind):
                directory = self.root / expected
                source = os.path.relpath(self.root / 'sources/evidence.md', directory)
                result = self.put(kind=kind, key=key, sources=[source])
                self.assertEqual(str(Path(result['path']).parent), expected)
                self.assertEqual(self.store.show(result['id'])[0]['metadata']['supersedes'], None)
        self.assertEqual((self.root / 'reference/knowledge/README.md').read_text(), '# Unmanaged reference\n')

    def test_api_cannot_bypass_pinned_summary_or_inference_validation(self):
        first = self.put(pinned=True, summary='oldvalue')
        with self.assertRaisesRegex(ValueError, 'summary'):
            self.put('newvalue', previous=first['id'], expected_digest=first['digest'], pinned=True)
        with self.assertRaisesRegex(ValueError, 'inference'):
            self.put(key='invalid', kind='inference', basis='explicit')

    def test_future_revision_keeps_old_value_until_activation_without_resurrection(self):
        first = self.put()
        second = self.put('newvalue', previous=first['id'], expected_digest=first['digest'],
                          valid_from='2026-11-01', valid_until='2026-11-03')
        self.assertEqual(self.store.search('oldvalue')[0]['id'], first['id'])
        self.assertEqual(self.store.search('newvalue'), [])
        self.assertEqual(self.store.search('newvalue', as_of='2026-11-02')[0]['id'], second['id'])
        self.assertEqual(self.store.search('oldvalue', as_of='2026-11-02'), [])
        self.assertEqual(self.store.search('newvalue', as_of='2026-11-04'), [])
        self.assertEqual(self.store.search('oldvalue', as_of='2026-11-04'), [])

    def test_future_pinned_revision_updates_boot_on_day_transition(self):
        first = self.put(pinned=True, summary='Old summary')
        self.put('newvalue', previous=first['id'], expected_digest=first['digest'],
                 valid_from='2026-11-01', pinned=True, summary='New summary')
        self.assertIn('Old summary', (self.root / 'views/boot.md').read_text())
        Store(self.root, today=date(2026, 11, 1)).sync()
        boot = (self.root / 'views/boot.md').read_text()
        self.assertIn('New summary', boot)
        self.assertNotIn('Old summary', boot)

    def test_warm_fresh_store_has_zero_canonical_reads_and_sql_writes(self):
        self.put()
        fresh = Store(self.root, today=self.store.today)
        with patch('memory_engine.store.read_document', side_effect=AssertionError('unexpected read')):
            self.assertEqual(len(fresh.search('oldvalue')), 1)
        self.assertEqual(fresh.metrics['canonical_reads'], 0)
        self.assertEqual(fresh.metrics['sql_writes'], 0)
        self.assertGreater(fresh.metrics['files_statted'], 0)

    def test_filters_precede_fts_limit(self):
        for i in range(301):
            self.raw(i, status='retracted')
        self.raw(301, body='needle ' + 'long unrelated context ' * 100)
        self.assertEqual(self.store.search('needle')[0]['key'], 'key301')

    def test_candidate_pagination_after_duplicate_chunks(self):
        self.raw(0, body=('needle ' * 370) * 302)
        self.raw(1, body='needle ' + 'unrelated ' * 2000)
        result = self.store.search('needle', limit=2)
        self.assertEqual({r['key'] for r in result}, {'key0', 'key1'})
        self.assertGreater(self.store.metrics['fts_candidates'], 300)

    def test_source_kind_basis_scope_and_date_filters(self):
        self.put(scope='project:a', kind='state', basis='observed')
        self.assertEqual(len(self.store.search('oldvalue', kind='state', basis='observed',
                                             source='conversation:test', scope='project:a')), 1)
        self.assertEqual(self.store.search('oldvalue', kind='event'), [])
        self.assertEqual(self.store.search('oldvalue', scope='project:b'), [])

    def test_explicit_conflicting_records_are_labeled_and_excluded(self):
        first = self.put()
        proposal = self.put('contradiction', key='other', conflicts_with=[first['id']])
        self.assertEqual(self.store.search('contradiction'), [])
        self.assertEqual(self.store.search('contradiction', status='disputed')[0]['id'], proposal['id'])

    def test_index_rebuild_failure_preserves_old_database_bytes(self):
        self.put()
        path = self.root / '.index/memory.sqlite3'
        before = path.read_bytes()
        with patch.object(self.store, '_sync', side_effect=RuntimeError('injected failure')):
            with self.assertRaisesRegex(RuntimeError, 'injected failure'):
                self.store.rebuild()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.store.search('oldvalue')), 1)

    def test_corrupt_index_is_rebuildable_without_changing_sources(self):
        first = self.put()
        source = self.root / first['path']
        before = source.read_bytes()
        (self.root / '.index/memory.sqlite3').write_bytes(b'corrupt')
        self.store.rebuild()
        self.assertTrue(self.store.audit()['ok'])
        self.assertEqual(source.read_bytes(), before)

    def test_move_and_delete_are_reported_before_reconciliation(self):
        first = self.put()
        moved = self.root / 'projects/moved.md'
        moved.parent.mkdir()
        (self.root / first['path']).rename(moved)
        audit = self.store.audit()
        self.assertIn('projects/moved.md', audit['unindexed'])
        self.assertIn(first['path'], audit['orphan_index_paths'])
        self.assertEqual(self.store.search('oldvalue')[0]['path'], 'projects/moved.md')
        moved.unlink()
        self.assertEqual(self.store.search('oldvalue'), [])

    def test_audit_is_read_only_and_reports_multiple_invalid_documents(self):
        first = self.put()
        database = self.root / '.index/memory.sqlite3'
        before = database.read_bytes()
        view = self.root / 'views/boot.md'
        view_before = view.read_bytes()
        (self.root / first['path']).write_text('malformed')
        self.raw(2, supersedes='missing')
        report = self.store.audit()
        self.assertGreaterEqual(len(report['errors']), 2)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(view.read_bytes(), view_before)

    def test_legacy_metadata_and_missing_evidence_remain_auditable(self):
        source = self.root / 'sources/proof.md'
        source.parent.mkdir()
        source.write_text('proof')
        self.put(sources=['../../sources/proof.md'])
        source.unlink()
        self.assertEqual(len(self.store.search('oldvalue')), 1)
        self.assertEqual(len(self.store.audit()['missing_sources']), 1)
        self.raw(2, body='legacy')
        self.assertEqual(self.store.search('legacy')[0]['actor'], 'unknown')

    def test_source_digest_detects_changes_and_never_fetches_uri(self):
        source = self.root / 'sources/proof.md'
        source.parent.mkdir()
        source.write_text('original proof')
        self.put(sources=['../../sources/proof.md', 'https://example.invalid/proof'])
        source.write_text('changed proof')
        report = self.store.audit()
        self.assertEqual(len(report['changed_sources']), 1)
        self.assertEqual(len(report['unverifiable_sources']), 1)

    def test_boot_digest_changes_when_body_changes_with_same_summary(self):
        first = self.put(pinned=True, summary='Summary')
        _, _ = self.store.context('oldvalue')
        old_core = self.store.core_revision
        path = self.root / first['path']
        path.write_text(path.read_text().replace('oldvalue', 'externalvalue'))
        core, _ = self.store.context('externalvalue', known_core=old_core)
        self.assertNotEqual(old_core, self.store.core_revision)
        self.assertTrue(core)
        core, _ = self.store.context('externalvalue', known_core=self.store.core_revision)
        self.assertEqual(core, '')

    def test_json_budget_is_valid_and_metadata_default_does_not_include_body(self):
        self.put(summary='x' * 5000)
        code, output, _ = self.cli('search', 'oldvalue', '--json', '--budget-bytes', '1024')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output), [])
        self.assertLessEqual(len(output.encode()), 1024)
        code, output, _ = self.cli('search', 'oldvalue', '--json')
        self.assertEqual(code, 0)
        self.assertNotIn('body', json.loads(output)[0])

    def test_expansion_and_stats_are_bounded_and_separate_from_json(self):
        self.put()
        code, output, err = self.cli('search', 'missing', '--expand-query', 'oldvalue', '--json', '--stats')
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(output)), 1)
        self.assertEqual(json.loads(err)['expansions'], 1)
        code, _, err = self.cli('search', 'missing', '--profile', 'quick',
                               '--expand-query', 'one', '--expand-query', 'two')
        self.assertEqual(code, 1)
        self.assertIn('Expansions', err)

    def test_symlink_parent_index_views_and_evidence_are_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            outside = Path(folder)
            (self.root / 'facts').symlink_to(outside, target_is_directory=True)
            with self.assertRaises((ValueError, OSError)):
                self.put()
            self.assertEqual(list(outside.iterdir()), [])
        (self.root / 'facts').unlink()
        first = self.put()
        target = self.root / 'sources/proof.md'
        target.parent.mkdir()
        target.symlink_to(self.root / first['path'])
        with self.assertRaises((ValueError, OSError)):
            self.put(key='invalid', sources=['../../sources/proof.md'])
        view = self.root / 'views/boot.md'
        view.unlink()
        view.symlink_to(self.root / first['path'])
        with self.assertRaises((ValueError, OSError)):
            self.store.sync()

    def test_index_and_lock_symlinks_never_modify_their_targets(self):
        target = self.root / 'target'
        target.write_text('untouched')
        directory = self.root / '.index'
        directory.mkdir()
        lock = directory / 'write.lock'
        lock.symlink_to(target)
        with self.assertRaises(OSError):
            self.store.sync()
        self.assertEqual(target.read_text(), 'untouched')
        lock.unlink()
        (directory / 'memory.sqlite3').symlink_to(target)
        with self.assertRaises(ValueError):
            self.store.sync()
        self.assertEqual(target.read_text(), 'untouched')

    def test_long_revision_chain_validates_without_recursion(self):
        for i in range(1500):
            self.raw(i, key='chain', supersedes=f'r{i-1}' if i else None)
        self.assertEqual(self.store.search('needle')[0]['id'], 'r1499')

    def test_swapped_source_paths_preserve_both_unique_record_ids(self):
        first = self.put('firstvalue')
        second = self.put('secondvalue', key='second')
        a, b, temporary = self.root / first['path'], self.root / second['path'], self.root / 'swapping.tmp'
        a.rename(temporary)
        b.rename(a)
        temporary.rename(b)
        self.assertEqual(self.store.search('firstvalue')[0]['path'], second['path'])
        self.assertEqual(self.store.search('secondvalue')[0]['path'], first['path'])
        self.assertTrue(self.store.audit()['ok'])

    def test_v2_migration_populates_new_alias_and_provenance_indexes(self):
        path = self.raw(1, body='needle', aliases=['internalname', 'publicname'])
        directory = self.root / '.index'
        directory.mkdir()
        schema = (Path(__file__).resolve().parents[1] / 'memory_engine/schema.sql').read_text()
        old_schema = '''CREATE TABLE documents(path TEXT PRIMARY KEY,digest TEXT NOT NULL,
            record_id TEXT UNIQUE, metadata_json TEXT NOT NULL,stat_json TEXT NOT NULL DEFAULT '[]');
            ''' + schema[schema.index('CREATE TABLE IF NOT EXISTS chunks'):].replace('user_version = 3', 'user_version = 2')
        conn = sqlite3.connect(str(directory / 'memory.sqlite3'))
        try:
            conn.executescript(old_schema)
            metadata = json.loads(path.read_text().split('---\n')[1])
            conn.execute('INSERT INTO documents VALUES(?,?,?,?,?)', ('facts/1.md',
                hashlib.sha256(path.read_bytes()).hexdigest(), 'r1', json.dumps(metadata), '[]'))
            conn.execute("INSERT INTO chunks VALUES(1,'facts/1.md',0,'Needle','needle','internalname publicname','test',1)")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(len(self.store.search('needle', source='conversation:test')), 1)
        with self.store.ready() as (conn, *_):
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(conn.execute('SELECT count(*) FROM aliases').fetchone()[0], 2)
        self.assertTrue(self.store.audit()['ok'])

    def test_audit_detects_cache_content_and_filter_corruption(self):
        self.put()
        conn = sqlite3.connect(str(self.root / '.index/memory.sqlite3'))
        try:
            conn.execute("UPDATE documents SET status='retracted'")
            conn.execute("UPDATE chunks SET body='changed cache'")
            conn.commit()
        finally:
            conn.close()
        report = self.store.audit()
        self.assertFalse(report['ok'])
        self.assertEqual(len(report['filter_mismatches']), 1)
        self.assertEqual(len(report['chunk_mismatches']), 1)
        self.store.rebuild()
        self.assertTrue(self.store.audit()['ok'])

    def test_show_can_select_a_reference_by_its_bank_path(self):
        guide = self.root / 'memory/guide.md'
        guide.parent.mkdir()
        guide.write_text('# Guide\n\nSelective reference content.\n')
        found = self.store.show('memory/guide.md')[0]
        self.assertEqual(found['body'], guide.read_text())
        self.assertEqual(found['metadata']['kind'], 'reference')

    def test_python_revision_inherits_validity_and_pin_unless_explicitly_cleared(self):
        first = self.put(pinned=True, summary='Old', valid_until='2026-12-31')
        with self.assertRaisesRegex(ValueError, 'summary'):
            self.put('newvalue', previous=first['id'], expected_digest=first['digest'])
        second = self.put('newvalue', previous=first['id'], expected_digest=first['digest'],
                          summary='New')
        current = self.store.show(second['id'])[0]['metadata']
        self.assertTrue(current['pinned'])
        self.assertEqual(current['valid_until'], '2026-12-31')
        self.put('cleared', previous=second['id'], expected_digest=second['digest'],
                 pinned=False, valid_until=None)
        self.assertIsNone(self.store.show('test')[0]['metadata']['valid_until'])

    def test_date_formats_that_break_lexical_period_comparisons_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'ISO date'):
            self.put(valid_from='20261101')
        self.assertEqual(self.store.load(), [])

    def test_cli_rejects_revising_unmanaged_reference_without_traceback(self):
        guide = self.root / 'memory/guide.md'
        guide.parent.mkdir()
        guide.write_text('# Guide\n')
        shown = self.store.show('memory/guide.md')[0]
        code, _, err = self.cli('revise', 'memory/guide.md', '--expected-digest', shown['digest'],
                               '--basis', 'explicit', '--text', 'changed', '--source', 'conversation:test')
        self.assertEqual(code, 1)
        self.assertIn('exact revision ID', err)

    def test_io_failure_after_source_publication_reports_saved_revision(self):
        original = BankFiles.write
        def fail_after_publish(files, path, text):
            original(files, path, text)
            if files.relative(path).parts[0] == 'facts':
                raise OSError('injected directory fsync failure')
        with patch.object(BankFiles, 'write', fail_after_publish):
            with self.assertRaisesRegex(ValueError, 'saved at.*I/O finalization'):
                self.put('savedvalue')
        self.assertEqual(len(self.store.load()), 1)
        self.assertEqual(len(self.store.search('savedvalue')), 1)

    def test_pending_proposal_marks_current_value_and_boot_until_explicit_reconciliation(self):
        first = self.put(pinned=True, summary='Original')
        current = self.put('firstwriter', previous=first['id'], expected_digest=first['digest'], summary='First writer')
        with self.assertRaises(RevisionConflict) as ctx:
            self.put('secondwriter', previous=first['id'], expected_digest=first['digest'], summary='Second writer')
        proposal = self.store.show(ctx.exception.proposal['id'])[0]
        found = self.store.search('firstwriter')[0]
        self.assertTrue(found['requires_reconciliation'])
        self.assertEqual(found['unresolved_conflicts'], [proposal['metadata']['id']])
        self.assertTrue(self.store.show(current['id'])[0]['requires_reconciliation'])
        self.assertIn('Disputed', (self.root / 'views/boot.md').read_text())
        self.assertIn('Disputed', self.cli('search', 'firstwriter')[1])
        meta = proposal['metadata']
        self.store.remember(key=meta['key'], title=meta['title'], topic=meta['topic'], kind='event',
            basis='explicit', text='Proposal reviewed and rejected based on source evidence.',
            sources=['conversation:reconciliation'], previous=meta['id'], expected_digest=proposal['digest'], retract=True)
        self.assertNotIn('requires_reconciliation', self.store.search('firstwriter')[0])
        self.assertNotIn('Disputed', (self.root / 'views/boot.md').read_text())

    def test_show_remains_available_when_derived_view_is_manually_edited(self):
        first = self.put()
        (self.root / 'views/preferences.md').write_text('Unmigrated manual edit')
        self.assertEqual(self.store.show(first['id'])[0]['digest'], first['digest'])
        with self.assertRaisesRegex(ValueError, 'edited outside generator'):
            self.store.context('oldvalue')

    def test_conflicting_evidence_survives_derived_view_budget_failure(self):
        first = self.put()
        current = self.put('firstwriter', previous=first['id'], expected_digest=first['digest'])
        from memory_engine.views import build_views
        def fail_for_proposal(root, documents, states, today):
            if any(d.metadata.get('conflict') for d in documents):
                raise ValueError('Core context exceeds 8192 bytes')
            return build_views(root, documents, states, today)
        with patch('memory_engine.views.build_views', fail_for_proposal):
            with self.assertRaisesRegex(ValueError, 'saved at.*views update failed'):
                self.put('secondwriter', previous=first['id'], expected_digest=first['digest'])
            proposals = [d for d in self.store.load() if d.metadata['status'] == 'disputed']
            self.assertEqual(len(proposals), 1)
            self.assertIn('secondwriter', self.store.show(proposals[0].id)[0]['body'])
        self.assertEqual(self.store.search('firstwriter')[0]['id'], current['id'])
        self.assertTrue(self.store.search('firstwriter')[0]['requires_reconciliation'])

    def test_session_references_repo_map_and_trust_index_fast_path(self):
        repo_dir = Path(self.temp.name) / 'demo-repo'
        (repo_dir / 'docs').mkdir(parents=True)
        (repo_dir / 'docs/NOTE.md').write_text('ok', encoding='utf-8')
        tools_local = self.root / 'memory/tools.local.json'
        tools_local.parent.mkdir(parents=True, exist_ok=True)
        tools_local.write_text(json.dumps({
            'project_catalogs': {'demo': {'repo_path': str(repo_dir), 'aliases': ['demo-repo']}}
        }), encoding='utf-8')
        self.put('fastpathprobe', sources=['conversation:abc', 'repo:demo/docs/NOTE.md', 'https://example.invalid/x'])
        report = self.store.audit()
        self.assertEqual(len(report['session_references']), 1)
        self.assertEqual(len(report['verified_repo_sources']), 1)
        self.assertEqual(len(report['unverifiable_sources']), 1)
        _, hits = self.store.context('fastpathprobe', trust_index_seconds=30)
        self.assertEqual(len(hits), 1)
        self.assertEqual(self.store.metrics.get('files_statted', 0), 0)
        self.assertTrue(self.store.metrics.get('fast_path'))

    def test_diagnostics_code_links_corrupt_relocations_and_missing_repo_dir(self):
        from memory_engine.hygiene import find_aup_sensitive_terms
        # Test reading empty-body reference doc does not invert line_end < line_start
        (self.root / 'empty.md').write_text('', encoding='utf-8')
        read_empty = self.store.read('empty.md')
        self.assertEqual((read_empty['line_start'], read_empty['line_end']), (1, 1))

        self.put('Contoh kode:\n```md\n[mati](tidak-ada.md)\n```\ndan inline `[juga](hilang.md)`.')
        self.put('missingrepo', key='missing.repo', sources=['repo:offline/docs/NOTE.md', 'repo:demo/../../etc/passwd'])
        reloc = self.root / 'personal_app/data/relocations.json'
        reloc.parent.mkdir(parents=True, exist_ok=True)
        reloc.write_text('{bad json', encoding='utf-8')
        tools_local = self.root / 'memory/tools.local.json'
        tools_local.parent.mkdir(parents=True, exist_ok=True)
        tools_local.write_text(json.dumps({
            'project_catalogs': {
                'offline': {'repo_path': str(Path(self.temp.name) / 'nonexistent-repo')},
                'demo': {'repo_path': str(Path(self.temp.name) / 'demo-repo')},
            }
        }), encoding='utf-8')
        report = self.store.audit()
        self.assertEqual(report['broken_links'], [])
        self.assertEqual(len(report['unverifiable_sources']), 2)
        self.assertEqual(report['missing_sources'], [])
        self.assertEqual(find_aup_sensitive_terms('bounty hunting and bug bounty'), ['bounty hunting', 'bug bounty'])

    def test_bank_relocations_resolve_rules_reference_history_and_views(self):
        files = BankFiles(self.root)
        files.write('rules/sop/notes.md', '# SOP Notes\nAturan dasar.\n')
        files.write('reference/desktop/pamela.md', '# Desktop Ref\nDetail aktif.\n')
        files.write('history/archive/old.md', '# Arsip Lama\nCatatan historis.\n')
        reloc = self.root / 'personal_app/data/relocations.json'
        reloc.parent.mkdir(parents=True, exist_ok=True)
        reloc.write_text(json.dumps({
            'schema': 'myself.relocations/v1',
            'files': {
                'memory/notes.md': 'rules/sop/notes.md',
                'bspwm_pamela_setup.md': 'reference/desktop/pamela.md',
                'archive': 'history/archive',
                'profile.md': 'views/profile.md',
            },
        }), encoding='utf-8')
        self.store.sync()
        self.assertEqual(files.read_alias('memory/notes.md'), Path('rules/sop/notes.md'))
        self.assertEqual(files.read_alias('archive/old.md'), Path('history/archive/old.md'))
        self.assertEqual(files.read_alias('profile.md'), Path('views/profile.md'))
        self.assertEqual(self.store.show('bspwm_pamela_setup.md')[0]['path'], 'reference/desktop/pamela.md')
        self.assertEqual(self.store.read('memory/notes.md')['path'], 'rules/sop/notes.md')
        self.assertEqual(self.store.show('archive/old.md', history=True)[0]['effective_status'], 'historical')
