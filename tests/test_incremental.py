import random
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from motionkit.document import Document, MotionError
from motionkit.graph import Graph


FIXTURES = Path(__file__).with_name('fixtures')
PROJECT = FIXTURES / 'project.motn'
DONORS = FIXTURES / 'donors.moti'


def op(kind, **fields):
    return {'op': kind, **fields}


def parsed(data):
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    return ET.fromstring(data, parser=parser)


def tree(elem):
    def content(value, keep=False):
        if not value or not keep and value.isspace() and '\n' in value:
            return None
        return value

    return (elem.tag, elem.attrib, content(elem.text, elem.tag == 'text'), content(elem.tail), tuple(map(tree, elem)))


class IncrementalTests(unittest.TestCase):
    def assert_graph(self, doc):
        expected = Graph(doc._root, doc._scene)
        for key in ('parents', 'ids', 'names', 'factory_ids', 'factory_uuids', 'next_id', 'next_factory'):
            with self.subTest(index=key):
                self.assertEqual(getattr(doc._graph, key), getattr(expected, key))

    def test_seeded_edits_match_fresh_documents_and_exact_toggles(self):
        doc, donor = Document.load(PROJECT), Document.load(DONORS)
        donor_graph = donor._graph
        donor_bytes = donor.to_bytes()
        donor_tree = tree(parsed(donor_bytes))
        rng = random.Random(8606711824)
        states = []
        kinds = ['set', 'keyframes', 'clearKeyframes', 'text', 'style', 'timing', 'rename', 'enable',
                 'duplicate', 'delete', 'move', 'copyFrom', 'project', 'publish', 'unpublish']

        def load(path):
            self.assertEqual(path, str(DONORS))
            return donor

        for round_no in range(7):
            rng.shuffle(kinds)
            for i, kind in enumerate(kinds):
                step = round_no * len(kinds) + i
                with self.subTest(step=step, op=kind):
                    current = doc.to_bytes()
                    v = rng.randint(1, 24)
                    copies = sorted(int(ident) for ident, matches in doc._graph.ids.items()
                                    if any(e.get('name', '').startswith('Copy ') for e in matches))
                    if kind == 'delete' and not copies:
                        ops = [op('duplicate', node=31, name=f'Copy {step}'),
                               op('delete', node=doc._graph.next_id, force=True)]
                    else:
                        actions = {
                            'set': dict(node=31, param='position.x', value=v),
                            'keyframes': dict(node=31, param='position.x', replace=rng.choice((True, False)),
                                              keys=[dict(frame=v, value=-v, interp='bezier')]),
                            'clearKeyframes': dict(node=31, param='position.x'),
                            'text': dict(node=31, text=rng.choice(('', 'A🌕Z', 'A🤖\rLine\nEndZ', 'A😀Z'))),
                            'style': dict(node=31, run=0, size=v + 20, font='Menlo', color=[.1, .2, .3, .4]),
                            'timing': dict(node=31, outFrame=v + 30, offset='1/7'),
                            'rename': dict(node=31, name=f'Title <{step}> & "new"'),
                            'enable': dict(node=31, enabled=rng.choice((True, False))),
                            'duplicate': dict(node=31, name=f'Copy {step}'),
                            'delete': dict(node=rng.choice(copies) if copies else 31, force=True),
                            'move': dict(node=40, parent=rng.choice((30, 39)), index=0),
                            'copyFrom': dict(source=str(DONORS), node='Box', parent=None, name=f'Copy {step}'),
                            'project': dict(width=1000 + v, height=800 + v, durationFrames=60 + v,
                                            background=[.2, .4, .6]),
                            'publish': dict(node=31, param='position.y', name=f'Vertical {step}'),
                            'unpublish': dict(node=31, param=rng.choice(('position.y', 'opacity'))),
                        }
                        ops = [op(kind, **actions[kind])]
                    fresh = Document._read(current, PROJECT)
                    self.assertEqual(doc.apply(ops, load=load), fresh.apply(ops))
                    actual = doc.to_bytes()
                    self.assertIs(doc.to_bytes(), actual)
                    self.assertEqual(tree(parsed(actual)), tree(parsed(fresh.to_bytes())))
                    self.assertEqual(tree(parsed(actual)), tree(doc._root))
                    self.assertEqual(doc.info(), fresh.info())
                    self.assert_graph(doc)
                    states.append((doc.change, current, actual))
                    if step % 4 == 0:
                        for change, before, _ in reversed(states[-4:]):
                            doc.toggle(change)
                            self.assertEqual(doc.to_bytes(), before)
                            self.assert_graph(doc)
                        for change, _, after in states[-4:]:
                            doc.toggle(change)
                            self.assertEqual(doc.to_bytes(), after)
                            self.assert_graph(doc)
        self.assertIs(donor.to_bytes(), donor_bytes)
        self.assertIs(donor._graph, donor_graph)
        self.assertEqual(tree(donor._root), donor_tree)
        self.assert_graph(donor)

    def test_structure_failure_and_toggle_keep_live_elements_and_id_reuse(self):
        doc = Document.load(PROJECT)
        doc.apply([op('set', node=31, param='position.z', value=3)])
        baseline = doc.to_bytes()
        title = doc._graph.resolve(31)
        parent = doc._graph.parents[title]
        graph = doc._graph
        edits = [op('copyFrom', source=str(DONORS), node='Box', parent=None),
                 op('move', node=40, parent=30, index=0), op('project', width=720, durationFrames=80),
                 op('text', node=31, text='New\rLine\rThree😀'), op('delete', node=31, force=True)]
        with self.assertRaisesRegex(MotionError, r'op 5: Unknown node: 31'):
            doc.apply([*edits, op('rename', node=31, name='Unreachable')])
        self.assertIs(doc.to_bytes(), baseline)
        self.assertIs(doc._graph.resolve(31), title)
        self.assertIs(doc._graph.parents[title], parent)
        self.assertIs(doc._graph, graph)
        self.assertEqual(doc.info()['width'], 1920)
        self.assertEqual(doc.get(31, 'position.z')['value'], 3)
        self.assert_graph(doc)

        fresh = Document._read(baseline, PROJECT)
        self.assertEqual(doc.apply(edits), fresh.apply(edits))
        after, change = doc.to_bytes(), doc.change
        self.assertEqual(tree(parsed(after)), tree(parsed(fresh.to_bytes())))
        doc.toggle(change, baseline)
        self.assertIs(doc.to_bytes(), baseline)
        self.assertIs(doc._graph.resolve(31), title)
        self.assert_graph(doc)
        doc.toggle(change)
        self.assertEqual(doc.to_bytes(), after)
        self.assert_graph(doc)

    def test_lazy_offsets_after_moves_deletion_and_edits_in_copy(self):
        native = PROJECT.read_bytes().replace(b'\t\t\t<wall/>', b'\t\t\t<?motion wall?>\n\t\t\t<wall/>')
        native = native.replace(b'</ozml>', b'</ozml>\n<!-- trailing -->')
        doc = Document._read(native, PROJECT)
        doc.apply([op('rename', node=31, name='Edited before first render')])
        first = doc.change
        duplicate, = doc.apply([op('duplicate', node=30, name='Copied Main')])
        second = doc.change
        copy = doc._graph.resolve(duplicate['id'])
        nested = copy.find('scenenode').get('id')
        doc.apply([op('move', node=40, parent=30, index=0), op('move', node=40, parent=30, index=1),
                   op('set', node=nested, param='opacity', value=.25), op('delete', node=30, force=True)])
        third = doc.change
        final = doc.to_bytes()
        self.assertIn(b'<?motion wall?>', final)
        self.assertTrue(final.endswith(b'<!-- trailing -->\n'))
        self.assertEqual(tree(parsed(final)), tree(doc._root))
        doc.apply([op('set', node=nested, param='opacity', value=.5)])
        fourth = doc.change
        self.assertIn(b'value="0.5"', doc.to_bytes())
        doc.toggle(fourth)
        self.assertEqual(doc.to_bytes(), final)
        for change in (third, second, first):
            doc.toggle(change)
            self.assert_graph(doc)
        self.assertEqual(doc.to_bytes(), native)
        for change in (first, second, third):
            doc.toggle(change)
            self.assert_graph(doc)
        self.assertEqual(doc.to_bytes(), final)

    def test_self_closing_publication_and_last_child_tail(self):
        original = PROJECT.read_bytes().replace(
            b'<publishSettings><version>2</version><target object="31" channel="./1/200/202" '
            b'name="Source Opacity" /></publishSettings>', b'<publishSettings />')
        doc = Document._read(original, PROJECT)
        doc.apply([op('publish', node=31, param='opacity', name='Written & kept')])
        expanded = doc.to_bytes()
        self.assertIn(b'<publishSettings >\n\t\t\t<target object="31" channel="./1/200/202" '
                      b'name="Written &amp; kept"/>\n\t\t</publishSettings>', expanded)
        doc.apply([op('unpublish', node=31, param='opacity')])
        self.assertEqual(doc.to_bytes(), original)
        doc.toggle(doc.change)
        self.assertEqual(doc.to_bytes(), expanded)

        original = PROJECT.read_bytes().replace(
            b'<publishSettings><version>2</version><target object="31" channel="./1/200/202" '
            b'name="Source Opacity" /></publishSettings>',
            b'<publishSettings>\n\t\t\t<version>2</version>\n\t\t\t<target object="31" channel="./1/200/202" '
            b'name="Source Opacity" />\n\t\t</publishSettings>')
        doc = Document._read(original, PROJECT)
        doc.apply([op('unpublish', node=31, param='opacity')])
        self.assertIn(b'<publishSettings>\n\t\t\t<version>2</version>\n\t\t</publishSettings>', doc.to_bytes())
        doc.toggle(doc.change)
        self.assertEqual(doc.to_bytes(), original)

    def test_reference_index_follows_value_changes(self):
        doc = Document.load(PROJECT)
        doc.apply([op('set', node=41, param='201', value=40)])
        before = doc.to_bytes()
        with self.assertRaisesRegex(MotionError, r'Node is referenced \(40\)'):
            doc.apply([op('delete', node=40)])
        self.assertIs(doc.to_bytes(), before)
        doc.apply([op('delete', node=40, force=True)])
        self.assertEqual(doc.get(41, '201')['value'], 0)
        self.assert_graph(doc)
        doc.toggle(doc.change)
        self.assertEqual(doc.to_bytes(), before)

    def test_rejects_bad_prolog_and_xml(self):
        original = PROJECT.read_bytes()
        for raw, error in [
            (original.replace(b'1.0"', b'1.0" encoding="ISO-8859-1"'), 'Unsupported XML encoding'),
            (original.replace(b'ozxmlscene>', b'ozxmlscene [<!ENTITY x "y">]>'), 'Unsupported Motion doctype'),
            (original.replace(b'<ozml ', b'<other '), 'Expected an ozml root'),
            (original.replace(b'</ozml>', b'</bad>'), 'Invalid Motion XML'),
        ]:
            with self.subTest(error=error), self.assertRaisesRegex(MotionError, error):
                Document._read(raw, PROJECT)
