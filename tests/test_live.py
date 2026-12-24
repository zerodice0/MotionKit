import os
import shutil
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from motionkit import app, history, workflow


PROJECT = Path(__file__).with_name('fixtures') / 'project.motn'
TIMEOUT = 5


def rename(name):
    return [{'op': 'rename', 'node': 31, 'name': name}]


def background(call, *args, **kwargs):
    future = Future()

    def run():
        try:
            future.set_result(call(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)

    Thread(target=run, daemon=True).start()
    return future


class Reload:
    def __init__(self, error=None, blocked=False):
        self.error = error
        self.entered = Event()
        self.release = Event()
        if not blocked:
            self.release.set()

    def __call__(self, path):
        self.data = path.read_bytes()
        self.result = {'path': str(path), 'reloaded': True, 'playhead': '15'}
        self.entered.set()
        if not self.release.wait(TIMEOUT):
            raise TimeoutError('Test did not release Motion')
        if self.error is not None:
            raise self.error
        return self.result


class LiveTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        temp = tempfile.TemporaryDirectory(dir=base, prefix='.motionkit-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, MOTIONKIT_HOME=str(self.root / 'home'))
        env.start()
        self.addCleanup(env.stop)
        self.path = self.copy('project.motn')
        self.planned = {}
        self.state = self.mock('document_state', return_value={'open': True, 'edited': False})
        self.reload = self.mock('reload', side_effect=lambda path: next(self.planned[path])(path))
        self.dialog = self.mock('dialog')
        self.save = self.mock('save')
        self.addCleanup(self.drain)

    def mock(self, name, **options):
        patched = patch.object(app, name, **options)
        mock = patched.start()
        self.addCleanup(patched.stop)
        return mock

    def copy(self, name):
        path = self.root / name
        shutil.copyfile(PROJECT, path)
        return path

    def plan(self, *reloads, path=None):
        self.planned[path or self.path] = iter(reloads)
        for reload in reloads:
            self.addCleanup(reload.release.set)

    def drain(self):
        for path in self.planned:
            try:
                self.flush(path)
            except app.AppError:
                pass

    def flush(self, path=None):
        return background(workflow.flush, path).result(TIMEOUT)

    def edit(self, name, **options):
        return workflow.edit(self.path, rename(name), **options)

    def arrived(self, reload):
        self.assertTrue(reload.entered.wait(TIMEOUT), 'Motion did not start reloading')

    def test_unsaved_changes_refuse_an_edit_and_leave_file_history_and_document_as_they_were(self):
        self.plan(Reload())
        baseline = self.path.read_bytes()
        self.state.return_value = {'open': True, 'edited': True}
        for call in (lambda: self.edit('Refused'), lambda: self.edit('Title')):
            with self.assertRaises(app.AppError) as caught:
                call()
            self.assertEqual(caught.exception.code, 'unsaved_changes')
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertEqual(history.history(self.path)['undoDepth'], 0)
        self.reload.assert_not_called()
        self.state.return_value = {'open': True, 'edited': False}
        self.edit('Works')
        self.assertEqual(self.path.read_bytes(), baseline.replace(b'name="Title" id="31"', b'name="Works" id="31"'))
        self.flush()

    def test_closed_document_is_only_changed_on_disk(self):
        self.plan()
        self.state.return_value = {'open': False, 'edited': False}
        self.assertNotIn('live', self.edit('On disk'))
        self.assertNotIn('live', workflow.undo(self.path))
        self.reload.assert_not_called()

    def test_background_loading_does_not_block_an_edit_waiting_for_motion(self):
        self.plan(Reload())
        asked, answer = Event(), Event()

        def state(path):
            asked.set()
            answer.wait(TIMEOUT)
            return {'open': True, 'edited': False}

        self.state.side_effect = state
        result = background(self.edit, 'Edited')
        self.assertTrue(asked.wait(TIMEOUT))
        for _ in range(20):
            workflow.prepare(self.path)
        answer.set()
        self.assertEqual(result.result(TIMEOUT)['live'], {'pending': True})
        self.flush()

    def test_blocked_reload_coalesces_twenty_edits(self):
        first, final = Reload(blocked=True), Reload()
        self.plan(first, final)
        self.assertEqual(self.edit('First')['live'], {'pending': True})
        self.arrived(first)
        workflow.raise_live_error(self.path)
        for i in range(20):
            self.assertEqual(self.edit(f'Queued {i}')['live'], {'pending': True})
        data = self.path.read_bytes()
        self.assertNotEqual(first.data, data)
        self.reload.assert_called_once_with(self.path)
        self.state.assert_called_once_with(self.path)
        first.release.set()
        self.flush()
        self.assertEqual(self.reload.call_count, 2)
        self.assertEqual(final.data, data)

    def test_rejection_restores_last_successful_reload_and_is_reported_once(self):
        accepted = Reload(blocked=True)
        rejected = Reload(app.AppError('reload_failed', 'Bad layer'), blocked=True)
        recovered, next_edit = Reload(blocked=True), Reload()
        self.plan(accepted, rejected, recovered, next_edit)
        self.edit('Accepted')
        self.arrived(accepted)
        self.edit('Rejected')
        accepted.release.set()
        self.arrived(rejected)
        self.edit('Queued')
        rejected.release.set()
        self.arrived(recovered)
        self.dialog.assert_called_once_with('default')
        self.assertEqual(recovered.data, accepted.data)
        attempt = background(self.edit, 'Must not write')
        recovered.release.set()
        with self.assertRaisesRegex(app.AppError, 'Rolled back 2 edits.*Bad layer') as caught:
            attempt.result(TIMEOUT)
        self.assertEqual(caught.exception.code, 'rejected_by_motion')
        self.assertEqual(self.path.read_bytes(), accepted.data)
        self.assertEqual(history.history(self.path)['undoDepth'], 1)
        self.assertEqual(background(self.edit, 'Works now', wait=True).result(TIMEOUT)['live'], next_edit.result)

    def test_unsaved_changes_roll_back_without_touching_motion(self):
        baseline = self.path.read_bytes()
        reload = Reload(app.AppError('unsaved_changes', 'Edited in Motion'), blocked=True)
        self.plan(reload)
        self.edit('Pending')
        self.arrived(reload)
        self.edit('Another')
        reload.release.set()
        with self.assertRaisesRegex(app.AppError, 'Rolled back 2 edits.*Edited in Motion') as caught:
            self.flush(self.path)
        self.assertEqual(caught.exception.code, 'unsaved_changes')
        self.assertEqual(self.path.read_bytes(), baseline)
        self.reload.assert_called_once_with(self.path)
        self.dialog.assert_not_called()
        self.save.assert_not_called()
        workflow.raise_live_error(self.path)

    def test_closing_document_leaves_pending_edits_in_file(self):
        reload = Reload(app.AppError('not_open', 'Closed'), blocked=True)
        self.plan(reload)
        self.edit('Pending')
        self.arrived(reload)
        self.edit('Another')
        data = self.path.read_bytes()
        reload.release.set()
        self.flush(self.path)
        self.assertEqual(self.path.read_bytes(), data)
        self.reload.assert_called_once_with(self.path)
        self.dialog.assert_not_called()
        self.state.return_value = {'open': False, 'edited': False}
        self.assertNotIn('live', background(self.edit, 'Closed', wait=True).result(TIMEOUT))

    def test_wait_returns_reload_value_and_raises_reload_error(self):
        accepted = Reload(blocked=True)
        blocked = Reload(app.AppError('dialog_open', 'Existing dialog'))
        self.plan(accepted, blocked)
        work = background(self.edit, 'Wait for Motion', wait=True)
        self.arrived(accepted)
        self.assertFalse(work.done())
        accepted.release.set()
        self.assertEqual(work.result(TIMEOUT)['live'], accepted.result)
        with self.assertRaisesRegex(app.AppError, 'saved in the file.*Existing dialog') as caught:
            background(self.edit, 'Saved despite dialog', wait=True).result(TIMEOUT)
        self.assertEqual(caught.exception.code, 'dialog_open')
        self.assertEqual(self.path.read_bytes(), blocked.data)
        workflow.raise_live_error(self.path)

    def test_undo_and_redo_roll_back_together(self):
        history.edit(self.path, rename('Earlier'))
        history.edit(self.path, rename('Latest'))
        baseline = self.path.read_bytes()
        reload = Reload(app.AppError('unsaved_changes', 'Edited in Motion'), blocked=True)
        self.plan(reload)
        self.assertEqual(workflow.undo(self.path)['live'], {'pending': True})
        self.arrived(reload)
        self.assertEqual(workflow.redo(self.path)['live'], {'pending': True})
        self.assertEqual(workflow.undo(self.path)['live'], {'pending': True})
        self.assertNotEqual(self.path.read_bytes(), baseline)
        reload.release.set()
        with self.assertRaisesRegex(app.AppError, 'Rolled back 3 edits'):
            self.flush(self.path)
        self.assertEqual(self.path.read_bytes(), baseline)
        state = history.history(self.path)
        self.assertEqual((state['undoDepth'], state['redoDepth']), (2, 0))

    def test_new_edit_after_undo_does_not_erase_accepted_version(self):
        history.edit(self.path, rename('Earlier'))
        history.edit(self.path, rename('Accepted'))
        baseline = self.path.read_bytes()
        reload = Reload(app.AppError('unsaved_changes', 'Edited in Motion'), blocked=True)
        self.plan(reload)
        workflow.undo(self.path)
        self.arrived(reload)
        self.edit('New branch')
        reload.release.set()
        with self.assertRaisesRegex(app.AppError, 'Rolled back 2 edits'):
            self.flush(self.path)
        self.assertEqual(self.path.read_bytes(), baseline)
        state = history.history(self.path)
        self.assertEqual((state['undoDepth'], state['redoDepth']), (2, 0))

    def test_rollback_outlasts_undo_limit(self):
        baseline = self.path.read_bytes()
        reload = Reload(app.AppError('unsaved_changes', 'Edited in Motion'), blocked=True)
        self.plan(reload)
        self.edit('First')
        self.arrived(reload)
        for i in range(50):
            self.edit(f'Queued {i}')
        self.assertEqual(history.history(self.path)['undoDepth'], 50)
        reload.release.set()
        with self.assertRaisesRegex(app.AppError, 'Rolled back 51 edits'):
            self.flush(self.path)
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertEqual(history.history(self.path)['undoDepth'], 0)

    def test_rejected_no_op_does_not_undo_previous_edit(self):
        history.edit(self.path, rename('Accepted'))
        baseline = self.path.read_bytes()
        reload = Reload(app.AppError('unsaved_changes', 'Edited in Motion'), blocked=True)
        self.plan(reload)
        work = background(self.edit, 'Accepted', wait=True)
        self.arrived(reload)
        self.assertEqual(reload.data, baseline)
        reload.release.set()
        with self.assertRaisesRegex(app.AppError, 'Rolled back 1 edit'):
            work.result(TIMEOUT)
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertEqual(history.history(self.path)['undoDepth'], 1)

    def test_rollback_failure_does_not_overwrite_an_outside_change(self):
        reload = Reload(app.AppError('unsaved_changes', 'Edited in Motion'), blocked=True)
        self.plan(reload)
        self.edit('Pending')
        self.arrived(reload)
        data = self.path.read_bytes().replace(b'"Pending"', b'"External"')
        self.assertNotEqual(data, reload.data)
        self.path.write_bytes(data)
        reload.release.set()
        with self.assertRaisesRegex(app.AppError, 'Could not roll back 1 edit.*Motion does not show') as caught:
            self.flush(self.path)
        self.assertEqual(caught.exception.code, 'reload_failed')
        self.assertEqual(self.path.read_bytes(), data)
        self.reload.assert_called_once_with(self.path)
        self.dialog.assert_not_called()

    def test_documents_do_not_block_each_other(self):
        other = self.copy('other.motn')
        first, second = Reload(blocked=True), Reload()
        self.plan(first)
        self.plan(second, path=other)
        self.edit('Pending')
        self.arrived(first)
        work = background(workflow.edit, other, rename('Independent'), wait=True)
        self.assertEqual(work.result(TIMEOUT)['live'], second.result)
        self.flush(other)
        first.release.set()
        self.flush()

    def test_save_first_flushes_pending_reload_before_checking_document(self):
        first, second = Reload(blocked=True), Reload()
        self.plan(first, second)
        self.edit('Pending')
        self.arrived(first)
        self.state.return_value = {'open': True, 'edited': True}
        work = background(self.edit, 'After save', save_first=True, wait=True)
        first.release.set()
        self.assertEqual(work.result(TIMEOUT)['live'], second.result)
        self.assertEqual(self.state.call_count, 2)
        self.save.assert_called_once_with(self.path)
