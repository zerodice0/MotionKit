import errno
import os
import shutil
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from motionkit.curves import read_time
from motionkit.document import Document, MotionError
from motionkit.history import _install_new, create, edit, redo, undo
from tests.test_document import DONORS, PROJECT


_STILL = {'width': 640, 'height': 480, 'still': True, 'hasAudio': False}
_VIDEO = {'width': 1920, 'height': 1080, 'still': False, 'duration': 2.5, 'frameRate': 24, 'hasAudio': True}
_SOURCE = 'parameter[@id="1"]/parameter[@id="324"]/parameter[@id="300"]'


class MediaTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        temp = tempfile.TemporaryDirectory(dir=base, prefix='.motionkit-media-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'project.motn'
        self.media = self.root / 'Media'
        shutil.copyfile(PROJECT, self.path)
        self.enterContext(patch.dict(os.environ, MOTIONKIT_HOME=str(self.root / 'home')))
        self.probe = self.enterContext(patch('motionkit.media.probe', return_value=_STILL))

    def source(self, file='inputs/사진 1.jpg', data=b'still'):
        source = self.root / file
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(data)
        return str(source)

    def import_op(self, file=None, **extra):
        return {'op': 'import', 'parent': 'Main', 'file': file or self.source(), **extra}

    def test_import_creates_native_image_and_clip_with_relative_url(self):
        result, = edit(self.path, [self.import_op(self.source('inputs/사진 #%.jpg'), index=0)])['results']
        self.assertEqual(result, {'op': 'import', 'id': result['id'], 'file': 'Media/사진 #%.jpg',
                                  'width': 640, 'height': 480, 'still': True})
        self.assertEqual((self.root / result['file']).read_bytes(), b'still')
        root = ET.parse(self.path)
        layer = root.find('scene/layer')
        image = layer[0]
        self.assertEqual(image.get('name'), '사진 #%')
        self.assertEqual(image.get('id'), result['id'])
        self.assertEqual(read_time(image.find('timing').get('out')), 119 * Fraction(1001, 30000))
        footage = root.find('scene/footage')
        self.assertEqual(footage.get('name'), 'Media Layer')
        clip = footage.find('clip')
        self.assertTrue(all(int(e.get('id')) >= 10000 for e in (image, footage, clip)))
        self.assertEqual(clip.findtext('relativeURL'), 'Media/%EC%82%AC%EC%A7%84%20%23%25.jpg')
        self.assertEqual(clip.find('timing').get('out'), '0 120000 1 0')
        self.assertIsNone(clip.get('factoryID'))
        self.assertEqual(clip.find('parameter[@id="2"]/parameter[@id="107"]').get('value'), '30')
        self.assertEqual(clip.find('parameter[@id="2"]/parameter[@id="128"]').get('value'), '1')
        self.assertEqual(image.find(_SOURCE).get('value'), clip.get('id'))
        self.assertEqual(image.find('parameter[@id="2"]/parameter[@id="313"]').get('value'), '640')
        self.assertEqual(Document.load(self.path).tree()[1]['children'][0]['type'], 'image')

    def test_import_goes_in_front_and_its_name_means_the_layer(self):
        first, second, moved = edit(self.path, [
            self.import_op(name='back'), self.import_op(name='front'),
            {'op': 'set', 'node': 'front', 'param': 'position.x', 'value': 40}])['results']
        layer = ET.parse(self.path).find('scene/layer')
        self.assertEqual([layer[0].get('id'), layer[1].get('id')], [second['id'], first['id']])
        self.assertEqual(moved['id'], second['id'])
        document = Document.load(self.path)
        self.assertEqual(document.get('front', 'position.x')['value'], 40)

    def test_imported_clip_reference_blocks_delete_and_cross_document_copy(self):
        result, = edit(self.path, [self.import_op()])['results']
        image = result['id']
        clip = ET.parse(self.path).find('scene/footage/clip').get('id')
        duplicate, = edit(self.path, [{'op': 'duplicate', 'node': image, 'name': 'Duplicate'}])['results']
        self.assertNotEqual(duplicate['id'], image)
        dupe = ET.parse(self.path).find(f'.//scenenode[@id="{duplicate["id"]}"]')
        self.assertEqual(dupe.find(_SOURCE).get('value'), clip)
        other = self.root / 'other.motn'
        shutil.copyfile(PROJECT, other)
        with self.assertRaisesRegex(MotionError, 'outside its subtree'):
            edit(other, [{'op': 'copyFrom', 'source': str(self.path), 'node': image, 'parent': 'Main'}])
        with self.assertRaisesRegex(MotionError, 'referenced'):
            edit(self.path, [{'op': 'delete', 'node': clip}])
        edit(self.path, [{'op': 'delete', 'node': image}, {'op': 'delete', 'node': duplicate['id']}])
        self.assertIsNotNone(ET.parse(self.path).find('scene/footage/clip'))
        edit(self.path, [{'op': 'delete', 'node': clip}])

    def test_files_are_reused_or_suffixed_without_overwriting(self):
        inputs = [self.source('first/same.jpg', b'111'), self.source('second/same.jpg', b'111'),
                  self.source('third/same.jpg', b'222'), self.source('Media/nested/existing.jpg')]
        expected = ['Media/same.jpg', 'Media/same.jpg', 'Media/same 2.jpg', 'Media/nested/existing.jpg']
        ops = [self.import_op(source) for source in inputs]
        self.assertEqual([result['file'] for result in edit(self.path, ops, dry_run=True)['results']], expected)
        self.assertFalse((self.media / 'same.jpg').exists())
        unsupported = OSError(errno.ENOTSUP, 'No hard links')
        with patch('motionkit.history.os.link', side_effect=unsupported):
            result = edit(self.path, ops)
        self.assertEqual([row['file'] for row in result['results']], expected)
        self.assertEqual((self.media / 'same.jpg').read_bytes(), b'111')
        self.assertEqual((self.media / 'same 2.jpg').read_bytes(), b'222')
        self.assertFalse((self.media / 'existing.jpg').exists())

    def test_failed_dry_run_and_rejected_import_leave_document_and_media_unchanged(self):
        baseline = self.path.read_bytes()
        import_op = self.import_op()
        result = edit(self.path, [import_op], dry_run=True)
        self.assertEqual(result['results'][0]['file'], 'Media/사진 1.jpg')
        self.assertFalse((self.root / 'home').exists())
        self.assertFalse(self.media.exists())
        with self.assertRaisesRegex(MotionError, 'nonempty XML text'):
            edit(self.path, [import_op, {**import_op, 'name': 'Bad\0'}])
        self.assertFalse(self.media.exists())
        self.media.mkdir()
        existing = self.media / Path(import_op['file']).name
        existing.write_bytes(b'other')

        def reject():
            raise RuntimeError('Refused')

        with self.assertRaisesRegex(RuntimeError, 'Refused'):
            edit(self.path, [import_op], confirm=reject)
        self.assertEqual(list(self.media.iterdir()), [existing])
        with patch('motionkit.history._replace_document', side_effect=PermissionError('Refused')):
            with self.assertRaisesRegex(PermissionError, 'Refused'):
                edit(self.path, [import_op])
        self.assertEqual(list(self.media.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b'other')
        self.assertEqual(self.path.read_bytes(), baseline)

    def test_undo_retains_media_for_redo(self):
        baseline = self.path.read_bytes()
        result, = edit(self.path, [self.import_op()])['results']
        edited = self.path.read_bytes()
        undo(self.path)
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertTrue((self.root / result['file']).is_file())
        redo(self.path)
        self.assertEqual(self.path.read_bytes(), edited)

    def test_retime_uses_project_frame_rate_and_clamps_out_to_project(self):
        self.probe.return_value = _VIDEO
        self.path.write_bytes(self.path.read_bytes().replace(b'<frameRate>30</frameRate><NTSC>1</NTSC>',
                                                            b'<frameRate>25</frameRate><NTSC>0</NTSC>'))
        video = self.source('inputs/video.mp4')
        result, = edit(self.path, [self.import_op(video)])['results']
        self.assertEqual(result, {'op': 'import', 'id': result['id'], 'file': 'Media/video.mp4', 'width': 1920,
                                  'height': 1080, 'still': False, 'duration': 2.5, 'frameRate': 24,
                                  'audioIgnored': True})
        root = ET.parse(self.path)
        image = root.find(f'.//scenenode[@id="{result["id"]}"]')
        props = image.find('parameter[@id="1"]')
        keys = props.findall('parameter[@id="304"]/curve/keypoint')
        self.assertEqual([(k.get('interpolation'), read_time(k.findtext('time')), float(k.findtext('value')))
                          for k in keys], [('1', 0, 1), ('1', Fraction(5, 2), 63.5)])
        self.assertEqual(float(props.find('parameter[@id="320"]').get('value')), 62.5)
        self.assertEqual(read_time(image.find('timing').get('out')), Fraction(123, 50))
        clip = root.find('scene/footage/clip')
        self.assertEqual(read_time(clip.find('timing').get('out')), Fraction(5, 2))
        self.assertEqual(clip.find('parameter[@id="2"]/parameter[@id="107"]').get('value'), '24')
        shorter = edit(self.path, [{'op': 'project', 'durationFrames': 25}, self.import_op(video)])['results'][-1]
        image = ET.parse(self.path).find(f'.//scenenode[@id="{shorter["id"]}"]')
        self.assertEqual(read_time(image.find('timing').get('out')), Fraction(24, 25))

    def test_create_imports_with_or_without_existing_destination_media(self):
        command = self.import_op()
        for existing in (False, True):
            with self.subTest(existing_media=existing):
                folder = self.root / str(existing)
                folder.mkdir()
                if existing:
                    media = folder / 'Media'
                    media.mkdir()
                    (media / Path(command['file']).name).write_bytes(b'other')
                dest = folder / 'created.motn'
                result, = create(self.path, dest, [command])['results']
                self.assertEqual((folder / result['file']).read_bytes(), b'still')
                self.assertEqual(Path(result['file']).stem, '사진 1 2' if existing else '사진 1')
                self.assertTrue(dest.is_file())
                self.assertFalse(self.media.exists())

    def test_create_imports_into_shared_and_staged_template_media(self):
        source_dir = self.root / 'source'
        (source_dir / 'Media').mkdir(parents=True)
        source = source_dir / DONORS.name
        shutil.copyfile(DONORS, source)
        original = source_dir / 'Media/example.mov'
        original.write_bytes(b'original')
        command = self.import_op(parent='Box')
        dest_dir = self.root / 'other'
        dest_dir.mkdir()
        for folder in (source_dir, dest_dir):
            with self.subTest(folder=folder):
                dest = folder / 'created.moti'
                result, = create(source, dest, [command])['results']
                self.assertEqual((folder / result['file']).read_bytes(), b'still')
                self.assertEqual((folder / 'Media/example.mov').read_bytes(), b'original')
                self.assertEqual(len(ET.parse(dest).findall('scene/footage/clip')), 2)
        another = source_dir / 'rejected.moti'
        new = self.import_op(self.source('inputs/would-not-remain.jpg'), parent='Box')
        with self.assertRaisesRegex(MotionError, 'Unknown node'):
            create(source, another, [new, {'op': 'delete', 'node': 'unknown'}])
        self.assertFalse(another.exists())
        self.assertFalse((source_dir / 'Media/would-not-remain.jpg').exists())

    def test_failed_create_install_removes_new_files_and_directory(self):
        dest = self.root / 'created.motn'

        def install(stage, path):
            if path == dest:
                raise PermissionError('Document could not be installed')
            _install_new(stage, path)

        with patch('motionkit.history._install_new', side_effect=install), self.assertRaises(PermissionError):
            create(self.path, dest, [self.import_op()])
        self.assertFalse(dest.exists())
        self.assertFalse(self.media.exists())


if __name__ == '__main__':
    unittest.main()
