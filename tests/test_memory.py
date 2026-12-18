import contextlib
from datetime import date
import io
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from memory_engine.cli import main
from memory_engine.store import Store, encode_record


ROOT = Path(__file__).resolve().parents[1]


def competing_revision(root, previous, digest, text, queue):
    try:
        Store(Path(root)).remember(key='pref', title='Preference', text=text, topic='test',
                                  kind='preference', basis='explicit', sources=['conversation:test'],
                                  previous=previous, expected_digest=digest)
        queue.put('written')
    except ValueError:
        queue.put('conflict')


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root, today=date(2026, 10, 18))

    def remember(self, text='Original evidence', **changes):
        fields = dict(key='pref', title='Preference', text=text, topic='test',
                      kind='preference', basis='explicit', sources=['conversation:test'])
        fields.update(changes)
        if fields.get('previous') and 'expected_digest' not in fields:
            fields['expected_digest'] = self.store.show(fields['previous'], history=True)[0]['digest']
        return self.store.remember(**fields)

    def cli(self, *args):
        if args and args[0] in ('revise', 'retract') and '--expected-digest' not in args:
            args = (*args, '--expected-digest', self.store.show(args[1], history=True)[0]['digest'])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--root', str(self.root), *args])
        return code, out.getvalue(), err.getvalue()

    def test_child_session_cannot_write_without_delegation_and_reads_lightly(self):
        self.store.remember(key='preferences.workflow', title='Aturan workflow', text='Commit tanpa trailer AI.',
                            topic='workflow', kind='preference', basis='explicit', sources=['conversation:test'],
                            summary='Commit tanpa trailer AI.', pinned=True)
        write = ('remember', '--key', 'child.note', '--title', 'Catatan anak', '--topic', 'test',
                 '--kind', 'fact', '--basis', 'observed', '--text', 'Temuan anak', '--source', 'conversation:test')
        env = {'MYSELF_SESSION_ROLE': 'child', 'MYSELF_PARENT': 'claude:uji', 'MEMORY_ACTOR': 'gemini'}
        with patch.dict('os.environ', env):
            code, _, err = self.cli(*write)
            self.assertEqual(code, 1)
            self.assertIn('Child sessions', err)
            with self.assertRaises(ValueError):
                self.store.show('child.note')
            code, out, _ = self.cli(*write, '--delegated')
            self.assertEqual(code, 0)
            self.assertEqual(self.store.show('child.note')[0]['metadata']['actor'], 'gemini:child-of:claude:uji')
            code, out, _ = self.cli('boot')
            self.assertEqual(code, 0)
            self.assertIn('# Child session constraints', out)
            self.assertIn('Commit tanpa trailer AI.', out)
            self.assertNotIn('# Core context', out)
            code, out, err = self.cli('context', 'trailer', '--stats')
            self.assertEqual(code, 0)
            self.assertNotIn('# Core context', out)
            stats = json.loads(err.strip().splitlines()[-1])
            self.assertEqual((stats['profile'], stats['session_role']), ('quick', 'child'))
        code, out, err = self.cli('context', 'trailer', '--stats')
        self.assertIn('# Core context', out)
        self.assertEqual(json.loads(err.strip().splitlines()[-1])['profile'], 'standard')

    def test_child_view_is_bounded_and_skips_missing_keys(self):
        self.remember()
        self.store.sync()
        child = (self.root / 'views/child.md').read_text()
        self.assertIn('# Child session constraints', child)
        self.assertIn('## Report', child)
        self.assertLessEqual(len(child.encode()), 2048 + 100)

    def test_correction_replaces_search_and_boot_but_keeps_history(self):
        first = self.remember('Saya suka kopi', pinned=True, summary='Minum kopi')
        self.remember('Saya memilih teh', previous=first['id'], pinned=True, summary='Minum teh')
        self.assertEqual(self.store.search('kopi'), [])
        self.assertIn('teh', self.store.search('teh')[0]['body'])
        boot = (self.root / 'views/boot.md').read_text()
        self.assertIn('Minum teh', boot)
        self.assertNotIn('Minum kopi', boot)
        self.assertEqual({r['effective_status'] for r in self.store.show('pref', history=True)},
                         {'active', 'superseded'})
        self.assertEqual(len(self.store.search('kopi', history=True)), 1)

    def test_inference_learns_without_confirmation_and_can_be_corrected(self):
        learned = self.remember('Cenderung belajar malam', kind='inference', basis='inferred')
        self.assertEqual(self.store.search('malam')[0]['basis'], 'inferred')
        self.remember('Belajar pagi ketika kuliah', kind='preference', previous=learned['id'])
        self.assertEqual(self.store.search('malam'), [])
        self.assertEqual(self.store.search('pagi')[0]['basis'], 'explicit')

    def test_inference_cannot_displace_explicit_preference(self):
        first = self.remember()
        with self.assertRaisesRegex(ValueError, 'explicit'):
            self.remember('Guess', previous=first['id'], kind='inference', basis='inferred')
        self.assertEqual(len(self.store.load()), 1)

    def test_two_writers_cannot_overwrite_same_revision(self):
        first = self.remember()
        ctx = multiprocessing.get_context('spawn')
        queue = ctx.Queue()
        workers = [ctx.Process(target=competing_revision, args=(str(self.root), first['id'], first['digest'], value, queue))
                   for value in ('alpha', 'beta')]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(15)
            self.assertFalse(worker.is_alive())
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(sorted(queue.get(timeout=3) for _ in workers), ['conflict', 'written'])
        queue.close()
        queue.join_thread()
        self.assertEqual(len(self.store.show('pref')), 1)

    def test_alias_recalls_same_project(self):
        self.remember('Audio bahasa Inggris perlu review', title='Atlas', aliases=['Atlas', 'CBI'])
        self.assertEqual(self.store.search('CBI')[0]['title'], 'Atlas')

    def test_dates_require_review_without_claiming_false_or_completed(self):
        self.remember('Laporan belum terbukti dikumpulkan', kind='state', review_after='2026-10-10')
        result = self.store.search('laporan')[0]
        self.assertEqual(result['freshness'], 'needs_review')
        self.assertEqual(result['status'], 'active')
        self.assertIn('belum terbukti', result['body'])

    def test_future_and_out_of_period_records_only_appear_in_history(self):
        self.remember('Meeting besok', valid_from='2026-10-19')
        self.assertEqual(self.store.search('meeting'), [])
        self.assertEqual(self.store.search('meeting', history=True)[0]['freshness'], 'future')
        self.remember('Jadwal liburan', key='holiday', valid_until='2026-10-17')
        self.assertEqual(self.store.search('liburan'), [])
        self.assertEqual(self.store.search('liburan', history=True)[0]['freshness'], 'out_of_period')

    def test_direct_edit_invalidates_index(self):
        memory = self.remember('Durian')
        path = self.root / memory['path']
        path.write_text(path.read_text().replace('Durian', 'Rambutan'))
        self.assertEqual(self.store.search('Durian'), [])
        self.assertEqual(len(self.store.search('Rambutan')), 1)

    def test_deleting_source_removes_its_index(self):
        memory = self.remember('papaya')
        (self.root / memory['path']).unlink()
        self.assertEqual(self.store.search('papaya'), [])

    def test_rebuild_is_lossless_and_retrieval_does_not_reinforce_memory(self):
        memory = self.remember('cabbage')
        path = self.root / memory['path']
        before = path.read_bytes()
        result = self.store.search('cabbage')
        self.store.rebuild()
        for _ in range(3):
            self.assertEqual(self.store.search('cabbage'), result)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(self.store.doctor()['ok'])

    def test_malformed_source_fails_instead_of_using_stale_cache(self):
        memory = self.remember('Durian')
        (self.root / memory['path']).write_text('broken frontmatter')
        with self.assertRaisesRegex(ValueError, 'frontmatter'):
            self.store.search('Durian')

    def test_broken_revision_graph_is_rejected(self):
        memory = self.remember('Durian')
        document = self.store.load()[0]
        document.metadata['supersedes'] = 'missing'
        (self.root / memory['path']).write_text(encode_record(document.metadata, document.body))
        with self.assertRaisesRegex(ValueError, 'predecessor'):
            self.store.search('Durian')

    def test_missing_provenance_is_reported(self):
        with self.assertRaises((ValueError, OSError)):
            self.remember(sources=['../../../missing-source.md'])
        self.assertEqual(self.store.load(), [])

    def test_scope_filters_other_projects(self):
        self.remember('Avatar biru', scope='project:atlas')
        self.assertEqual(self.store.search('avatar', scope='project:doto'), [])
        self.assertEqual(len(self.store.search('avatar', scope='project:atlas')), 1)

    def test_unknown_information_is_not_fabricated(self):
        self.remember('Suka teh')
        code, out, err = self.cli('context', 'nomor paspor')
        self.assertEqual((code, err), (0, ''))
        self.assertIn('No related evidence found', out)

    def test_context_budget_and_unicode(self):
        self.remember('Mandarin 中文 ' * 1000, aliases=['中文'])
        code, out, err = self.cli('context', 'Mandarin', '--budget-bytes', '2048', '--detail', 'snippet')
        self.assertEqual((code, err), (0, ''))
        self.assertLessEqual(len(out.encode()), 2048)
        self.assertIn('truncated', out)

    def test_normalize_strips_combining_marks_like_full_translate_table(self):
        import unicodedata
        from memory_engine.store import normalize
        table = {c: None for c in range(0x110000) if unicodedata.combining(chr(c))}
        samples = ['Café Crème', 'ÅNGSTRÖM', 'naïve façade', 'Tiếng Việt', 'ﬁ Ⅻ ①',
                   'ȩ́', 'Straße', '中文 ñandú', 'plain ascii']
        for text in samples:
            expected = unicodedata.normalize('NFKD', text.casefold()).translate(table)
            self.assertEqual(normalize(text), expected, text)
        self.assertEqual(normalize('Café Crème'), 'cafe creme')
        self.assertEqual(normalize('Tiếng Việt'), 'tieng viet')

    def test_cli_revision_requires_updated_core_summary(self):
        memory = self.remember('Kopi', pinned=True, summary='Kopi')
        code, _, err = self.cli('revise', memory['id'], '--text', 'Teh', '--basis', 'explicit',
                                '--source', 'conversation:test')
        self.assertEqual(code, 1)
        self.assertIn('--summary', err)

    def test_cli_works_from_unrelated_working_directory(self):
        self.remember('banana')
        result = subprocess.run([sys.executable, str(ROOT / 'memory.py'), '--root', str(self.root),
                                 'search', 'banana', '--json'], cwd='/', capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(json.loads(result.stdout)), 1)

    def test_cli_can_correct_automatic_inference_with_explicit_evidence(self):
        first = self.remember('Belajar malam', kind='inference', basis='inferred')
        code, out, err = self.cli('revise', first['id'], '--text', 'Belajar pagi',
                                 '--basis', 'explicit', '--source', 'conversation:user-correction')
        self.assertEqual((code, err), (0, ''))
        current = self.store.show('pref')[0]
        self.assertEqual(current['metadata']['basis'], 'explicit')
        self.assertEqual(current['metadata']['kind'], 'fact')
        self.assertEqual(self.store.search('malam'), [])

    def test_oversized_core_is_rejected_before_creating_a_revision(self):
        with self.assertRaisesRegex(ValueError, 'exceeds'):
            self.remember('Evidence', pinned=True, summary='x' * 10000)
        self.assertEqual(self.store.load(), [])

    def test_oversized_core_error_names_largest_sections(self):
        with self.assertRaisesRegex(ValueError, 'largest: Preference'):
            self.remember('Evidence', pinned=True, summary='x' * 10000)

    def test_boot_meter_reports_usage_and_warns_when_two_sections_do_not_fit(self):
        from memory_engine.views import boot_usage
        healthy = boot_usage('# Core\n\n## A\n\n' + 'a' * 100 + '\n')
        self.assertEqual((healthy['limit'], healthy['warning']), (8192, False))
        self.assertEqual(healthy['remaining'], 8192 - healthy['bytes'])
        self.remember('Evidence', pinned=True, summary='x' * 3600)
        code, out, err = self.cli('sync')
        self.assertEqual(code, 0)
        json.loads(out)
        self.assertRegex(err, r'^boot: [\d,]+/8,192 bytes \([\d.]+%\) · remaining [\d,]+ · warning')
        self.assertIn('largest: Preference', err)

    def test_healthy_sync_reports_meter_without_warning(self):
        self.remember('Evidence', pinned=True, summary='Brief')
        code, _, err = self.cli('sync')
        self.assertEqual(code, 0)
        self.assertRegex(err, r'^boot: [\d,]+/8,192 bytes')
        self.assertNotIn('warning', err)

    def test_generic_partial_match_does_not_claim_unknown_evidence(self):
        self.remember('Nomor halaman tiga')
        self.assertEqual(self.store.search('nomor paspor'), [])

    def test_restoring_mtime_does_not_hide_a_direct_edit(self):
        import os
        memory = self.remember('Durian')
        path = self.root / memory['path']
        stamp = path.stat()
        path.write_text(path.read_text().replace('Durian', 'Papaya'))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.store.search('Durian'), [])
        self.assertEqual(len(self.store.search('Papaya')), 1)

    def test_project_revision_preserves_directory_links_and_project_index(self):
        first = self.remember('Project context', key='project.example')
        project_dir = self.root / 'projects'
        project_dir.mkdir()
        (self.root / first['path']).rename(project_dir / 'example.md')
        source = self.root / 'sources/evidence.md'
        source.parent.mkdir()
        source.write_text('Pernyataan pengguna')
        code, out, err = self.cli('revise', first['id'], '--text', 'Revised project context',
                                 '--basis', 'explicit', '--source', 'sources/evidence.md')
        self.assertEqual((code, err), (0, ''))
        new = json.loads(out)
        self.assertEqual(Path(new['path']).parent, Path('projects'))
        self.assertIn(new['path'], (self.root / 'views/projects.md').read_text())
        self.assertTrue(self.store.doctor()['ok'])

    def test_cli_revision_preserves_validity_period_unless_explicitly_cleared(self):
        first = self.remember('Jadwal khusus', valid_until='2026-12-31')
        code, out, err = self.cli('revise', first['id'], '--text', 'Jadwal khusus direvisi',
                                 '--basis', 'explicit', '--source', 'conversation:test')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(self.store.show('pref')[0]['metadata']['valid_until'], '2026-12-31')
        code, out, err = self.cli('revise', json.loads(out)['id'], '--text', 'Tanpa tanggal akhir',
                                 '--basis', 'explicit', '--source', 'conversation:test', '--valid-until', '')
        self.assertEqual((code, err), (0, ''))
        self.assertIsNone(self.store.show('pref')[0]['metadata']['valid_until'])

    def test_retraction_removes_pinned_fact_without_losing_history(self):
        first = self.remember('Kopi', pinned=True, summary='Kopi')
        code, out, err = self.cli('retract', first['id'], '--text', 'Pengguna menarik pernyataan',
                                 '--basis', 'explicit', '--source', 'conversation:withdrawal')
        self.assertEqual((code, err), (0, ''))
        self.assertNotIn('Kopi', (self.root / 'views/boot.md').read_text())
        self.assertEqual(self.store.search('Kopi'), [])
        self.assertEqual(len(self.store.show('pref', history=True)), 2)

    def test_legacy_agent_edit_to_generated_view_is_not_silently_overwritten(self):
        self.remember('Evidence')
        view = self.root / 'views/preferences.md'
        edited = view.read_text() + '\nPreferensi baru dari sesi lama\n'
        view.write_text(edited)
        with self.assertRaisesRegex(ValueError, 'edited outside generator'):
            self.store.sync()
        self.assertEqual(view.read_text(), edited)

    def test_replacing_entire_generated_view_is_also_detected(self):
        self.remember('Evidence')
        view = self.root / 'views/active_state.md'
        view.write_text('Unmigrated new status')
        with self.assertRaisesRegex(ValueError, 'edited outside generator'):
            self.store.sync()
        self.assertEqual(view.read_text(), 'Unmigrated new status')

    def test_committed_memory_is_identified_when_view_refresh_fails(self):
        self.remember('Evidence')
        (self.root / 'views/preferences.md').write_text('Pending manual edit')
        with self.assertRaisesRegex(ValueError, 'saved at'):
            self.remember('New evidence', key='new-memory')
        documents = self.store.load()
        self.assertEqual(sum(d.metadata['key'] == 'new-memory' for d in documents), 1)

    def test_revise_inherits_basis_and_sources_and_accepts_show_relative_sources_and_add_source(self):
        s1 = self.root / 'sources/conversations/s1.md'
        s2 = self.root / 'sources/conversations/s2.md'
        s1.parent.mkdir(parents=True)
        s1.write_text('Bukti awal')
        s2.write_text('Bukti lanjutan')
        code, out, err = self.cli('remember', '--key', 'toolchain.demo', '--title', 'Demo',
                                  '--topic', 'tooling', '--kind', 'state', '--basis', 'observed',
                                  '--text', 'Versi 1', '--source', 'sources/conversations/s1.md')
        self.assertEqual((code, err), (0, ''))
        first = json.loads(out)
        self.assertEqual(Path(first['path']).parent, Path('facts/learned'))
        shown = self.store.show(first['id'])[0]
        rel_s1 = shown['metadata']['sources'][0]
        self.assertTrue(rel_s1.startswith('../../sources/'))

        # Revise without --basis, passing the ../../sources/... string from show + --add-source
        code, out, err = self.cli('revise', first['id'], '--text', 'Versi 2',
                                  '--source', rel_s1, '--add-source', 'sources/conversations/s2.md')
        self.assertEqual((code, err), (0, ''))
        second = json.loads(out)
        shown2 = self.store.show(second['id'])[0]
        self.assertEqual(shown2['metadata']['basis'], 'observed')
        self.assertEqual(len(shown2['metadata']['sources']), 2)

        # Revise without --basis or --source at all (inherits both) + doctor --json
        code, out, err = self.cli('revise', second['id'], '--text', 'Versi 3')
        self.assertEqual((code, err), (0, ''))
        third = json.loads(out)
        shown3 = self.store.show(third['id'])[0]
        self.assertEqual(shown3['metadata']['sources'], shown2['metadata']['sources'])

        # Revise with --source appends onto inherited sources by default
        s3 = self.root / 'sources/conversations/s3.md'
        s3.write_text('Bukti tambahan')
        code, out, err = self.cli('revise', third['id'], '--text', 'Versi 4',
                                  '--source', 'sources/conversations/s3.md')
        self.assertEqual((code, err), (0, ''))
        fourth = json.loads(out)
        shown4 = self.store.show(fourth['id'])[0]
        self.assertEqual(len(shown4['metadata']['sources']), 3)

        # Revise with --replace-sources replaces old sources explicitly
        code, out, err = self.cli('revise', fourth['id'], '--text', 'Versi 5',
                                  '--source', 'sources/conversations/s3.md', '--replace-sources')
        self.assertEqual((code, err), (0, ''))
        fifth = json.loads(out)
        shown5 = self.store.show(fifth['id'])[0]
        self.assertEqual(len(shown5['metadata']['sources']), 1)
        self.assertTrue(shown5['metadata']['sources'][0].endswith('s3.md'))

        # --replace-sources without any --source fails
        code, _, err = self.cli('revise', fifth['id'], '--text', 'Versi 6', '--replace-sources')
        self.assertNotEqual(code, 0)
        self.assertIn('--replace-sources requires', err)

        code, out, _ = self.cli('doctor', '--json')
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)['ok'])

    def test_taxonomy_routing_places_preferences_projects_and_topics_in_canonical_folders(self):
        cases = [
            ('preference', 'preferences.style', 'workflow', 'facts/preferences'),
            ('decision', 'project.atlas.rule', 'atlas', 'projects'),
            ('fact', 'finance.budget', 'finance', 'facts/finance'),
            ('fact', 'interests.music', 'interests', 'facts/interests'),
            ('state', 'environment.display', 'environment', 'facts/environment'),
            ('fact', 'identity.handle', 'identity', 'facts/identity'),
            ('fact', 'personal.habit', 'personal', 'facts/personal'),
            ('fact', 'general.note', 'tooling', 'facts/learned'),
        ]
        for kind, key, topic, expected_dir in cases:
            with self.subTest(key=key):
                res = self.store.remember(key=key, title=key, text='Isi ' + key,
                                          topic=topic, kind=kind, basis='explicit',
                                          sources=['conversation:test'])
                self.assertEqual(str(Path(res['path']).parent), expected_dir)

    def test_stdin_and_dash_write_complex_text_without_shell_escaping_or_temp_files(self):
        complex_body = (
            'Catatan uji:\n'
            '1. Kutip ganda: "Halo $VAR $(uname -a)"\n'
            "2. Kutip tunggal: 'It's don't'\n"
            '3. Backtick:\n```python\nprint("hello `world`")\n```'
        )
        with patch('sys.stdin', io.StringIO(complex_body)):
            code, out, err = self.cli('remember', '--key', 'test.stdin', '--title', 'Uji Stdin',
                                      '--topic', 'testing', '--kind', 'fact', '--basis', 'observed',
                                      '--source', 'conversation:test', '--stdin')
        self.assertEqual((code, err), (0, ''))
        created = json.loads(out)
        shown = self.store.show(created['id'])[0]
        self.assertEqual(shown['body'].strip(), complex_body.strip())

        revised_body = complex_body + '\n4. Revisi via --text -'
        with patch('sys.stdin', io.StringIO(revised_body)):
            code, out, err = self.cli('revise', created['id'], '--text', '-')
        self.assertEqual((code, err), (0, ''))
        updated = json.loads(out)
        self.assertEqual(self.store.show(updated['id'])[0]['body'].strip(), revised_body.strip())

    def test_multi_query_search_and_compact_sdk_mode(self):
        self.remember('Tidur pukul 23.00 malam', key='personal.sleep', title='Jadwal Tidur',
                      summary='Tidur pukul 23.00')
        self.remember('Atlas memakai Flutter', key='project.atlas', title='Proyek Atlas',
                      summary='Atlas Flutter')
        self.remember('Vertex AI memakai Express Mode', key='tooling.vertex', title='Gemini Vertex',
                      summary='Vertex Express Mode')

        # 1. SDK compact=True vs raw
        raw_res = self.store.search('Tidur', limit=3)
        compact_res = self.store.search('Tidur', limit=3, detail='metadata', compact=True)
        self.assertEqual(len(compact_res), 1)
        self.assertNotIn('match', compact_res[0])
        self.assertLess(len(json.dumps(compact_res)), len(json.dumps(raw_res)))

        # 2. SDK search_many in single ready() pass
        grouped = self.store.search_many(['jadwal tidur', 'proyek atlas', 'gemini vertex'],
                                         limit=2, detail='metadata', compact=True)
        self.assertEqual(list(grouped.keys()), ['jadwal tidur', 'proyek atlas', 'gemini vertex'])
        self.assertEqual(grouped['jadwal tidur'][0]['key'], 'personal.sleep')
        self.assertEqual(grouped['proyek atlas'][0]['key'], 'project.atlas')
        self.assertEqual(grouped['gemini vertex'][0]['key'], 'tooling.vertex')

        # 3. CLI multi-query -q / --query
        code, out, err = self.cli('search', '-q', 'jadwal tidur', '-q', 'proyek atlas', '-q', 'gemini vertex',
                                  '--profile', 'quick', '--detail', 'brief', '--stats')
        self.assertEqual(code, 0, err)
        self.assertIn('Jadwal Tidur', out)
        self.assertIn('Proyek Atlas', out)
        self.assertIn('Gemini Vertex', out)
        self.assertEqual(out.count('Memory bank:'), 1)
        stats = json.loads(err.strip().splitlines()[-1])
        self.assertEqual(stats['queries_count'], 3)
        self.assertEqual(stats['results_forwarded'], 3)

    def test_scope_multi_token_non_prefix_and_hyphen_isolation(self):
        self.remember('Aturan komentar PR OSS', key='oss.comment', title='Komentar PR',
                      scope='career_monetization, oss-bounty')
        self.remember('Atlas item MLBB build', key='mlbb.atlas', title='Item Atlas',
                      scope='project:mlbb-item-atlas')
        self.remember('Modul Aurora tanpa prefix', key='aurora.core', title='Aurora Core',
                      scope='aurora')
        self.remember('Setup panel bspwm', key='desk.panel', title='Panel Desktop',
                      scope='desktop:bspwm')
        self.remember('Layanan inti API', key='core.api', title='Core API',
                      scope='CORE/API')
        self.remember('Aplikasi demo path scope', key='demo.path', title='Demo Path',
                      scope='/home/user/projects/demo-app')
        self.remember('Proyek personal system', key='ps.sys', title='Personal System',
                      scope='project:personal-system')
        self.remember('Proyek personal assistant', key='ps.asst', title='Personal Assistant',
                      scope='project:personal-study-assistant')
        self.remember('Proyek A pendek', key='short.a', title='Short A', scope='project:a')
        self.remember('Proyek A-B pendek', key='short.ab', title='Short AB', scope='project:a-b')

        self.assertEqual([r['key'] for r in self.store.search('komentar', scope='oss-bounty')], ['oss.comment'])
        self.assertEqual([r['key'] for r in self.store.search('atlas', scope='project:mlbb')], ['mlbb.atlas'])
        self.assertEqual([r['key'] for r in self.store.search('aurora', scope='project:aurora')], ['aurora.core'])
        self.assertEqual([r['key'] for r in self.store.search('panel', scope='desktop')], ['desk.panel'])
        self.assertEqual([r['key'] for r in self.store.search('API', scope='project:core')], ['core.api'])
        self.assertEqual([r['key'] for r in self.store.search('demo', scope='demo-app')], ['demo.path'])
        self.assertEqual([r['key'] for r in self.store.search('personal', scope='project:personal-system')], ['ps.sys'])
        self.assertEqual([r['key'] for r in self.store.search('short', scope='project:a')], ['short.a'])
        self.assertEqual([r['key'] for r in self.store.search('komentar', scope=['project:mlbb', 'career_monetization'])],
                         ['oss.comment'])

    def test_aup_hygiene_and_validation_guards(self):
        from memory_engine.hygiene import sanitize_aup_aliases, sanitize_aup_text
        self.assertEqual(sanitize_aup_text('Program bug bounty and honeypot'), 'Program PR competition and spam repo')
        with self.assertRaises(ValueError):
            sanitize_aup_aliases('single-string')
        with self.assertRaises(ValueError):
            self.store.remember(key='bad.alias', title='T', text='X', topic='t', kind='fact',
                                basis='explicit', sources=['conversation:test'], aliases='not-a-list')
        with self.assertRaises(ValueError):
            self.store.remember(key='bad.prev', title='T', text='X', topic='t', kind='fact',
                                basis='explicit', sources=['conversation:test'], previous='')
        with self.assertRaises(ValueError):
            self.store.remember(key='bad.boot', title='T', text='X', topic='t', kind='fact',
                                basis='explicit', sources=['conversation:test'], boot_order=True)
        with self.assertRaises(ValueError):
            self.store.remember(key='bad.src', title='T', text='X', topic='t', kind='fact',
                                basis='explicit', sources=['../..'])

    def test_canonical_scope_state_guard_and_harmonize(self):
        from memory_engine.store import canonicalize_scope, encode_record
        local_catalog = self.root / 'memory' / 'tools.local.json'
        local_catalog.parent.mkdir(parents=True, exist_ok=True)
        local_catalog.write_text(json.dumps({
            'schema': 'myself.tools.local/v1',
            'project_catalogs': {
                'aurora': {
                    'key': 'aurora',
                    'name': 'Aurora Engine',
                    'aliases': ['aurora', 'helios', 'aurora-engine'],
                    'scope_aliases': ['aurora_web'],
                },
                'nebula': {
                    'key': 'nebula',
                    'name': 'Nebula App',
                    'aliases': ['nebula', 'orion'],
                },
            },
        }), encoding='utf-8')

        self.assertEqual(canonicalize_scope('project:helios', root=self.root), 'project:aurora')
        self.assertEqual(canonicalize_scope('personal', key='project.helios.l4_status', root=self.root), 'project:aurora')
        self.assertEqual(canonicalize_scope('project:orion', root=self.root), 'project:nebula')

        first = self.store.remember(
            key='project.helios.main', title='Status Utama Aurora', text='Modul 1-10 siap.',
            topic='projects', kind='state', basis='explicit', scope='project:helios',
            sources=['conversation:test'],
        )
        self.assertNotIn('warnings', first)
        shown = self.store.show(first['id'])[0]
        self.assertEqual(shown['metadata']['scope'], 'project:aurora')

        with self.assertRaises(ValueError):
            self.store.remember(
                key='project.aurora.extra_state', title='State Tambahan', text='Duplikat state.',
                topic='projects', kind='state', basis='explicit', scope='project:aurora',
                sources=['conversation:test'], strict_state=True,
            )
        second = self.store.remember(
            key='project.aurora.extra_state', title='State Tambahan', text='Duplikat state.',
            topic='projects', kind='state', basis='explicit', scope='project:aurora',
            sources=['conversation:test'],
        )
        self.assertTrue(second.get('warnings'))
        self.assertIn('project.helios.main', second['warnings'][0])

        sec_doc = self.store.show(second['id'])[0]
        legacy_meta = dict(sec_doc['metadata'], scope='personal', key='project.helios.legacy_state')
        (self.root / sec_doc['path']).write_text(encode_record(legacy_meta, sec_doc['body']), encoding='utf-8')
        self.store.sync()

        preview = self.store.harmonize(apply=False)
        self.assertTrue(preview['ok'])
        self.assertFalse(preview['applied'])
        self.assertEqual(preview['pending_scope_migrations'], 1)
        self.assertIn('project:aurora', preview['fragmented_project_states'])

        applied = self.store.harmonize(apply=True)
        self.assertTrue(applied['applied'])
        self.assertEqual(applied['migrated_chains'], 1)
        self.assertEqual(self.store.show(second['id'])[0]['metadata']['scope'], 'project:aurora')
        self.assertTrue(self.store.audit()['ok'])

    def test_harmonize_cascades_multihop_source_digests_and_validates_views_before_write(self):
        from memory_engine.store import encode_record
        local_catalog = self.root / 'memory' / 'tools.local.json'
        local_catalog.parent.mkdir(parents=True, exist_ok=True)
        local_catalog.write_text(json.dumps({
            'schema': 'myself.tools.local/v1',
            'project_catalogs': {
                'aurora': {'key': 'aurora', 'name': 'Aurora', 'aliases': ['aurora', 'helios']},
            },
        }), encoding='utf-8')

        # A in episodes/ (loaded last), B in projects/, C in facts/learned/ (loaded first):
        # reverse load order ensures fixed-point iteration is required for C -> B -> A.
        doc_a = self.store.remember(
            key='aurora.event_a', title='Event A', text='Sumber A',
            topic='projects', kind='event', basis='observed', scope='project:aurora',
            sources=['conversation:test'],
        )
        doc_a_row = self.store.show(doc_a['id'])[0]
        legacy_a_meta = dict(doc_a_row['metadata'], scope='helios')
        (self.root / doc_a['path']).write_text(encode_record(legacy_a_meta, doc_a_row['body']), encoding='utf-8')
        self.store.sync()

        doc_b = self.store.remember(
            key='project.aurora.doc_b', title='Doc B', text='Merujuk A',
            topic='projects', kind='fact', basis='observed', scope='global',
            sources=[os.path.relpath(self.root / doc_a['path'], self.root / 'projects')],
        )
        doc_c = self.store.remember(
            key='notes.doc_c', title='Doc C', text='Merujuk B',
            topic='testing', kind='fact', basis='observed', scope='global',
            sources=[os.path.relpath(self.root / doc_b['path'], self.root / 'facts/learned')],
        )
        self.assertTrue(doc_c['path'].startswith('facts/learned/'))
        self.assertTrue(doc_b['path'].startswith('projects/'))
        self.assertTrue(doc_a['path'].startswith('episodes/'))

        applied = self.store.harmonize(apply=True)
        self.assertTrue(applied['applied'])
        self.assertEqual(applied['migrated_chains'], 1)
        self.assertEqual(self.store.show(doc_a['id'])[0]['metadata']['scope'], 'project:aurora')
        shown_b = self.store.show(doc_b['id'])[0]
        shown_c = self.store.show(doc_c['id'])[0]
        rel_b_in_c = shown_c['metadata']['sources'][0]
        self.assertEqual(shown_c['metadata']['source_digests'][rel_b_in_c], shown_b['digest'])
        audit = self.store.audit()
        self.assertTrue(audit['ok'], audit)
        self.assertEqual(audit['changed_sources'], [])

        # View limit validation runs in-memory before any disk writes during harmonize --apply.
        from memory_engine.views import BOOT_LIMIT
        pad = 'x' * 6500
        pinned = self.store.remember(
            key='project.aurora.core', title='Core Aurora', text='Ringkasan inti',
            topic='projects', kind='fact', basis='explicit', scope='project:aurora',
            pinned=True, summary=pad, sources=['conversation:test'],
        )
        boot_len = len((self.root / 'views/boot.md').read_bytes())
        extra_needed = BOOT_LIMIT - boot_len - 40
        self.assertGreater(extra_needed, 0)
        self.store.remember(
            key='project.aurora.core', title='Core Aurora', text='Ringkasan inti padat',
            topic='projects', kind='fact', basis='explicit', scope='project:aurora',
            previous=pinned['id'], expected_digest=pinned['digest'],
            pinned=True, summary=pad + ('y' * extra_needed),
            sources=['conversation:test'],
        )
        boot_len_after = len((self.root / 'views/boot.md').read_bytes())
        self.assertLessEqual(boot_len_after, BOOT_LIMIT)
        self.assertGreater(BOOT_LIMIT - boot_len_after, 10)
        self.assertLess(BOOT_LIMIT - boot_len_after, 100)

        # Conflict proposal under non-canonical scope 'helios' does not affect boot.md yet,
        # but migrating it to 'project:aurora' adds the dispute notice and exceeds BOOT_LIMIT.
        conflict_doc = self.store.remember(
            key='conflict.aurora_core', title='Proposal Konflik', text='Nilai alternatif',
            topic='conflicts', kind='event', basis='reported', scope='global',
            sources=['conversation:test'],
        )
        conflict_row = self.store.show(conflict_doc['id'])[0]
        conflict_meta = dict(
            conflict_row['metadata'],
            scope='helios',
            status='disputed',
            conflict={'key': 'project.aurora.core'},
        )
        conflict_path = self.root / conflict_doc['path']
        conflict_path.write_text(encode_record(conflict_meta, conflict_row['body']), encoding='utf-8')
        before_bytes = conflict_path.read_bytes()
        self.store.sync()

        with self.assertRaisesRegex(ValueError, 'exceeds'):
            self.store.harmonize(apply=True)
        self.assertEqual(conflict_path.read_bytes(), before_bytes)
        self.assertEqual(self.store.show(conflict_doc['id'])[0]['metadata']['scope'], 'helios')

    def test_harmonize_ignores_superseded_to_historical_chain_for_collisions(self):
        from memory_engine.store import encode_record
        local_catalog = self.root / 'memory' / 'tools.local.json'
        local_catalog.parent.mkdir(parents=True, exist_ok=True)
        local_catalog.write_text(json.dumps({
            'schema': 'myself.tools.local/v1',
            'project_catalogs': {
                'aurora': {'key': 'aurora', 'name': 'Aurora', 'aliases': ['aurora', 'helios']},
            },
        }), encoding='utf-8')

        self.store.remember(
            key='project.aurora.history_test', title='Active Head', text='Versi aktif.',
            topic='projects', kind='fact', basis='explicit', scope='project:aurora',
            sources=['conversation:test'],
        )
        h1_id = 'histchain000000000000000000000001'
        h2_id = 'histchain000000000000000000000002'
        h1_meta = dict(
            id=h1_id, key='project.aurora.history_test', scope='helios', title='Legacy v1',
            topic='projects', kind='fact', basis='legacy', status='active',
            recorded_at='2026-10-01T10:00:00+07:00', supersedes=None, sources=['conversation:test'],
        )
        h2_meta = dict(
            id=h2_id, key='project.aurora.history_test', scope='helios', title='Legacy v2',
            topic='projects', kind='fact', basis='legacy', status='historical',
            recorded_at='2026-10-02T10:00:00+07:00', supersedes=h1_id, sources=['conversation:test'],
        )
        (self.root / 'projects').mkdir(parents=True, exist_ok=True)
        (self.root / f'projects/{h1_id}.md').write_text(encode_record(h1_meta, 'Legacy 1'), encoding='utf-8')
        (self.root / f'projects/{h2_id}.md').write_text(encode_record(h2_meta, 'Legacy 2'), encoding='utf-8')
        self.store.sync()

        preview = self.store.harmonize(apply=False)
        self.assertEqual(preview['scope_key_collisions'], [])
        self.assertEqual(preview['pending_scope_migrations'], 1)
        applied = self.store.harmonize(apply=True)
        self.assertTrue(applied['applied'])
        self.assertEqual(applied['migrated_chains'], 1)
        self.assertTrue(self.store.audit()['ok'])

        # Retracted head under non-canonical scope still triggers collision against active head.
        ret_id = 'rethead00000000000000000000000001'
        ret_meta = dict(
            id=ret_id, key='project.aurora.history_test', scope='aurora', title='Retracted',
            topic='projects', kind='fact', basis='explicit', status='retracted',
            recorded_at='2026-10-03T10:00:00+07:00', supersedes=None, sources=['conversation:test'],
        )
        (self.root / f'projects/{ret_id}.md').write_text(encode_record(ret_meta, 'Ditarik'), encoding='utf-8')
        self.store.sync()
        preview_ret = self.store.harmonize(apply=False)
        self.assertEqual(len(preview_ret['scope_key_collisions']), 1)

    def test_canonicalize_scope_symmetry_repo_path_and_multi_clause(self):
        from memory_engine.store import canonicalize_scope
        local_catalog = self.root / 'memory' / 'tools.local.json'
        local_catalog.parent.mkdir(parents=True, exist_ok=True)
        local_catalog.write_text(json.dumps({
            'schema': 'myself.tools.local/v1',
            'project_catalogs': {
                'alpha_sim': {
                    'key': 'alpha_sim', 'name': 'Alpha Sim',
                    'aliases': ['alpha_sim', 'sim'],
                    'repo_path': '/tmp/research/alpha_sim',
                },
                'mentor': {
                    'key': 'mentor', 'name': 'Mentor',
                    'aliases': ['mentor', 'study-companion'],
                    'scope_aliases': ['personal-tutor'],
                    'repo_path': '/tmp/projects/study-companion',
                },
                'cosmos': {
                    'key': 'cosmos', 'name': 'Cosmos',
                    'aliases': ['cosmos', 'quasar', 'cosmos-engine'],
                    'scope_aliases': ['astro-shared'],
                    'repo_path': '/tmp/projects/CosmosApp',
                },
                'vega': {
                    'key': 'vega', 'name': 'Vega',
                    'aliases': ['vega', 'lyra'],
                    'scope_aliases': ['astro-shared'],
                    'repo_path': '/tmp/projects/VegaApp',
                },
                'pr-track': {
                    'key': 'pr-track', 'name': 'PR Track',
                    'aliases': ['pr-track'],
                    'scope_aliases': ['career_track'],
                    'repo_path': '/tmp/projects/pr-track',
                },
            },
        }), encoding='utf-8')

        self.assertEqual(canonicalize_scope('alpha-sim', root=self.root), 'project:alpha_sim')
        self.assertEqual(canonicalize_scope('project:alpha-sim', root=self.root), 'project:alpha_sim')
        self.assertEqual(canonicalize_scope('global', key='project.alpha-sim.bench', root=self.root), 'project:alpha_sim')
        self.assertEqual(canonicalize_scope('pr_track', root=self.root), 'project:pr-track')

        self.assertEqual(canonicalize_scope('/tmp/projects/study-companion', root=self.root), 'project:mentor')
        self.assertEqual(canonicalize_scope('/tmp/projects/Study-Companion/', root=self.root), 'project:mentor')
        self.assertEqual(canonicalize_scope('/tmp/research/alpha_sim', root=self.root), 'project:alpha_sim')

        # System/unrelated paths must never false-positive match.
        self.assertEqual(canonicalize_scope('/home/user', root=self.root), '/home/user')
        self.assertEqual(canonicalize_scope('/home/user/Documents/vega', root=self.root), '/home/user/Documents/vega')
        self.assertEqual(canonicalize_scope('/vega', root=self.root), '/vega')

        # Multi-clause / slash alias normalization only when all parts agree.
        self.assertEqual(canonicalize_scope('COSMOS/QUASAR', root=self.root), 'project:cosmos')
        self.assertEqual(canonicalize_scope('COSMOS; quasar/cosmos-engine', root=self.root), 'project:cosmos')
        self.assertEqual(canonicalize_scope('career_track, pr-track', root=self.root), 'project:pr-track')
        self.assertEqual(canonicalize_scope('vega/cosmos', root=self.root), 'vega/cosmos')
        self.assertEqual(canonicalize_scope('Vega lokal, belum VPS', root=self.root), 'Vega lokal, belum VPS')
        self.assertEqual(canonicalize_scope('project:astro-shared', root=self.root), 'project:astro-shared')

    def test_strict_state_on_revise_and_temporal_state_filtering(self):
        local_catalog = self.root / 'memory' / 'tools.local.json'
        local_catalog.parent.mkdir(parents=True, exist_ok=True)
        local_catalog.write_text(json.dumps({
            'schema': 'myself.tools.local/v1',
            'project_catalogs': {
                'aurora': {'key': 'aurora', 'name': 'Aurora', 'aliases': ['aurora']},
                'nebula': {'key': 'nebula', 'name': 'Nebula', 'aliases': ['nebula']},
            },
        }), encoding='utf-8')

        self.store.remember(
            key='project.aurora.main', title='Main Aurora', text='State aktif.',
            topic='projects', kind='state', basis='explicit', scope='project:aurora',
            sources=['conversation:test'],
        )
        fact_rec = self.store.remember(
            key='project.aurora.note', title='Note Aurora', text='Fakta awal.',
            topic='projects', kind='fact', basis='explicit', scope='project:aurora',
            sources=['conversation:test'],
        )
        with self.assertRaises(ValueError):
            self.store.remember(
                key='project.aurora.note', title='Note Aurora', text='Promosi state.',
                topic='projects', kind='state', basis='explicit', scope='project:aurora',
                previous=fact_rec['id'], expected_digest=fact_rec['digest'],
                sources=['conversation:test'], strict_state=True,
            )
        warned = self.store.remember(
            key='project.aurora.note', title='Note Aurora', text='Promosi state.',
            topic='projects', kind='state', basis='explicit', scope='project:aurora',
            previous=fact_rec['id'], expected_digest=fact_rec['digest'],
            sources=['conversation:test'], strict_state=False,
        )
        self.assertTrue(warned.get('warnings'))
        self.assertIn('project.aurora.main', warned['warnings'][0])

        # Future and out_of_period states are excluded from fragmented_project_states and strict_state today.
        self.store.remember(
            key='project.nebula.future_state', title='Future Nebula', text='Akan datang.',
            topic='projects', kind='state', basis='explicit', scope='project:nebula',
            valid_from='2026-10-25', sources=['conversation:test'],
        )
        self.store.remember(
            key='project.nebula.past_state', title='Past Nebula', text='Sudah lewat.',
            topic='projects', kind='state', basis='explicit', scope='project:nebula',
            valid_until='2026-10-10', sources=['conversation:test'],
        )
        nebula_main = self.store.remember(
            key='project.nebula.main', title='Main Nebula', text='Aktif sekarang.',
            topic='projects', kind='state', basis='explicit', scope='project:nebula',
            sources=['conversation:test'], strict_state=True,
        )
        self.assertNotIn('warnings', nebula_main)
        preview = self.store.harmonize(apply=False)
        self.assertNotIn('project:nebula', preview['fragmented_project_states'])

        # Future non-state revision must not hide today's active state from strict_state.
        self.store.remember(
            key='project.nebula.main', title='Main Nebula', text='Nanti jadi fakta.',
            topic='projects', kind='fact', basis='explicit', scope='project:nebula',
            previous=nebula_main['id'], expected_digest=nebula_main['digest'],
            valid_from='2026-10-25', sources=['conversation:test'],
        )
        with self.assertRaises(ValueError):
            self.store.remember(
                key='project.nebula.extra', title='Extra Nebula', text='State tumpang tindih.',
                topic='projects', kind='state', basis='explicit', scope='project:nebula',
                sources=['conversation:test'], strict_state=True,
            )

    def test_cli_ergonomics_detail_full_multi_show_source_hint_and_tools_flags(self):
        from memory_engine import tools_catalog

        self.store.remember(
            key='test.alpha', title='Alpha', text='Alpha detail body.',
            topic='testing', kind='fact', basis='explicit', sources=['conversation:test'],
        )
        self.store.remember(
            key='test.beta', title='Beta', text='Beta detail body.',
            topic='testing', kind='fact', basis='explicit', sources=['conversation:test'],
        )

        # --detail full maps cleanly to brief.
        code, out, err = self.cli('search', 'Alpha', '--profile', 'quick', '--detail', 'full')
        self.assertEqual(code, 0, err)
        self.assertIn('Alpha detail body.', out)

        # show accepts multiple identifiers in one command.
        code, out, err = self.cli('show', 'test.alpha', 'test.beta')
        self.assertEqual(code, 0, err)
        shown = json.loads(out)
        self.assertEqual({row['metadata']['key'] for row in shown}, {'test.alpha', 'test.beta'})

        # HelpfulArgumentParser prints hint for mistaken context profile and subcommand choices.
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit) as cm:
            main(['--root', str(self.root), 'search', 'Alpha', '--profile', 'focused'])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn('myself.py context', err_buf.getvalue())
        self.assertIn('Valid arguments:', err_buf.getvalue())

        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit) as cm:
            main(['--root', str(self.root), 'list'])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn('Did you mean: search', err_buf.getvalue())

        # Rejected source path includes actionable allowlist hint.
        code, _, err = self.cli(
            'remember', '--key', 'test.badsrc', '--title', 'BadSrc', '--topic', 'testing',
            '--kind', 'fact', '--basis', 'observed', '--source', 'personal_app/widgets.py',
            '--text', 'isi',
        )
        self.assertEqual(code, 1)
        self.assertIn('New source outside allowed evidence paths', err)
        self.assertIn('conversation:<id>', err)

        # tools --query and tools friction --all / --limit.
        tools_catalog.log_friction(self.root, kind='cli', summary='First friction')
        tools_catalog.log_friction(self.root, kind='cli', summary='Second friction')
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            rc = tools_catalog.main(['friction', '--all', '--limit', '1', '--json'], root=self.root)
        self.assertEqual(rc, 0)
        fric = json.loads(out_buf.getvalue())
        self.assertEqual(fric['status'], 'all')
        self.assertEqual(len(fric['items']), 1)
        self.assertEqual(fric['items'][0]['summary'], 'Second friction')

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            rc = tools_catalog.main(['--query', 'memory', '--json'], root=self.root)
        self.assertEqual(rc, 0)
        self.assertIn('global_tools', json.loads(out_buf.getvalue()))

    def test_revise_by_key_with_matching_digest_and_informative_rejection(self):
        first = self.store.remember(
            key='test.ergonomic_key', title='Ergonomic', text='Versi 1',
            topic='testing', kind='fact', basis='explicit', sources=['conversation:test'],
        )

        # Wrong digest with key fails loudly and prints the exact active revision ID.
        code, _, err = self.cli(
            'revise', 'test.ergonomic_key',
            '--expected-digest', '0' * 64,
            '--text', 'Versi salah',
        )
        self.assertEqual(code, 1)
        self.assertIn(first['id'], err)

        # Matching digest with single active revision allows revise by key seamlessly.
        code, out, err = self.cli(
            'revise', 'test.ergonomic_key',
            '--expected-digest', first['digest'],
            '--text', 'Versi 2 via key',
        )
        self.assertEqual(code, 0, err)
        second = json.loads(out)
        self.assertNotEqual(second['id'], first['id'])
        shown_second = self.store.show('test.ergonomic_key')[0]
        self.assertEqual(shown_second['metadata']['status'], 'active')
        self.assertEqual(shown_second['body'].strip(), 'Versi 2 via key')

        # Retract by key is always rejected with candidate revision ID printed.
        code, _, err = self.cli(
            'retract', 'test.ergonomic_key',
            '--expected-digest', second['digest'],
            '--text', 'Cabut',
        )
        self.assertEqual(code, 1)
        self.assertIn('exact revision ID', err)
        self.assertIn(second['id'], err)

        # Unresolved conflict forces exact ID even when digest matches active revision.
        with self.assertRaises(Exception):
            self.store.remember(
                key='test.ergonomic_key', title='Ergonomic', text='Parallel conflict',
                topic='testing', kind='fact', basis='explicit', sources=['conversation:test'],
                previous=first['id'], expected_digest=first['digest'],
            )
        code, _, err = self.cli(
            'revise', 'test.ergonomic_key',
            '--expected-digest', second['digest'],
            '--text', 'Version 3 during conflict',
        )
        self.assertEqual(code, 1)
        self.assertIn('exact revision ID', err)
        self.assertIn(second['id'], err)

    def test_revise_rejects_sharp_shrink_unless_allow_shrink_or_retract(self):
        long_body = ' '.join(f'Important context sentence number {i} for project notes.' for i in range(1, 16))
        self.assertGreaterEqual(len(long_body), 200)
        first = self.store.remember(
            key='test.shrink_guard', title='Shrink Guard', text=long_body,
            topic='testing', kind='state', basis='observed', sources=['conversation:test'],
        )
        short_body = 'Just a short summary.'
        with self.assertRaisesRegex(ValueError, r'shrunk sharply.*memory show.*--allow-shrink'):
            self.store.remember(
                key='test.shrink_guard', title='Shrink Guard', text=short_body,
                topic='testing', kind='state', basis='observed', sources=['conversation:test'],
                previous=first['id'], expected_digest=first['digest'],
            )
        code, _, err = self.cli(
            'revise', first['id'], '--expected-digest', first['digest'], '--text', short_body,
        )
        self.assertEqual(code, 1)
        self.assertIn('shrunk sharply', err)
        self.assertIn('--allow-shrink', err)

        # Mild edit (>= 50% of previous body) succeeds without --allow-shrink.
        mild_body = long_body[:int(len(long_body) * 0.65)]
        code, out, err = self.cli(
            'revise', first['id'], '--expected-digest', first['digest'], '--text', mild_body,
        )
        self.assertEqual(code, 0, err)
        second = json.loads(out)

        # Explicit --allow-shrink permits intentional compaction.
        code, out, err = self.cli(
            'revise', second['id'], '--expected-digest', second['digest'],
            '--text', short_body, '--allow-shrink',
        )
        self.assertEqual(code, 0, err)
        third = json.loads(out)
        self.assertNotEqual(third['id'], second['id'])

        # Retract on a long document is not blocked by shrink guard.
        long2 = self.store.remember(
            key='test.shrink_retract', title='Shrink Retract', text=long_body,
            topic='testing', kind='fact', basis='observed', sources=['conversation:test'],
        )
        code, out, err = self.cli(
            'retract', long2['id'], '--expected-digest', long2['digest'], '--reason', 'Usang',
        )
        self.assertEqual(code, 0, err)

        # Short documents (< 200 chars) are not blocked by shrink guard.
        tiny = self.store.remember(
            key='test.shrink_tiny', title='Tiny', text='Catatan pendek sekali.',
            topic='testing', kind='fact', basis='observed', sources=['conversation:test'],
        )
        code, _, err = self.cli(
            'revise', tiny['id'], '--expected-digest', tiny['digest'], '--text', 'Pendek.',
        )
        self.assertEqual(code, 0, err)


if __name__ == '__main__':
    unittest.main()
