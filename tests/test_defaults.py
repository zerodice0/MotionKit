import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from motionkit import donors
from motionkit.document import Document
from motionkit.xmlio import MotionError


class TemplateDefaultTests(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        temp = tempfile.TemporaryDirectory(dir=scratch, prefix='.motionkit-defaults-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.templates = self.root / 'templates'
        self.templates.mkdir()
        self.enterContext(patch.object(donors, 'DEFAULT_ROOTS', (self.templates,)))
        indexes = self.enterContext(patch.object(donors, '_INDEXES', {}))
        self.addCleanup(lambda: [index.close() for index in indexes.values()])
        self.enterContext(patch.dict(os.environ, MOTIONKIT_CACHE=str(self.root / 'cache')))

    def template(self, name, node, factory='native'):
        path = self.templates / (name + '.motn')
        path.write_text(f'<ozml version="5.13"><factory id="7" uuid="{factory}"/>'
                        f'<scene>{node}</scene></ozml>')
        return path

    def document(self, node, factory='native'):
        path = self.root / 'test.motn'
        path.write_text(f'<ozml version="5.13"><factory id="8" uuid="{factory}"/><scene>'
                        '<sceneSettings><width>720</width><height>480</height><duration>24</duration>'
                        f'<frameRate>24</frameRate></sceneSettings>{node}</scene></ozml>')
        return Document.load(path)

    @staticmethod
    def channel(doc, path, node='1'):
        elem = ET.fromstring(doc.to_bytes()).find(f'.//*[@id="{node}"]')
        for ident in path.split('/'):
            elem = elem.find(f'parameter[@id="{ident}"]')
        return elem

    def test_set_keyframes_and_publish_create_missing_groups_in_observed_order(self):
        self.template('a', '<scenenode id="10" name="Generator" pluginUUID="GEN" pluginVersion="2">'
                      '<parameter id="3" name="After" flags="9" default="0"/>'
                      '<parameter id="2" name="Object" flags="12">'
                      '<parameter id="90" name="Color" flags="32">'
                      '<parameter id="9" name="Blue" flags="4" default="1"/>'
                      '<parameter id="3" name="Red" flags="4" default="0"/>'
                      '<parameter id="8" name="Green" flags="4" default="0"/>'
                      '</parameter></parameter><parameter id="7" name="Tail" flags="9" default="2"/>'
                      '</scenenode>')
        doc = self.document('<scenenode id="1" name="Generator" pluginUUID="gen" pluginVersion="2">'
                            '<parameter id="3" name="After" flags="9" default="0"/>'
                            '<parameter id="7" name="Tail" flags="9" default="2" value="6"/>'
                            '</scenenode>')
        with patch.object(donors, '_parse_template', wraps=donors._parse_template) as parse:
            self.assertEqual(doc.get('1', 'Tail'), {'explicit': True, 'value': 6})
            self.assertEqual(doc.get('1', 'position.x'), {'explicit': False, 'value': 0})
            self.assertEqual(doc.params('1', depth=0), [])
            parse.assert_not_called()
            self.assertEqual(doc.get('1', 'Object/Color/Red'), {'explicit': False, 'value': 0})
            listed = doc.params('1', depth=1)
            self.assertEqual([p['name'] for p in listed], ['After', 'Tail', 'Properties', 'Object'])
            self.assertNotIn('children', listed[-1])
            self.assertEqual(doc.params('1', 'Object/Color'), [
                {'name': 'Blue', 'ids': '2/90/9', 'path': 'Object/Color/Blue', 'default': 1},
                {'name': 'Red', 'ids': '2/90/3', 'path': 'Object/Color/Red', 'default': 0},
                {'name': 'Green', 'ids': '2/90/8', 'path': 'Object/Color/Green', 'default': 0},
            ])
            self.assertEqual([r['name'] for r in donors.find_donors('generator')], ['Generator'])
            self.assertEqual(parse.call_count, 1)
        doc.apply([
            {'op': 'set', 'node': '1', 'param': 'Object/Color/Green', 'value': .5},
            {'op': 'publish', 'node': '1', 'param': '2/90/9', 'name': 'Blue Control'},
            {'op': 'keyframes', 'node': '1', 'param': 'Object/Color/Red', 'keys': [{'frame': 1, 'value': .8}]},
        ])
        owner = ET.fromstring(doc.to_bytes()).find('.//scenenode')
        self.assertEqual([p.get('id') for p in owner.findall('parameter')], ['3', '2', '7'])
        self.assertEqual(self.channel(doc, '2').get('flags'), '12')
        color = self.channel(doc, '2/90')
        self.assertEqual(color.get('flags'), '32')
        self.assertEqual([p.get('id') for p in color], ['9', '3', '8'])
        self.assertEqual(color[2].attrib, {'name': 'Green', 'id': '8', 'flags': '4', 'default': '0', 'value': '0.5'})
        self.assertEqual(color[1].find('curve').get('default'), '0')
        self.assertEqual(doc.info()['published'], [{'object': '1', 'channel': './2/90/9', 'name': 'Blue Control'}])

    def test_new_particles_replicators_cameras_and_lights_can_be_adjusted(self):
        for kind, uuid in (('emitter', 'eb05a238b3c511d7a70f00039366fb58'),
                           ('particleCell', '8b8df2b5b33d11d7ab8900039366fb58'),
                           ('replicator', 'caf198bdb7c34dccb8af6ebb4f382ae3'),
                           ('replicatorCell', 'dab733bb21ab47e08874d786d2fdddc9'),
                           ('camera', 'de1a9415beb34e5fb0964d1528bef14a'),
                           ('light', 'c8607b294c0446cea658e7c290b295f5')):
            with self.subTest(kind=kind):
                self.template(kind, f'<scenenode id="10" name="{kind}" factoryID="7"><parameter id="2" name="Object" '
                              'flags="12"><parameter id="101" name="Amount" flags="16" default="30" value="4"/>'
                              '</parameter></scenenode>', uuid)
                doc = self.document('<scenenode id="1" name="New" factoryID="8"/>', uuid)
                self.assertEqual(doc.tree()[0]['type'], kind)
                self.assertEqual(doc.get('New', 'Object/Amount'), {'explicit': False, 'value': 30})
                doc.apply([{'op': 'set', 'node': 'New', 'param': 'Object/Amount', 'value': 80}])
                self.assertEqual(self.channel(doc, '2/101').attrib,
                                 {'name': 'Amount', 'id': '101', 'flags': '16', 'default': '30', 'value': '80'})
                self.assertEqual([row['name'] for row in donors.find_donors(kind)], [kind])

    def test_conflicting_defaults_remain_unknown_and_are_writable(self):
        for name, amount in [('a', '4'), ('b', '6')]:
            self.template(name, '<filter id="10" name="Blur" pluginUUID="blur" pluginVersion="2">'
                          f'<parameter id="1" name="Amount" flags="16" default="{amount}" value="42"/>'
                          f'<parameter id="2" name="Radius" flags="16" default="{amount}" value="41"/>'
                          '</filter>')
        doc = self.document('<filter id="1" name="Blur" pluginUUID="BLUR" pluginVersion="2"/>')
        self.assertEqual(doc.get('Blur', 'Radius'), {'explicit': False, 'value': None})
        self.assertEqual(doc.params('Blur', 'Amount'), [
            {'name': 'Amount', 'path': 'Amount', 'ids': '1', 'default': None},
        ])
        doc.apply([
            {'op': 'set', 'node': 'Blur', 'param': 'Radius', 'value': 9},
            {'op': 'keyframes', 'node': 'Blur', 'param': 'Amount', 'keys': [{'frame': 1, 'value': 12}]},
        ])
        self.assertEqual(self.channel(doc, '2').attrib, {'name': 'Radius', 'id': '2', 'flags': '16', 'value': '9'})
        amount = self.channel(doc, '1')
        self.assertNotIn('default', amount.attrib)
        self.assertNotIn('default', amount.find('curve').attrib)
        self.assertEqual(doc.get('Blur', 'Amount')['keyframes'][0]['value'], 12)

    def test_versions_references_and_dynamic_channels_do_not_leak(self):
        self.template('a', '<behavior id="10" name="Behavior" factoryID="7">'
                      '<dynamicChannelIDSet offsetChannelID="777777"/>'
                      '<parameter id="777777" name="Offset" flags="16" default="0"/>'
                      '<parameter id="81" name="Source Media" flags="16" default="0"/>'
                      '<parameter id="82" name="Mask Source" flags="16" default="0"/>'
                      '<parameter id="99" name="Factor" flags="16" default="8"/></behavior>')
        self.template('b', '<behavior id="10" name="Behavior" factoryID="7" pluginVersion="3">'
                      '<parameter id="99" name="Version Three" flags="8" default="3"/></behavior>')
        self.template('c', '<behavior id="10" name="Behavior" factoryID="7" pluginUUID="other">'
                      '<parameter id="100" name="Only Other" flags="8" default="3"/></behavior>')
        doc = self.document('<behavior id="1" name="Behavior" factoryID="8"/>')
        self.assertEqual(doc.params('1'), [{'path': 'Factor', 'ids': '99', 'name': 'Factor', 'default': 8}])
        doc.apply([{'op': 'set', 'node': '1', 'param': 'Factor', 'value': 5}])
        self.assertEqual(doc.get('1', '99'), {'explicit': True, 'value': 5})
        for param in ('Offset', '777777', 'Source Media', 'Mask Source', 'Version Three', 'Only Other'):
            with self.subTest(param=param), self.assertRaisesRegex(MotionError, 'Unknown parameter.*Factor'):
                doc.get('1', param)
        newer = self.document('<behavior id="1" name="Behavior" factoryID="8" pluginVersion="3"/>')
        self.assertEqual(newer.get('1', '99'), {'explicit': False, 'value': 3})
        with self.assertRaisesRegex(MotionError, 'Unknown parameter'):
            newer.get('1', 'Factor')

    def test_flags_that_differ_only_in_varying_bits_do_not_conflict(self):
        base = 0x200000010
        for name, flags in (('a', base | 1 << 24), ('b', base | 1 << 24 | 1 << 32 | 1), ('c', base)):
            self.template(name, '<filter id="10" name="Blur" pluginUUID="blur">'
                          f'<parameter id="1" name="Amount" flags="{flags}" default="3"/></filter>')
        doc = self.document('<filter id="1" name="Blur" pluginUUID="blur"/>')
        doc.apply([{'op': 'set', 'node': '1', 'param': 'Amount', 'value': 9}])
        self.assertEqual(self.channel(doc, '1').get('flags'), str(base))

    def test_flag_variants_require_matching_context_and_rollback_on_ties(self):
        for name, sibling, flags in (('a', '16', '32'), ('b', '48', '64')):
            self.template(name, '<filter id="10" name="Blur" pluginUUID="blur">'
                          f'<parameter id="2" name="Sibling" flags="{sibling}" default="0"/>'
                          f'<parameter id="1" name="Amount" flags="{flags}" default="3"/>'
                          '<parameter id="9" name="Other" flags="16" default="2"/></filter>')
        doc = self.document('<filter id="1" name="Blur" pluginUUID="blur"/>')
        original = doc.to_bytes()
        with self.assertRaisesRegex(MotionError, 'Conflicting template flags'):
            doc.apply([{'op': 'set', 'node': '1', 'param': 'Other', 'value': 7},
                       {'op': 'set', 'node': '1', 'param': 'Amount', 'value': 9}])
        self.assertEqual(doc.to_bytes(), original)
        match = self.document('<filter id="1" name="Blur" pluginUUID="blur">'
                              '<parameter id="2" name="Sibling" flags="48" default="0"/></filter>')
        match.apply([{'op': 'set', 'node': '1', 'param': 'Amount', 'value': 9}])
        self.assertEqual(self.channel(match, '1').get('flags'), '64')

    def test_when_flags_differ_prefer_unpublished_and_unanimated_sample(self):
        self.template('published', '<publishSettings><target object="10" channel="./1" name="Amount"/>'
                      '</publishSettings><filter id="10" name="Blur" pluginUUID="blur">'
                      '<parameter id="1" name="Amount" flags="32" default="3"/></filter>')
        self.template('animated', '<filter id="10" name="Blur" pluginUUID="blur">'
                      '<parameter id="1" name="Amount" flags="64"><curve type="1" default="3">'
                      '<keypoint/></curve></parameter></filter>')
        self.template('static', '<filter id="10" name="Blur" pluginUUID="blur">'
                      '<parameter id="1" name="Amount" flags="16" default="3"/></filter>')
        doc = self.document('<filter id="1" name="Blur" pluginUUID="blur"/>')
        doc.apply([{'op': 'set', 'node': '1', 'param': 'Amount', 'value': 9}])
        self.assertEqual(self.channel(doc, '1').attrib,
                         {'name': 'Amount', 'id': '1', 'flags': '16', 'default': '3', 'value': '9'})

    def test_explicit_names_and_ids_win_over_ambiguous_template_names(self):
        self.template('a', '<filter id="10" name="Blur" pluginUUID="blur">'
                      '<parameter id="1" name="Mix" flags="16" default="1"/>'
                      '<parameter id="2" name="Mix" flags="16" default="2"/></filter>')
        omitted = self.document('<filter id="1" name="Blur" pluginUUID="blur"/>')
        with self.assertRaisesRegex(MotionError, 'Ambiguous parameter Mix: IDs 1, 2'):
            omitted.get('1', 'Mix')
        self.assertEqual(omitted.get('1', '2'), {'explicit': False, 'value': 2})
        explicit = self.document('<filter id="1" name="Blur" pluginUUID="blur">'
                                 '<parameter id="1" name="Other" flags="16" default="1"/>'
                                 '<parameter id="2" name="Mix" flags="16" default="2" value="4"/></filter>')
        self.assertEqual(explicit.get('1', 'Mix'), {'explicit': True, 'value': 4})
        self.assertEqual(explicit.get('1', '1'), {'explicit': True, 'value': 1})

    def test_saved_parameter_index_refreshes_only_changed_templates(self):
        def channel(value):
            return (f'<filter id="10" name="Blur" pluginUUID="blur">'
                    f'<parameter id="1" name="Amount" flags="16" default="{value}"/></filter>')

        self.template('a', channel(3))
        path = self.template('b', channel(42))
        doc = self.document('<filter id="1" name="Blur" pluginUUID="blur"/>')
        self.assertIsNone(doc.get('1', 'Amount')['value'])
        donors._INDEXES.clear()
        with patch.object(donors, '_parse_template', wraps=donors._parse_template) as parse:
            self.assertIsNone(doc.get('1', 'Amount')['value'])
            parse.assert_not_called()
            self.template('b', channel(3))
            self.assertEqual(doc.get('1', 'Amount')['value'], 3)
            parse.assert_called_once_with(str(path))
