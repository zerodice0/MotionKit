import errno
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from motionkit.document import Document, MotionError
from motionkit.donors import find_donors
from motionkit.history import create, edit, history, redo, undo


FIXTURES = Path(__file__).with_name('fixtures')
PROJECT = FIXTURES / 'project.motn'
DONORS = FIXTURES / 'donors.moti'


def op(action, **kwargs):
    return {'op': action, **kwargs}


def xml(doc):
    return ET.fromstring(doc.to_bytes())


def elem(doc, ident):
    return xml(doc).find(f'.//scene//*[@id="{ident}"]')


class DocumentTests(unittest.TestCase):
    def setUp(self):
        self.doc = Document.load(PROJECT)

    def test_queries_and_lossless_tokens(self):
        doc = self.doc
        self.assertEqual(doc.to_bytes(), PROJECT.read_bytes())
        self.assertEqual(doc.info()['frameDuration'], {'value': 1001, 'timescale': 30000})
        self.assertAlmostEqual(doc.info()['frameRate'], 30000 / 1001)
        self.assertEqual(doc.info()['nodeCount'], 7)
        self.assertEqual(doc.info()['kind'], 'project')
        roots = doc.tree(1)
        self.assertEqual([row['type'] for row in roots], ['project', 'layer'])
        self.assertNotIn('children', roots[1])
        self.assertEqual(doc.tree()[1]['children'][0]['text'], 'A😀Z')
        self.assertEqual(doc.get('Main/Title', './1/200/202'), {'explicit': True, 'value': .75})
        self.assertEqual(doc.get(31, 'Properties/Transform/Scale/Z'), {'explicit': False, 'value': 1})
        self.assertIn('1/100/101', [r['ids'] for r in doc.params('31', 'Properties/Transform')])
        with self.assertRaisesRegex(MotionError, '31, 40'):
            doc.get('Title', 'opacity')
        doc.apply([op('rename', node='Main/Title', name='New "One" & Two')])
        data = doc.to_bytes()
        old = PROJECT.read_bytes()
        self.assertEqual(data, old.replace(b'name="Title" id="31"', b'name="New &quot;One&quot; &amp; Two" id="31"'))
        json.dumps(doc.tree())

    def test_set_omitted_channels_native_order_and_units(self):
        doc = self.doc
        doc.apply([op('set', node=31, param='position', value=[11, -25, 4]),
                   op('set', node=31, param='anchor.x', value=10),
                   op('set', node=31, param='scale', value=[.5, 1.25]),
                   op('set', node=31, param='rotation', value=90),
                   op('set', node=31, param='opacity', value=.3),
                   op('set', node=31, param='blendMode', value=2),
                   op('set', node=31, param='crop.bottom', value=3),
                   op('set', node=31, param='Properties/Drop Shadow/Distance', value=4),
                   op('set', node=31, param='1/207/4/2', value=80)])
        self.assertEqual(doc.get(31, 'position')['value'], [11, -25, 4])
        self.assertEqual(doc.get(31, 'scale')['value'], [.5, 1.25, 1])
        self.assertEqual(doc.get(31, 'rotation')['value'], 90)
        self.assertAlmostEqual(doc.get(31, './1/100/109/3')['value'], 1.5707963268)
        self.assertEqual(doc.get(31, 'crop.bottom')['value'], 3)
        self.assertEqual(doc.get(31, 'blendMode')['value'], 2)
        props = elem(doc, 31).find('parameter[@id="1"]')
        self.assertEqual([p.get('id') for p in props], ['100', '200', '208', '207', '216'])
        self.assertEqual([p.get('id') for p in props[0]], ['101', '109', '105', '107'])
        self.assertEqual(props[0][0][2].get('default'), '0')

    def test_curve_merge_preserves_unknown_interpolation_and_exact_times(self):
        doc = self.doc
        doc.apply([op('keyframes', node=31, param='position.x', keys=[
            {'frame': 30, 'value': 12, 'interp': 16}, {'time': '1/7', 'value': 4, 'interp': 'constant'},
            {'frame': 45, 'value': 20, 'interp': 'linear'}])])
        doc.apply([op('keyframes', node=31, param='position.x', replace=False,
                      keys=[{'time': '2/7', 'value': 8, 'interp': 'bezier'}])])
        points = doc.get(31, 'position.x')['keyframes']
        self.assertEqual([p['interp'] for p in points], ['constant', 'bezier', 16, 'linear'])
        self.assertEqual([p['value'] for p in points], [4, 8, 12, 20])
        self.assertEqual(points[2]['frame'], 30)
        curve = elem(doc, 31).find('.//parameter[@id="101"]/parameter[@id="1"]/curve')
        self.assertEqual(curve.findtext('numberOfKeypoints'), '4')
        self.assertEqual([k.findtext('time') for k in curve.findall('keypoint')],
                         ['1 7 1 0', '2 7 1 0', '1001 1000 1 0', '3003 2000 1 0'])
        self.assertIsNone(curve.findall('keypoint')[1].get('interpolation'))
        self.assertAlmostEqual(float(curve.findall('keypoint')[1].findtext('inputTangentTime')), -1 / 21)
        self.assertIsNone(elem(doc, 31).find('.//parameter[@id="101"]/parameter[@id="1"]').get('value'))
        doc.apply([op('clearKeyframes', node=31, param='position.x', value=9)])
        self.assertEqual(doc.get(31, 'position.x'), {'explicit': True, 'value': 9})

    def test_eases_shape_the_way_to_the_next_key(self):
        doc = self.doc

        def tangents(axis='1'):
            keys = elem(doc, 31).findall(f'.//parameter[@id="101"]/parameter[@id="{axis}"]/curve/keypoint')
            return [[float(k.findtext(side + 'Tangent' + part, '0')) for side in ('input', 'output')
                     for part in ('Time', 'Value')] for k in keys]

        doc.apply([op('keyframes', node=31, param='position', keys=[
            {'time': 0, 'value': [0, 100], 'interp': [.1, .8, .3, 1.2]}, {'time': 2, 'value': [10, 0], 'interp': 'linear'}])])
        for axis, change in (('1', 10), ('2', -100)):
            start, end = tangents(axis)
            for actual, expected in zip(start[2:] + end[:2], (.2, .8 * change, -1.4, .2 * change)):
                self.assertAlmostEqual(actual, expected)
        # Only the arrival at an existing key changes; its value and what follows it stay.
        doc.apply([op('keyframes', node=31, param='position.x', replace=False,
                      keys=[{'time': 1, 'value': 4, 'interp': 'easeOut'}])])
        self.assertEqual([(k['value'], k['interp']) for k in doc.get(31, 'position.x')['keyframes']],
                         [(0, 'bezier'), (4, 'bezier'), (10, 'linear')])
        self.assertAlmostEqual(tangents()[2][0], -.55)
        self.assertAlmostEqual(tangents()[2][1], 0)
        for interp in ('bounce', [.1, .2, .3], [-.1, 0, 1, 1], [0, 0, 1.1, 1], [0, 'a', 1, 1]):
            with self.subTest(interp=interp), self.assertRaisesRegex(MotionError, 'interp'):
                doc.apply([op('keyframes', node=31, param='position.x',
                              keys=[{'time': 0, 'value': 0, 'interp': interp}, {'time': 1, 'value': 1}])])

    def test_motion_blur_is_stored_for_exports_and_the_canvas(self):
        doc = self.doc
        for blur, stored in (({'samples': 16, 'shutterAngle': 180}, ('16', '0.5', '0', '1')),
                             (False, ('16', '0.5', '1', '0')), (True, ('16', '0.5', '0', '1'))):
            doc.apply([op('project', motionBlur=blur)])
            root = xml(doc)
            self.assertEqual((root.findtext('scene/sceneSettings/motionBlurSamples'),
                              root.findtext('scene/sceneSettings/motionBlurDuration'),
                              root.findtext('scene/exportSettings/motionBlurMode'),
                              root.findtext('viewer[@subview="0"]/showMotionBlur')), stored)
            self.assertEqual((len(root.findall('viewer')), len(root.findall('scene/exportSettings'))), (1, 1))
        for blur in (1, {'samples': 0}, {'shutterAngle': 361}, {'angle': 180}):
            with self.subTest(blur=blur), self.assertRaises(MotionError):
                doc.apply([op('project', motionBlur=blur)])

    def test_vector_animation_and_restore_static_value(self):
        doc = self.doc
        doc.apply([op('set', node=31, param='position', value=[7, 8, 9]),
                   op('keyframes', node=31, param='position', keys=[
                       {'frame': 1, 'value': [1, 2, 3]}, {'frame': 15, 'value': [4, 5, 6]}])])
        self.assertEqual([p['value'] for p in doc.get(31, 'position')['keyframes']], [[1, 2, 3], [4, 5, 6]])
        doc.apply([op('clearKeyframes', node=31, param='position')])
        self.assertEqual(doc.get(31, 'position')['value'], [7, 8, 9])
        doc.apply([op('keyframes', node=31, param='position.x', keys=[{'frame': 0, 'value': 1}]),
                   op('keyframes', node=31, param='position.y', keys=[{'frame': 2, 'value': 2}])])
        self.assertEqual([point['value'] for point in doc.get(31, 'position')['keyframes']],
                         [[1, None, 9], [None, 2, 9]])

    def test_text_updates_utf16_runs_and_keeps_other_style(self):
        doc = self.doc
        doc.apply([op('text', node=31, text='A🤖🚀\rNewZ'),
                   op('style', node=31, run=0, font='Menlo', size=64, color=[.25, .5, .75, .8])])
        self.assertIn('🤖🚀&#13;New'.encode(), doc.to_bytes())
        self.assertEqual(doc.tree()[1]['children'][0]['text'], 'A🤖🚀\rNewZ')
        node = elem(doc, 31)
        self.assertEqual(node.findtext('.//parameter[@id="369"]/text'), 'A🤖🚀\rNewZ')
        self.assertEqual([(r.get('style'), r.get('offset'), r.get('length')) for r in node.findall('styleRun')],
                         [('32', '0', '9'), ('34', '9', '1')])
        self.assertEqual([r.get('id') for r in node.findall('paragraphStyle')],
                         [p.get('id') for p in node.findall('.//parameter[@id="354"]/parameter')])
        self.assertEqual(len(node.findall('paragraphStyle')), 2)
        style = node.find('style[@id="32"]')
        self.assertEqual(style.findtext('parameter[@id="83"]/font'), 'Menlo')
        self.assertEqual(style.find('parameter[@id="3"]').get('value'), '64')
        rgb = style.find('parameter[@id="14"]/parameter[@id="16"]')
        self.assertEqual([float(c.get('value')) for c in rgb], [.25, .5, .75])
        self.assertAlmostEqual(float(style.find('parameter[@id="14"]/parameter[@id="19"]').get('value')), .8)
        self.assertEqual(node.find('style[@id="34"]/parameter[@id="3"]').get('value'), '16')
        doc.apply([op('text', node=31, text='')])
        self.assertEqual(elem(doc, 31).find('styleRun').get('length'), '0')

    def test_text_repairs_a_stale_terminal_style_run(self):
        native = PROJECT.read_bytes().replace(b'offset="3" length="1"', b'offset="3" length="9"')
        doc = Document._read(native, PROJECT)
        doc.apply([op('text', node=31, text='A😀Z😀')])
        last = elem(doc, 31).findall('styleRun')[-1]
        self.assertEqual((last.get('offset'), last.get('length')), ('3', '3'))

    def test_enable_and_timing_preserve_native_order(self):
        doc = self.doc
        doc.apply([op('enable', node=30, enabled=False),
                   op('timing', node=31, inFrame=3, out='37/9', offset={'value': 1, 'timescale': 11})])
        layer = elem(doc, 30)
        self.assertEqual([e.tag for e in layer][-2:], ['baseFlags', 'enabled'])
        self.assertFalse(doc.tree()[1]['enabled'])
        timing = elem(doc, 31).find('timing')
        self.assertEqual(timing.attrib, {'in': '1001 10000 1 0', 'out': '37 9 1 0', 'offset': '1 11 1 0'})
        doc.apply([op('enable', node=30, enabled=True)])
        self.assertIsNone(elem(doc, 30).find('enabled'))

    def test_project_resize_keeps_partial_timing(self):
        doc = self.doc
        doc.apply([op('timing', node=31, outFrame=12),
                   op('project', width=1350, height=1080, durationFrames=60, background=[.1, .2, .3])])
        self.assertEqual((doc.info()['width'], doc.info()['durationFrames']), (1350, 60))
        self.assertEqual(xml(doc).find('scene/timeRange').get('duration'), '1001 500 1 0')
        self.assertEqual(xml(doc).findtext('scene/currentFrame'), '59059 30000 1 0')
        self.assertEqual(elem(doc, 30).find('timing').get('out'), '59059 30000 1 0')
        self.assertEqual(elem(doc, 31).find('timing').get('out'), '1001 2500 1 0')
        self.assertEqual(float(xml(doc).find('scene/sceneSettings/backgroundColor').get('green')), .2)

    def test_publish_and_unpublish_by_canonical_channel(self):
        doc = self.doc
        doc.apply([op('publish', node=31, param='position.y', name='Vertical Offset'),
                   op('publish', node=31, param='1/200/202', name='Visibility')])
        self.assertEqual(doc.info()['published'], [
            {'object': '31', 'channel': './1/200/202', 'name': 'Visibility'},
            {'object': '31', 'channel': './1/100/101/2', 'name': 'Vertical Offset'}])
        doc.apply([op('unpublish', node=31, param='Properties/Transform/Position/Y')])
        self.assertEqual([p['name'] for p in doc.info()['published']], ['Visibility'])

    def test_duplicate_remaps_internal_link_text_style_and_paragraphs(self):
        doc = self.doc
        dupe, = doc.apply([op('duplicate', node='Main', name='Second')])
        copy = elem(doc, dupe['id'])
        title = copy.find('scenenode')
        link = copy.find('group/behavior/parameter[@id="201"]')
        self.assertNotEqual(title.get('id'), '31')
        self.assertEqual(link.get('value'), title.get('id'))
        self.assertNotEqual(title.find('style').get('id'), '32')
        self.assertEqual(title.find('styleRun').get('style'), title.find('style').get('id'))
        self.assertEqual(title.find('paragraphStyle').get('id'),
                         title.find('.//parameter[@id="354"]/parameter').get('id'))
        self.assertEqual(doc.tree()[2]['name'], 'Second')
        self.assertEqual(doc.info()['published'][0]['object'], '31')

    def test_move_and_delete_with_external_reference(self):
        doc = self.doc
        with self.assertRaisesRegex(MotionError, 'referenced'):
            doc.apply([op('delete', node=31)])
        doc.apply([op('move', node=40, parent='Main', index=0), op('delete', node=31, force=True)])
        layer = elem(doc, 30)
        self.assertEqual(layer[0].get('id'), '40')
        self.assertIsNone(elem(doc, 31))
        self.assertEqual(elem(doc, 41).find('parameter').get('value'), '0')
        self.assertEqual(elem(doc, 42).find('parameter').get('value'), '0')
        self.assertEqual(xml(doc).findtext('scene/currentObject'), '0')
        self.assertEqual(doc.info()['published'], [])

    def test_delete_refuses_a_localized_rig_reference(self):
        self.doc.apply([op('delete', node=41)])
        with self.assertRaisesRegex(MotionError, 'referenced'):
            self.doc.apply([op('delete', node=31)])

    def test_copy_from_merges_uuid_and_remaps_internal_reference(self):
        doc = self.doc
        copied, blur = doc.apply([op('copyFrom', source=str(DONORS), node='Box', parent=None, name='Copied'),
                                   op('copyFrom', source=str(DONORS), node='Soft', parent=31)])
        root = xml(doc)
        copy = root.find(f'scene/layer[@id="{copied["id"]}"]')
        text, shape = copy.findall('scenenode')
        link = copy.find('behavior')
        copied_blur = text.find('filter')
        other_blur = elem(doc, blur['id'])
        self.assertEqual(text.get('factoryID'), '4')
        self.assertNotEqual(copied_blur.get('factoryID'), '4')
        self.assertEqual(copied_blur.get('factoryID'), other_blur.get('factoryID'))
        self.assertNotEqual(other_blur.get('id'), copied_blur.get('id'))
        self.assertEqual(link.get('factoryID'), '6')
        self.assertEqual(link.find('parameter[@id="201"]').get('value'), shape.get('id'))
        self.assertNotEqual(link.find('dynamicChannelIDSet').get('offsetChannelID'), '700')
        self.assertEqual(link.find('dynamicChannelIDSet').get('offsetChannelID'),
                         link.find('parameter[@name="Offset"]').get('id'))
        self.assertEqual(link.findtext('expressionChannels/offsetChannelRef'),
                         './' + link.find('parameter[@name="Offset"]').get('id'))
        self.assertEqual(doc.get(blur['id'], 'Amount')['value'], 16)
        self.assertEqual(len(root.findall('factory')), 7)

    def test_capture_refusals_and_rollback(self):
        baseline = self.doc.to_bytes()
        failures = [
            (op('copyFrom', source=str(DONORS), node='Attached Link', parent=31), 'outside its subtree'),
            (op('copyFrom', source=str(DONORS), node='Media', parent=None), 'media is unavailable'),
            (op('move', node=30, parent=39), 'own subtree'),
            (op('move', node=20, parent=30), 'project object'),
            (op('set', node=31, param='position.w', value=8), 'Unknown parameter'),
            (op('set', node=31, param='opacity', value=1.1), 'out of range'),
            (op('set', node=31, param='opacity', value=True), 'finite number'),
            (op('publish', node=31, param='bogus', name='Invisible'), 'Unknown parameter'),
            (op('style', node=31, font='Menlo', run=4), 'run must be an integer'),
            (op('text', node=31, text='Forbidden\x00'), 'valid XML text'),
            (op('timing', node=31, offset=1, offsetFrame=2), 'exactly one'),
            (op('enable', node=31, enabled=False, inert=True), 'unknown fields'),
            (op('cut', node=31), 'Unknown op'),
            (op('keyframes', node=31, param='rotation', keys=[{'time': 1, 'frame': 2, 'value': 90}]), 'exactly one'),
            (op('keyframes', node=31, param='rotation', keys=[{'time': 1, 'value': 90, 'easing': 'out'}]), 'unknown fields'),
        ]
        for action, reason in failures:
            with self.subTest(action=action), self.assertRaisesRegex(MotionError, 'op 1: .*' + reason):
                self.doc.apply([op('rename', node=31, name='Would not stick'), action])
            self.assertEqual(self.doc.to_bytes(), baseline)
            self.assertEqual(self.doc.tree()[1]['children'][0]['name'], 'Title')

    def test_donor_kind_matching_and_limit(self):
        blur, = find_donors('filters', 'gaussian', roots=FIXTURES, limit=1)
        self.assertEqual((blur['nodeId'], blur['name'], blur['plugin']), ('73', 'Soft', 'Gaussian Blur'))
        shape, = find_donors('shape', roots=DONORS)
        self.assertEqual(shape['nodeId'], '74')
        self.assertEqual(find_donors('behavior', 'Attached', roots=[DONORS])[0]['type'], 'link')
        self.assertEqual(find_donors('filter', roots=[DONORS], limit=0), [])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        temp = tempfile.TemporaryDirectory(dir=base, prefix='.motionkit-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, MOTIONKIT_HOME=str(self.root / 'home'))
        env.start()
        self.addCleanup(env.stop)
        self.path = self.root / 'project.motn'
        shutil.copyfile(PROJECT, self.path)
        self.path.chmod(0o640)

    def test_dry_run_and_invalid_edit_leave_disk_and_history_intact(self):
        baseline = self.path.read_bytes()
        result = edit(self.path, [op('rename', node=31, name='Pretend')], dry_run=True)
        self.assertEqual(result['results'][0]['id'], '31')
        self.assertEqual(result['undoDepth'], 0)
        self.assertFalse((self.root / 'home').exists())
        with self.assertRaisesRegex(MotionError, 'op 1'):
            edit(self.path, [op('rename', node=31, name='Fails'), op('delete', node=31)])
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertEqual(history(self.path)['undoDepth'], 0)

    def test_failed_replace_does_not_create_an_undo_entry(self):
        real_replace = os.replace

        def fail_document(source, dest):
            if dest == self.path:
                raise PermissionError('Blocked document replacement')
            return real_replace(source, dest)

        baseline = self.path.read_bytes()
        with patch('motionkit.history.os.replace', side_effect=fail_document), self.assertRaises(PermissionError):
            edit(self.path, [op('rename', node=31, name='Blocked')])
        self.assertEqual(history(self.path)['undoDepth'], 0)
        self.assertEqual(self.path.read_bytes(), baseline)

    def test_undo_and_redo_restore_an_outside_change(self):
        baseline = self.path.read_bytes()
        self.assertEqual(edit(self.path, [op('rename', node=31, name='MotionKit')])['undoDepth'], 1)
        outside = self.path.read_bytes().replace(b'"MotionKit"', b'"Outside"')
        self.path.write_bytes(outside)
        self.assertTrue(history(self.path)['outsideChange'])
        undone = undo(self.path)
        self.assertTrue(undone['outsideChange'])
        self.assertEqual(Path(undone['outsideSnapshot']).read_bytes(), outside)
        self.assertEqual(self.path.read_bytes(), baseline)
        self.assertEqual(redo(self.path)['undoDepth'], 1)
        self.assertEqual(self.path.read_bytes(), outside)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)

    def test_history_keeps_only_the_last_fifty_snapshots(self):
        for value in range(52):
            edit(self.path, [op('rename', node=31, name=f'Title {value}')])
        self.assertEqual(history(self.path)['undoDepth'], 50)
        self.assertEqual(undo(self.path)['redoDepth'], 1)
        self.assertEqual(Document.load(self.path).tree()[1]['children'][0]['name'], 'Title 50')
        self.assertEqual(edit(self.path, [op('rename', node=31, name='Branch')])['redoDepth'], 0)

    def test_copy_from_resolves_media_in_destination(self):
        (self.root / 'Media').mkdir()
        (self.root / 'Media/example.mov').write_bytes(b'unused test fixture bytes')
        edit(self.path, [op('copyFrom', source=str(DONORS), node='Media', parent=None)])
        node = ET.parse(self.path).find('scene/footage/clip')
        self.assertEqual(node.findtext('relativeURL'), 'Media/example.mov')

    def test_create_does_not_inherit_history_of_a_deleted_document(self):
        destination = self.root / 'again.motn'
        create(self.path, destination)
        node = Document.load(destination).tree()[0]['id']
        edit(destination, [{'op': 'rename', 'node': node, 'name': 'Old'}])
        destination.unlink()
        create(self.path, destination)
        self.assertEqual(history(destination)['undoDepth'], 0)
        with self.assertRaises(MotionError):
            undo(destination)

    def test_create_copies_relative_media_and_never_overwrites(self):
        source = self.root / 'source'
        target = self.root / 'target'
        source.mkdir()
        target.mkdir()
        shutil.copyfile(DONORS, source / DONORS.name)
        (source / 'Media').mkdir()
        (source / 'Media/example.mov').write_bytes(b'unused test fixture bytes')
        destination = target / 'new.moti'
        result = create(source / DONORS.name, destination, [op('rename', node=71, name='Created')])
        self.assertEqual(result['path'], str(destination))
        self.assertEqual(Document.load(destination).tree()[0]['name'], 'Created')
        self.assertEqual((target / 'Media/example.mov').read_bytes(), b'unused test fixture bytes')
        with self.assertRaisesRegex(MotionError, 'Destination exists'):
            create(source / DONORS.name, destination)
        with self.assertRaisesRegex(MotionError, 'Destination Media exists'):
            create(source / DONORS.name, target / 'another.moti')
        self.assertFalse((target / 'another.moti').exists())

    def test_create_without_hard_links_never_overwrites_or_leaves_files(self):
        source = self.root / 'source'
        target = self.root / 'target'
        (source / 'Media').mkdir(parents=True)
        target.mkdir()
        shutil.copyfile(DONORS, source / DONORS.name)
        (source / 'Media/example.mov').write_bytes(b'media')
        destination = target / 'new.moti'
        real_replace = os.replace

        def unsupported(*_):
            raise OSError(errno.ENOTSUP, 'Operation not supported')

        def taken(*_):
            destination.write_bytes(b'theirs')
            unsupported()

        def blocked(name):
            def replace(src, dst):
                if Path(dst) == target / name:
                    raise PermissionError('Blocked')
                return real_replace(src, dst)
            return patch('motionkit.history.os.replace', side_effect=replace)

        with patch('motionkit.history.os.link', side_effect=taken), self.assertRaises(FileExistsError):
            create(source / DONORS.name, destination)
        self.assertEqual([p.name for p in target.iterdir()], ['new.moti'])
        self.assertEqual(destination.read_bytes(), b'theirs')
        destination.unlink()

        with patch('motionkit.history.os.link', side_effect=unsupported):
            for name in ('new.moti', 'Media'):
                with self.subTest(blocked=name), blocked(name), self.assertRaises(PermissionError):
                    create(source / DONORS.name, destination)
                self.assertEqual(list(target.iterdir()), [])
            create(source / DONORS.name, destination, [op('rename', node=71, name='Created')])
        self.assertEqual(Document.load(destination).tree()[0]['name'], 'Created')
        self.assertEqual((target / 'Media/example.mov').read_bytes(), b'media')


if __name__ == '__main__':
    unittest.main()
