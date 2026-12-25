import os
import shutil
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from motionkit import app, workflow
from motionkit.__main__ import _parser, run
from motionkit.document import Document, MotionError


PROJECT = Path(__file__).with_name('fixtures') / 'project.motn'
MOVIE_DESTINATION = 'Export Movie (default)'


class ExportTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base))).resolve()
        self.target = self.root / 'Title.motn'
        self.other = self.root / 'Scene.motn'
        self.target.touch()
        self.other.touch()
        self.output = self.root / 'render.mov'
        self.documents = [
            {'path': str(self.target), 'title': 'Title', 'main': True, 'edited': False},
            {'path': str(self.other), 'title': 'Scene', 'main': False, 'edited': False},
        ]
        self.running = True
        self.dialog = None
        self.render_name = None
        self.crashes = 0
        self.crash_on_share_action = False
        self.transcoding = 0
        self.menu_error = None
        self.events = []
        self.enterContext(patch.object(app, 'call', side_effect=self.motion))
        self.enterContext(patch.object(app, '_share_folder', return_value=self.root))
        self.enterContext(patch.object(app, '_is_writing', return_value=False))
        self.enterContext(patch.object(app, '_translations', return_value=()))
        self.enterContext(patch.object(app, 'open_document', side_effect=self.reopen))
        self.sleep = self.enterContext(patch.object(app.time, 'sleep'))

    def reopen(self, path):
        self.events.append(('open', path))
        self.running = True

    def motion(self, command, **options):
        if command == 'status':
            state = {'running': self.running}
            if self.running:
                state.update(documents=self.documents, dialogs=[{'kind': self.dialog}] if self.dialog else [])
            return state
        if command == 'transcoding':
            self.transcoding -= 1
            return {'transcoding': self.transcoding >= 0}
        if command == 'menuPress':
            self.assertLess(self.transcoding, 0, 'Motion crashes if the previous transcoder quits now')
            self.events.append(('share', options['document']))
            if self.menu_error is not None:
                raise self.menu_error
            if self.crashes:
                self.crashes -= 1
                self.running = False
            else:
                self.dialog = 'window'
        elif command == 'shareAction' and self.dialog == 'window':
            self.events.append(('action', options['titles'][0]))
            if self.crash_on_share_action:
                self.crash_on_share_action = False
                self.running = False
                self.dialog = None
                raise app.AppError('no_field', 'The export window has no action to choose')
        elif command == 'dialogPress' and options['button'] == 'default':
            if self.dialog == 'window':
                self.dialog = 'sheet'
            elif self.dialog == 'sheet':
                self.dialog = None
                (self.root / f'{self.render_name}.mov').write_bytes(b'movie')
            else:
                self.fail('No share dialog to confirm')
        elif command == 'dialogSet' and self.dialog == 'sheet':
            self.render_name = options['value']
        else:
            self.fail(f'Unexpected Motion command: {command}, {options}')
        return {}

    def test_crash_reopens_documents_target_last_and_retries_once(self):
        self.crashes = 1
        result = app.export(self.output, destination=MOVIE_DESTINATION, save_only=True)
        self.assertEqual(self.output.read_bytes(), b'movie')
        self.assertTrue(result['motionRestarted'])
        self.assertEqual(self.events, [
            ('share', None), ('open', str(self.other)), ('open', str(self.target)),
            ('share', str(self.target)), ('action', 'Save only'),
        ])

    def test_disappearing_share_control_recovers_when_motion_has_quit(self):
        self.crash_on_share_action = True
        result = app.export(self.output, self.target, MOVIE_DESTINATION, save_only=True)
        self.assertEqual(self.output.read_bytes(), b'movie')
        self.assertTrue(result['motionRestarted'])
        self.assertEqual(self.events, [
            ('share', str(self.target)), ('action', 'Save only'),
            ('open', str(self.other)), ('open', str(self.target)),
            ('share', str(self.target)), ('action', 'Save only'),
        ])

    def test_unsaved_changes_in_another_document_prevent_recovery(self):
        self.crashes = 1
        self.documents[1]['edited'] = True
        with self.assertRaisesRegex(app.AppError, 'unsaved changes.*Scene') as caught:
            app.export(self.output, self.target, MOVIE_DESTINATION)
        self.assertEqual(caught.exception.code, 'motion_quit')
        self.assertEqual(self.events, [('share', str(self.target))])

    def test_missing_target_path_prevents_recovery(self):
        self.crashes = 1
        del self.documents[0]['path']
        with self.assertRaises(app.AppError) as caught:
            app.export(self.output, destination=MOVIE_DESTINATION)
        self.assertEqual(caught.exception.code, 'motion_quit')
        self.assertEqual(self.events, [('share', None)])

    def test_second_crash_ends_export(self):
        self.crashes = 2
        with self.assertRaisesRegex(app.AppError, 'quit twice') as caught:
            app.export(self.output, self.target, MOVIE_DESTINATION)
        self.assertEqual(caught.exception.code, 'motion_quit')
        self.assertEqual(self.events, [
            ('share', str(self.target)), ('open', str(self.other)), ('open', str(self.target)),
            ('share', str(self.target)),
        ])
        self.assertFalse(self.output.exists())

    def test_non_crash_error_passes_through_without_retry_or_delay(self):
        self.menu_error = app.AppError('ax_error', 'Motion refused the menu action')
        with self.assertRaises(app.AppError) as caught:
            app.export(self.output, self.target, MOVIE_DESTINATION)
        self.assertIs(caught.exception, self.menu_error)
        self.assertEqual(self.events, [('share', str(self.target))])
        self.sleep.assert_not_called()

    def test_waits_until_the_previous_transcoder_has_quit(self):
        self.transcoding = 3
        app.export(self.output, self.target, MOVIE_DESTINATION)
        self.assertEqual(self.events, [('share', str(self.target))])

    def test_previous_export_that_never_ends_is_reported(self):
        self.transcoding = 10 ** 9
        with self.assertRaises(app.AppError) as caught:
            app.export(self.output, self.target, MOVIE_DESTINATION, timeout=0)
        self.assertEqual(caught.exception.code, 'export_busy')
        self.assertEqual(self.events, [])

    def test_render_preserves_share_action_by_default(self):
        result = app.export(self.output, self.target, MOVIE_DESTINATION)
        self.assertNotIn('motionRestarted', result)
        self.assertEqual(self.events, [('share', str(self.target))])
        self.assertEqual(self.output.read_bytes(), b'movie')


