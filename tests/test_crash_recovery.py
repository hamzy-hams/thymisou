"""Integration tests using abrupt process exits, real SQLite journals and flock."""
from datetime import date
import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from memory_engine.filesystem import BankFiles
from memory_engine.store import Store


def crash_writer(root, previous, digest, stage):
    store = Store(Path(root), today=date(2026, 10, 22))
    original_write = BankFiles.write
    if stage == 'before_source_replace':
        original_replace = os.replace
        def replace(src, dst, *args, **kwargs):
            directory = os.readlink(f"/proc/self/fd/{kwargs['dst_dir_fd']}") if 'dst_dir_fd' in kwargs else ''
            if '/facts/' in directory and str(dst).endswith('.md'):
                os._exit(73)
            return original_replace(src, dst, *args, **kwargs)
        os.replace = replace
    elif stage in ('before_source', 'during_views'):
        def write(files, path, text):
            relative = files.relative(path)
            if (stage == 'before_source' and relative.parts[0] == 'facts') or (
                    stage == 'during_views' and relative == Path('views/active_state.md')):
                os._exit(73)
            return original_write(files, path, text)
        BankFiles.write = write
    elif stage == 'after_source':
        store.connect = lambda *a, **k: os._exit(73)
    elif stage == 'during_index':
        def sync(conn, *args):
            conn.execute('DELETE FROM documents')
            os._exit(73)
        store._sync = sync
    store.remember(key='crash', title='Crash', text='newvalue', kind='state', topic='test',
                   basis='explicit', sources=['conversation:crash'], previous=previous,
                   expected_digest=digest, pinned=True, summary='New summary')


def crash_rebuild(root):
    original = os.replace
    def replace(src, dst, *args, **kwargs):
        if str(src).startswith('.rebuild-') and dst == 'memory.sqlite3':
            os._exit(73)
        return original(src, dst, *args, **kwargs)
    os.replace = replace
    Store(Path(root), today=date(2026, 10, 22)).rebuild()


def hold_lock(root, signal):
    with Store(Path(root)).lock():
        signal.send('locked')
        signal.recv()


def concurrent_revision(root, base, digest, barrier, result, text):
    barrier.wait(10)
    try:
        Store(Path(root)).remember(key='crash', title='Crash', text=text, kind='state',
                                  topic='test', basis='explicit', sources=['conversation:race'],
                                  previous=base, expected_digest=digest, pinned=False)
        result.put('written')
    except ValueError as exc:
        result.put('conflict' if 'conflict proposal' in str(exc) else str(exc))


class CrashRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root, today=date(2026, 10, 22))
        self.first = self.store.remember(key='crash', title='Crash', text='oldvalue', kind='state',
            topic='test', basis='explicit', sources=['conversation:crash'], pinned=True, summary='Old summary')
        self.ctx = multiprocessing.get_context('spawn')

    def run_child(self, target, *args):
        worker = self.ctx.Process(target=target, args=(str(self.root), *args))
        worker.start()
        try:
            worker.join(15)
            self.assertFalse(worker.is_alive(), 'child timed out')
            self.assertEqual(worker.exitcode, 73)
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(5)

    def test_crash_before_source_leaves_old_fact_intact(self):
        self.run_child(crash_writer, self.first['id'], self.first['digest'], 'before_source')
        self.assertEqual(self.store.search('oldvalue')[0]['id'], self.first['id'])
        self.assertEqual(self.store.search('newvalue'), [])
        self.assertTrue(self.store.audit()['ok'])

    def test_crash_with_unpublished_tempfile_never_exposes_partial_canonical_data(self):
        self.run_child(crash_writer, self.first['id'], self.first['digest'], 'before_source_replace')
        self.assertEqual(self.store.search('newvalue'), [])
        self.assertEqual(len(self.store.search('oldvalue')), 1)
        self.assertTrue(self.store.audit()['ok'])

    def assert_recovered_revision(self, stage):
        source = self.root / self.first['path']
        before = source.read_bytes()
        self.run_child(crash_writer, self.first['id'], self.first['digest'], stage)
        self.store.sync()
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(len(self.store.search('newvalue')), 1)
        self.assertEqual(self.store.search('oldvalue'), [])
        self.assertIn('New summary', (self.root / 'views/boot.md').read_text())
        self.assertTrue(self.store.audit()['ok'])

    def test_crash_after_source_recovers_index_and_boot(self):
        self.assert_recovered_revision('after_source')

    def test_crash_during_index_transaction_rolls_back_then_reconciles(self):
        self.assert_recovered_revision('during_index')

    def test_crash_between_view_replacements_is_recoverable(self):
        self.assert_recovered_revision('during_views')

    def test_crash_before_rebuild_publication_preserves_old_index(self):
        database = self.root / '.index/memory.sqlite3'
        before = database.read_bytes()
        self.run_child(crash_rebuild)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(len(self.store.search('oldvalue')), 1)
        self.assertTrue(self.store.audit()['ok'])

    def test_killed_holder_releases_lock_and_timeout_has_owner_details(self):
        parent, child = self.ctx.Pipe()
        worker = self.ctx.Process(target=hold_lock, args=(str(self.root), child))
        worker.start()
        try:
            self.assertTrue(parent.poll(10))
            self.assertEqual(parent.recv(), 'locked')
            with self.assertRaisesRegex(ValueError, 'last holder.*pid'):
                Store(self.root, lock_timeout=0.05).sync()
            worker.kill()
            worker.join(5)
            self.assertEqual(len(self.store.search('oldvalue')), 1)
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(5)
            parent.close()
            child.close()

    def test_simultaneous_agents_preserve_losing_proposal_and_original(self):
        barrier, result = self.ctx.Barrier(2), self.ctx.Queue()
        workers = [self.ctx.Process(target=concurrent_revision,
                    args=(str(self.root), self.first['id'], self.first['digest'], barrier, result, value))
                   for value in ('alpha', 'beta')]
        for worker in workers:
            worker.start()
        try:
            for worker in workers:
                worker.join(15)
                self.assertFalse(worker.is_alive())
                self.assertEqual(worker.exitcode, 0)
            self.assertEqual(sorted(result.get(timeout=2) for _ in workers), ['conflict', 'written'])
            self.assertEqual(len(self.store.show('crash')), 1)
            conflicts = self.store.audit()['conflicts']
            self.assertEqual(len(conflicts), 1)
            proposal = self.store.show(conflicts[0])[0]
            self.assertIn(proposal['body'].strip(), ('alpha', 'beta'))
            self.assertTrue((self.root / self.first['path']).exists())
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join(5)
            result.close()
            result.join_thread()
