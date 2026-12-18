"""Evidence recovery must prove old bytes, never accept a replacement digest."""
from datetime import date
import hashlib
from pathlib import Path
import tempfile
import unittest

from memory_engine.evidence import preserve_evidence, snapshot_path
from memory_engine.store import Store, encode_record


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root, today=date(2026, 10, 25))
        self.proof = self.root / 'sources/proof.md'
        self.proof.parent.mkdir()
        self.proof.write_bytes(b'original proof\r\n')

    def remember(self, **changes):
        args = dict(key='test', title='Fact', text='A recorded fact', topic='test',
                    kind='fact', basis='observed', sources=['../../sources/proof.md'])
        args.update(changes)
        return self.store.remember(**args)

    def test_changed_origin_retains_exact_evidence_and_visible_warning(self):
        first = self.remember()
        canonical = (self.root / first['path']).read_bytes()
        old_digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        self.proof.write_text('later document, different evidence')
        report = self.store.audit()
        self.assertTrue(report['ok'], report)
        self.assertEqual(len(report['changed_sources']), 1)
        self.assertEqual(report['unresolved_changed_sources'], [])
        archive = report['verified_archived_sources'][0]
        self.assertEqual(archive['sha256'], old_digest)
        self.assertEqual((self.root / archive['snapshot']).read_bytes(), b'original proof\r\n')
        self.assertEqual((self.root / first['path']).read_bytes(), canonical)
        shown = self.store.show(first['id'])[0]
        self.assertEqual(shown['source_snapshots']['../../sources/proof.md'], archive['snapshot'])

    def test_missing_origin_is_visible_but_verified_archive_keeps_evidence(self):
        self.remember()
        self.proof.unlink()
        report = self.store.audit()
        self.assertEqual(len(report['missing_sources']), 1)
        self.assertEqual(report['unresolved_missing_sources'], [])
        self.assertEqual(report['verified_archived_sources'][0]['origin_state'], 'missing')
        self.assertTrue(report['ok'], report)

    def test_revise_inherits_missing_origin_through_verified_snapshot_only(self):
        first = self.remember()
        old_digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        self.proof.unlink()
        extra = self.root / 'sources/extra.md'
        extra.write_text('new proof')
        second = self.remember(previous=first['id'], expected_digest=self.store.show(first['id'])[0]['digest'],
                               sources=['../../sources/proof.md', '../../sources/extra.md'])
        meta = self.store.show(second['id'])[0]['metadata']
        self.assertEqual(meta['source_digests']['../../sources/proof.md'], old_digest)
        with self.assertRaises(FileNotFoundError):
            self.remember(key='other', sources=['../../sources/proof.md'])

    def test_missing_origin_with_parentheses_does_not_confuse_reference_identity(self):
        renamed = self.proof.with_name('proof (original).md')
        self.proof.rename(renamed)
        self.remember(sources=['../../sources/proof (original).md'])
        renamed.unlink()
        report = self.store.audit()
        self.assertEqual(len(report['missing_sources']), 1)
        self.assertEqual(report['unresolved_missing_sources'], [])
        self.assertTrue(report['ok'], report)

    def test_legacy_changed_source_still_fails_without_exact_archive(self):
        digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        path = self.root / 'facts/legacy.md'
        path.parent.mkdir()
        meta = dict(id='legacy', key='legacy', scope='global', title='Legacy', topic='test',
                    kind='fact', basis='observed', status='active',
                    recorded_at='2026-10-24T00:00:00+07:00', sources=['../sources/proof.md'],
                    source_digests={'../sources/proof.md': digest})
        path.write_text(encode_record(meta, 'Old recorded statement'))
        original = path.read_bytes()
        self.store.sync()
        self.proof.write_text('new content')
        report = self.store.audit()
        self.assertFalse(report['ok'])
        self.assertEqual(len(report['unresolved_changed_sources']), 1)
        with self.store.lock():
            preserve_evidence(self.store.files, b'original proof\r\n')
        self.assertTrue(self.store.audit()['ok'])
        self.assertEqual(path.read_bytes(), original)

    def test_corrupt_archive_fails_even_when_origin_is_intact(self):
        first = self.remember()
        digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        archive = self.root / snapshot_path(digest)
        archive.write_bytes(b'forged evidence')
        report = self.store.audit()
        self.assertFalse(report['ok'])
        self.assertTrue(report['errors'])
        self.assertTrue(self.store.show(first['id'])[0]['evidence_errors'])
        with self.assertRaisesRegex(ValueError, 'Evidence snapshot'):
            self.remember(key='second')
        self.assertEqual(archive.read_bytes(), b'forged evidence')

    def test_missing_and_corrupt_archive_cannot_hide_missing_source(self):
        self.remember()
        digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        archive = self.root / snapshot_path(digest)
        self.proof.unlink()
        archive.unlink()
        report = self.store.audit()
        self.assertFalse(report['ok'])
        self.assertEqual(len(report['unresolved_missing_sources']), 1)
        archive.write_bytes(b'wrong historical bytes')
        report = self.store.audit()
        self.assertFalse(report['ok'])
        self.assertEqual(report['verified_archived_sources'], [])

    def test_snapshot_symlink_is_rejected_without_touching_target(self):
        first = self.remember()
        digest = hashlib.sha256(self.proof.read_bytes()).hexdigest()
        archive = self.root / snapshot_path(digest)
        archive.unlink()
        archive.symlink_to(self.proof)
        self.assertFalse(self.store.audit()['ok'])
        self.assertTrue(self.store.show(first['id'])[0]['evidence_errors'])
        with self.assertRaises((ValueError, OSError)):
            self.remember(key='second')
        self.assertEqual(self.proof.read_bytes(), b'original proof\r\n')

    def test_raw_bytes_are_preserved_and_archives_are_not_retrieval_documents(self):
        self.proof.write_bytes(b'privatearchiveneedle\x00\xff\r\n')
        first = self.remember()
        archive = next(iter(self.store.show(first['id'])[0]['source_snapshots'].values()))
        self.assertEqual((self.root / archive).read_bytes(), self.proof.read_bytes())
        self.assertEqual(self.store.search('privatearchiveneedle'), [])
        self.assertTrue(self.store.audit()['ok'])

    def test_repaired_current_link_does_not_erase_historical_warning(self):
        first = self.remember(text='See [proof](missing.md)')
        self.assertEqual(len(self.store.audit()['active_broken_links']), 1)
        self.remember(text='See [proof](../../sources/proof.md)', previous=first['id'],
                      expected_digest=first['digest'])
        report = self.store.audit()
        self.assertEqual(report['active_broken_links'], [])
        self.assertEqual(len(report['historical_broken_links']), 1)
        self.assertEqual(len(report['broken_links']), 1)


if __name__ == '__main__':
    unittest.main()