class AppTests(unittest.TestCase):
    def test_matches_localized_movie_destination_with_default_suffix(self):
        with (patch.object(app, 'destinations', return_value=['동영상 내보내기 사본', '동영상 내보내기(기본)']),
              patch.object(app, '_translations', return_value=('동영상 내보내기',))):
            self.assertEqual(app.movie_destination(), '동영상 내보내기(기본)')

    def test_missing_movie_destination_suggests_available_names(self):
        with (patch.object(app, 'destinations', return_value=['Export Movie Copy', 'Save Current Frame']),
              patch.object(app, '_translations', return_value=())):
            with self.assertRaisesRegex(app.AppError, 'Save Current Frame') as caught:
                app.movie_destination()
        self.assertEqual(caught.exception.code, 'no_movie_destination')

    def test_file_is_ready_to_move_when_only_readers_hold_it(self):
        with patch.object(app.subprocess, 'run', return_value=CompletedProcess([], 0, 'p42\nf9\nar\n', '')):
            self.assertFalse(app._is_writing(PROJECT))
        for access in ('w', 'u'):
            with self.subTest(access=access):
                opened = f'p42\nf9\nar\np55\nf10\na{access}\n'
                with patch.object(app.subprocess, 'run', return_value=CompletedProcess([], 0, opened, '')):
                    self.assertTrue(app._is_writing(PROJECT))

    def test_screenshot_reports_denied_screen_recording(self):
        with (patch.object(app, 'call', return_value={'canCapture': False}),
              patch.object(app.subprocess, 'run') as capture):
            with self.assertRaises(app.AppError) as caught:
                app.screenshot('screenshot.png')
        self.assertEqual(caught.exception.code, 'screen_recording_denied')
        capture.assert_not_called()


class PreviewTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base))).resolve()
        self.project = self.root / PROJECT.name
        shutil.copyfile(PROJECT, self.project)
        self.output = self.root / 'preview.png'
        self.open = self.enterContext(patch.object(app, 'open_document'))
        self.destination = self.enterContext(patch.object(app, 'movie_destination', return_value=MOVIE_DESTINATION))
        self.export = self.enterContext(patch.object(app, 'export', side_effect=self.render))
        self.call = self.enterContext(patch.object(app, 'call', side_effect=self.sheet))

    def render(self, output, path, destination, **options):
        movie = output.with_suffix('.mov')
        movie.write_bytes(b'movie')
        return {'path': str(movie)}

    def sheet(self, command, *, path, output, **options):
        self.assertEqual(command, 'sheet')
        self.assertEqual(Path(path).read_bytes(), b'movie')
        Path(output).write_bytes(b'preview')

    def test_default_samples_cover_the_project_in_one_save_only_render(self):
        result = workflow.preview(self.project, self.output)
        self.assertEqual(self.output.read_bytes(), b'preview')
        self.assertEqual(len(result['times']), 9)
        self.assertEqual(result['times'], sorted(set(result['times'])))
        self.assertEqual(result['times'][0], 0)
        self.assertAlmostEqual(result['times'][-1], 119 * 1001 / 30_000, places=3)
        self.export.assert_called_once()
        self.assertIs(self.export.call_args.kwargs['save_only'], True)
        self.call.assert_called_once()
        self.assertEqual(set(self.root.iterdir()), {self.project, self.output})

    def test_short_project_shows_each_frame_only_once(self):
        project = Document.load(self.project)
        project.apply([{'op': 'project', 'durationFrames': 3}])
        self.project.write_bytes(project.to_bytes())
        result = workflow.preview(self.project, self.output)
        self.assertEqual(result['times'], [0, 0.033, 0.067])

    def test_cli_samples_the_containing_frame_including_last_frame(self):
        args = _parser().parse_args(['preview', str(self.project), str(self.output), '--times', '0.032,4.0039',
                                     '--width', '800', '--destination', 'Custom movie'])
        run(args)
        cells = self.call.call_args.kwargs['cells']
        sample_frames = [int(cell['time'] * 30_000 / 1001) for cell in cells]
        self.assertEqual(sample_frames, [0, 119])
        self.assertEqual(self.call.call_args.kwargs['width'], 800)
        self.assertEqual(self.export.call_args.args[2], 'Custom movie')
        self.destination.assert_not_called()

    def test_out_of_range_times_fail_before_opening_or_exporting(self):
        for time in (-1, 4.004, 10, float('inf')):
            with self.subTest(time=time), self.assertRaises(MotionError):
                workflow.preview(self.project, self.output, [time])
        self.open.assert_not_called()
        self.export.assert_not_called()
        self.assertEqual(set(self.root.iterdir()), {self.project})

    def test_failed_sheet_removes_movie_and_partial_png_without_replacing_output(self):
        self.output.write_bytes(b'previous preview')

        def fail(*args, **options):
            self.sheet(*args, **options)
            raise app.AppError('failed', 'Could not finish the PNG')

        self.call.side_effect = fail
        with self.assertRaisesRegex(app.AppError, 'Could not finish the PNG'):
            workflow.preview(self.project, self.output)
        self.assertEqual(self.output.read_bytes(), b'previous preview')
        self.assertEqual(set(self.root.iterdir()), {self.project, self.output})
