import errno
import os
import shutil
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import motionkit.history as store
from motionkit.document import Document, MotionError


FIXTURES = Path(__file__).with_name('fixtures')
PROJECT = FIXTURES / 'project.motn'


def rename(name):
    return [{'op': 'rename', 'node': 31, 'name': name}]


class HistoryCacheTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        scratch = tempfile.TemporaryDirectory(dir=base, prefix='.motionkit-test-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.path = self.root / PROJECT.name
        self.addCleanup(store._cache.clear)
        env = patch.dict(os.environ, MOTIONKIT_HOME=str(self.root / 'home'))
        env.start()
        self.addCleanup(env.stop)
        shutil.copyfile(PROJECT, self.path)
        self.path.chmod(0o640)

    def compare_cold(self, scenario):
        traces = []
        for cold in (False, True):
            root = self.root / ('cold' if cold else 'warm')
            root.mkdir()
            path = root / PROJECT.name
            shutil.copyfile(PROJECT, path)
            trace = []

            def call(action, *args, **kwargs):
                if cold:
                    store._cache.clear()
                result = action(*args, **kwargs)
                if isinstance(result, dict):
                    item = {key: value for key, value in result.items() if key not in ('path', 'outsideSnapshot')}
                    if 'outsideSnapshot' in result:
                        item['outsideSnapshot'] = Path(result['outsideSnapshot']).read_bytes()
                    trace.append(item)
                if path.exists():
                    trace.append(path.read_bytes())
                return result

            scenario(path, call)
            traces.append(trace)
        self.assertEqual(*traces)

    def test_toggle_branch_and_outside_changes_match_cold_cache(self):
        def scenario(path, call):
            alias = path.with_name('alias.motn')
            alias.symlink_to(path)
            baseline = path.read_bytes()
            call(store.edit, alias, rename('First'))
            self.assertEqual(call(store.edit, path, rename('First'))['undoDepth'], 1)
            self.assertEqual(call(store.edit, path, [])['undoDepth'], 1)
            call(store.edit, alias, rename('Pretend'), dry_run=True)
            call(store.edit, path, rename('Second'))
            call(store.undo, alias)
            call(store.redo, path)
            call(store.undo, path)
            self.assertEqual(call(store.edit, alias, rename('Branch'))['redoDepth'], 0)
            outside = path.read_bytes().replace(b'"Branch"', b'"Edited"')
            replacement = path.with_name('replacement')
            replacement.write_bytes(outside)
            os.replace(replacement, path)
            self.assertTrue(call(store.history, alias)['outsideChange'])
            self.assertTrue(call(store.edit, path, rename('Third'))['outsideChange'])
            call(store.undo, path)
            self.assertEqual(path.read_bytes(), outside)
            call(store.redo, alias)
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                call(store.history, alias)
            path.write_bytes(baseline)
            self.assertTrue(call(store.history, path)['outsideChange'])
            self.assertTrue(call(store.undo, alias)['outsideChange'])

        self.compare_cold(scenario)

    def test_retention_and_undo_to_end_match_cold_cache(self):
        def scenario(path, call):
            oldest_retained = None
            for index in range(store.LIMIT + 2):
                call(store.edit, path, rename(f'Title {index}'))
                if index == 1:
                    oldest_retained = path.read_bytes()
            self.assertEqual(call(store.history, path)['undoDepth'], store.LIMIT)
            for _ in range(store.LIMIT):
                call(store.undo, path)
            self.assertEqual(path.read_bytes(), oldest_retained)
            with self.assertRaisesRegex(MotionError, 'Nothing to undo'):
                call(store.undo, path)
            self.assertEqual(call(store.history, path)['redoDepth'], store.LIMIT)
            call(store.redo, path)
            self.assertEqual(call(store.edit, path, rename('Fork'))['redoDepth'], 0)
            self.assertEqual(len(list(store._home(path).glob('*.snapshot'))), 3)

        self.compare_cold(scenario)

    def test_failed_replace_then_success_matches_cold_cache(self):
        replace = os.replace

        def scenario(path, call):
            call(store.edit, path, rename('Before'))
            before = path.read_bytes()

            def fail_document(source, destination):
                if destination == path:
                    raise PermissionError('Document replacement blocked')
                return replace(source, destination)

            with patch.object(store.os, 'replace', side_effect=fail_document):
                with self.assertRaisesRegex(PermissionError, 'replacement blocked'):
                    call(store.edit, path, rename('Rejected'))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(call(store.history, path)['undoDepth'], 1)
            call(store.edit, path, rename('Succeeded'))
            call(store.undo, path)
            self.assertEqual(path.read_bytes(), before)

        self.compare_cold(scenario)

    def test_other_process_history_change_is_seen_without_a_file_change(self):
        path = self.path
        baseline = path.read_bytes()
        store.edit(path, rename('First'))
        path.write_bytes(baseline)
        self.assertEqual(store.history(path)['undoDepth'], 1)
        inode = path.stat().st_ino
        with patch.object(store, '_cache', OrderedDict()):
            store.undo(path)
        self.assertEqual(path.stat().st_ino, inode)
        with patch.object(store, '_read_file', side_effect=AssertionError('reread document')):
            state = store.history(path)
        self.assertEqual((state['undoDepth'], state['redoDepth']), (0, 1))
        self.assertFalse(state['outsideChange'])

    def test_identical_replacement_reuses_parse_and_matching_transitions(self):
        path = self.path
        store.edit(path, rename('First'))
        first = path.read_bytes()
        replacement = path.with_name('replacement')
        replacement.write_bytes(first)
        replacement.chmod(0o640)
        os.replace(replacement, path)
        with patch.object(Document, '_read', side_effect=AssertionError('reparsed document')):
            self.assertEqual(store.read(path, lambda doc: doc.to_bytes()), first)
            with patch.object(store, '_digest', wraps=store._digest) as digest:
                with patch.object(store, '_read_file', side_effect=AssertionError('reread document')):
                    store.edit(path, rename('Second'))
                    digest.assert_called_once()
                    store.undo(path)
                    self.assertEqual(store.read(path, lambda doc: doc.tree()[1]['children'][0]['name']), 'First')
                    store.redo(path)
                    self.assertEqual(store.read(path, lambda doc: doc.tree()[1]['children'][0]['name']), 'Second')
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_cache_evicts_least_recent_paths_and_keeps_oversized_latest(self):
        first = self.path
        second = self.root / 'second.motn'
        third = self.root / 'third.motn'
        for path in (second, third):
            shutil.copyfile(first, path)

        def identity(doc):
            return doc

        with patch.object(store, '_CACHE_COUNT', 2):
            original = store.read(first, identity)
            stale = store.read(second, identity)
            self.assertIs(store.read(first, identity), original)
            store.read(third, identity)
            self.assertIs(store.read(first, identity), original)
        with patch.object(store, '_CACHE_BYTES', 1):
            latest = store.read(second, identity)
            self.assertIsNot(latest, stale)
            self.assertIs(store.read(second, identity), latest)
            self.assertIsNot(store.read(first, identity), original)

    def test_outside_write_before_replace_refuses_commit(self):
        path = self.path
        store.edit(path, rename('Before'))
        outside = path.read_bytes().replace(b'"Before"', b'"Outside"')
        save = store._save

        def modify_after_pending(directory, state):
            save(directory, state)
            if 'pending' in state:
                path.write_bytes(outside)

        with patch.object(store, '_save', side_effect=modify_after_pending):
            with self.assertRaisesRegex(MotionError, 'changed before it could be replaced'):
                store.edit(path, rename('Rejected'))
        self.assertEqual(path.read_bytes(), outside)
        result = store.history(path)
        self.assertTrue(result['outsideChange'])
        self.assertEqual(result['undoDepth'], 1)

    def test_history_after_a_crash_around_the_replacement(self):
        class Crash(BaseException):
            pass

        path = self.path
        store.edit(path, rename('One'))
        one = path.read_bytes()
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                replace, save = os.replace, store._save

                def crash(source, destination):
                    if destination != path:
                        return replace(source, destination)
                    if replaced:
                        replace(source, destination)
                    raise Crash

                def no_cleanup(directory, state):
                    if 'pending' in state:
                        save(directory, state)

                with patch.object(store.os, 'replace', side_effect=crash), \
                        patch.object(store, '_save', side_effect=no_cleanup), self.assertRaises(Crash):
                    store.edit(path, rename('Two'))
                store._cache.clear()
                self.assertEqual(store.history(path)['undoDepth'], 2 if replaced else 1)
                self.assertFalse(store.history(path)['outsideChange'])
        # Another program puts the earlier content back: the edit stays in the history.
        self.root.joinpath('copy').write_bytes(one)
        os.replace(self.root / 'copy', path)
        self.assertEqual((store.history(path)['undoDepth'], store.history(path)['outsideChange']), (2, True))
        store.undo(path)
        self.assertEqual(path.read_bytes(), one)

    def test_outside_write_during_commit_is_not_cached_as_our_write(self):
        path = self.path
        replace = os.replace

        def modify_after_replace(source, destination):
            replace(source, destination)
            if destination == path:
                st = path.stat()
                path.write_bytes(path.read_bytes().replace(b'"Motion"', b'"Edited"'))
                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

        with patch.object(store.os, 'replace', side_effect=modify_after_replace):
            store.edit(path, rename('Motion'))
        self.assertTrue(store.history(path)['outsideChange'])
        self.assertEqual(store.read(path, lambda doc: doc.tree()[1]['children'][0]['name']), 'Edited')

    def test_snapshot_clone_fallback_and_digest_check(self):
        path = self.path
        baseline = path.read_bytes()
        with patch.object(store, '_clone', side_effect=OSError(errno.EXDEV, 'cross-device link')) as clone:
            store.edit(path, rename('Fallback'))
        clone.assert_called_once()
        directory = store._home(path)
        edited = path.read_bytes()
        latest = directory / (store._digest(edited) + '.snapshot')
        self.assertEqual(latest.read_bytes(), edited)
        self.assertEqual(latest.stat().st_mode & 0o777, 0o600)
        (directory / (store._digest(baseline) + '.snapshot')).write_bytes(b'damaged')
        with self.assertRaisesRegex(MotionError, 'snapshot is damaged'):
            store.undo(path)
        self.assertEqual(path.read_bytes(), edited)
        self.assertEqual(store.history(path)['undoDepth'], 1)

    def test_copy_from_self_reads_pre_edit_bytes_and_donor_changes_invalidate(self):
        path = self.path
        alias = path.with_name('alias.motn')
        alias.symlink_to(path)
        donor = self.root / 'donors.moti'
        shutil.copyfile(FIXTURES / donor.name, donor)
        copy_self = {'op': 'copyFrom', 'source': str(alias), 'node': 31, 'parent': 30}
        result = store.edit(path, [*rename('Updated'), copy_self])
        ident = result['results'][-1]['id']
        self.assertEqual(ET.parse(path).find(f'.//*[@id="{ident}"]').get('name'), 'Title')
        copy_donor = {'op': 'copyFrom', 'source': str(donor), 'node': 'Box', 'parent': None}
        store.edit(path, [copy_donor])
        donor.write_bytes(donor.read_bytes().replace(b'name="Box"', b'name="New"'))
        result = store.edit(path, [{**copy_donor, 'node': 'New'}])
        ident = result['results'][0]['id']
        self.assertEqual(ET.parse(path).find(f'.//*[@id="{ident}"]').get('name'), 'New')

    def test_rollback_after_undo_and_edit_restores_accepted_history(self):
        def scenario(path, call):
            call(store.edit, path, rename('First'))
            first = path.read_bytes()
            call(store.edit, path, rename('Accepted'))
            accepted = path.read_bytes()
            point = call(store.checkpoint, path)
            call(store.undo, path)
            call(store.edit, path, rename('Unconfirmed branch'))
            archived = path.read_bytes()
            call(store.rollback, path, point)
            self.assertEqual(path.read_bytes(), accepted)
            self.assertEqual(call(store.history, path)['undoDepth'], 2)
            snapshot = store._home(path) / (store._digest(archived) + '.snapshot')
            self.assertEqual(snapshot.read_bytes(), archived)
            call(store.undo, path)
            self.assertEqual(path.read_bytes(), first)

        self.compare_cold(scenario)

    def test_rollback_after_retention_limit_drops_only_pruned_entries(self):
        def scenario(path, call):
            call(store.edit, path, rename('Accepted'))
            accepted = path.read_bytes()
            point = call(store.checkpoint, path)
            for index in range(store.LIMIT + 1):
                call(store.edit, path, rename(f'Unconfirmed {index}'))
            call(store.rollback, path, point)
            self.assertEqual(path.read_bytes(), accepted)
            state = call(store.history, path)
            self.assertEqual((state['undoDepth'], state['redoDepth']), (0, 0))

        self.compare_cold(scenario)

    def test_rollback_no_op_and_matching_bytes_leave_document_inode_alone(self):
        def scenario(path, call):
            call(store.edit, path, rename('Accepted'))
            initial = path.stat().st_ino
            accepted = path.read_bytes()
            point = call(store.checkpoint, path)
            call(store.edit, path, rename('Accepted'))
            call(store.rollback, path, point)
            self.assertEqual(path.stat().st_ino, initial)
            call(store.edit, path, rename('Unconfirmed'))
            call(store.edit, path, rename('Accepted'))
            self.assertEqual(path.read_bytes(), accepted)
            current = path.stat().st_ino
            call(store.rollback, path, point)
            self.assertEqual(path.stat().st_ino, current)
            self.assertEqual(call(store.history, path)['undoDepth'], 1)

        self.compare_cold(scenario)

    def test_rollback_refuses_outside_edit_without_changing_history(self):
        path = self.path
        point = store.checkpoint(path)
        store.edit(path, rename('Unconfirmed'))
        outside = path.read_bytes().replace(b'"Unconfirmed"', b'"Outside"')
        path.write_bytes(outside)
        state_path = store._home(path) / 'state.json'
        state = state_path.read_bytes()
        with self.assertRaisesRegex(MotionError, 'changed outside MotionKit'):
            store.rollback(path, point)
        self.assertEqual(path.read_bytes(), outside)
        self.assertEqual(state_path.read_bytes(), state)


if __name__ == '__main__':
    unittest.main()
