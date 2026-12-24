import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch
from zipfile import ZipFile

from motionkit import donors


FIXTURES = Path(__file__).with_name('fixtures')


class DonorIndexTests(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get('MOTIONKIT_TEST_SCRATCH') or Path.home()
        temp = tempfile.TemporaryDirectory(dir=scratch, prefix='.motionkit-donors-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cache = self.root / 'cache'
        self.templates = self.root / 'templates'
        shutil.copytree(FIXTURES, self.templates)
        self.enterContext(patch.dict(os.environ, MOTIONKIT_CACHE=str(self.cache)))
        self.enterContext(patch.object(donors, '_INDEXES', {}))

    def search(self, kind='filter', name=None, **options):
        return donors.find_donors(kind, name, roots=self.templates, **options)

    def test_cold_memory_and_saved_searches_preserve_rows_and_order(self):
        (self.templates / 'broken.moti').write_text('<ozml>')
        (self.templates / 'other.moef').write_text('<other><filter id="1"/></other>')
        first, second = (str(self.templates / file) for file in ('donors.moti', 'project.motn'))
        behaviors = [
            {'file': first, 'nodeId': '75', 'name': 'Attached Link', 'type': 'link', 'plugin': None, 'enabled': True},
            {'file': second, 'nodeId': '41', 'name': 'Link', 'type': 'link', 'plugin': None, 'enabled': True},
            {'file': second, 'nodeId': '42', 'name': 'Rig Behavior', 'type': 'rigBehavior', 'plugin': None,
             'enabled': True},
        ]
        blur = [{'file': first, 'nodeId': '73', 'name': 'Soft', 'type': 'filter', 'plugin': 'Gaussian Blur',
                 'enabled': True}]
        with patch.object(donors, '_parse_template', wraps=donors._parse_template) as parse:
            self.assertEqual(self.search('behaviors'), behaviors)
            self.assertEqual(parse.call_args_list, [call(str(file)) for file in sorted(self.templates.iterdir())])
            parse.reset_mock()
            for saved in (False, True):
                with self.subTest(saved=saved):
                    if saved:
                        donors._INDEXES.clear()
                    self.assertEqual(self.search('behavior'), behaviors)
                    self.assertEqual(self.search('behavior', limit=2), behaviors[:2])
                    self.assertEqual(self.search('filters', 'GaUsSiAn'), blur)
                    self.assertEqual(self.search('filter', 'e472d646'), blur)
                    self.assertEqual(self.search('filter', 'sOfT'), blur)
                    self.assertEqual([row['nodeId'] for row in self.search('scenenodes')],
                                     ['72', '74', '20', '31', '40'])
                    parse.assert_not_called()

    def test_added_changed_and_deleted_templates_refresh_the_saved_index(self):
        donor = self.templates / 'donors.moti'
        deleted = self.templates / 'z-deleted.moti'
        deleted.write_text('<ozml><filter id="1" name="Deleted"/></ozml>')
        self.assertEqual([row['name'] for row in self.search()], ['Soft', 'Deleted'])
        donors._INDEXES.clear()

        stamp = donor.stat()
        donor.write_bytes(donor.read_bytes().replace(b'name="Soft"', b'name="Firm"'))
        os.utime(donor, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        added = self.templates / 'a-added.moti'
        added.write_text('<ozml><filter id="1" name="Added"><enabled>0</enabled></filter></ozml>')
        deleted.unlink()
        with patch.object(donors, '_parse_template', wraps=donors._parse_template) as parse:
            rows = self.search()
            self.assertEqual([(row['name'], row['enabled']) for row in rows], [('Added', False), ('Firm', True)])
            self.assertEqual(parse.call_args_list, [call(str(added)), call(str(donor))])
            parse.reset_mock()
            donors._INDEXES.clear()
            self.assertEqual(self.search(), rows)
            self.assertEqual([row['name'] for row in self.search('project')], ['Project'])
            parse.assert_not_called()

    def test_damaged_or_old_index_is_rebuilt(self):
        expected = self.search()
        path, = self.cache.iterdir()
        for version in (None, 0):
            with self.subTest(version=version):
                donors._INDEXES.clear()
                if version is None:
                    path.write_bytes(b'not an archive')
                else:
                    with ZipFile(path, 'w') as archive:
                        archive.writestr('index.json', '[0, null, [], []]')
                with patch.object(donors, '_parse_template', wraps=donors._parse_template) as parse:
                    self.assertEqual(self.search(), expected)
                    self.assertEqual(parse.call_count, 2)
                donors._INDEXES.clear()
                with patch.object(donors, '_parse_template') as parse:
                    self.assertEqual(self.search(), expected)
                    parse.assert_not_called()

    def test_unwritable_cache_does_not_prevent_search(self):
        self.cache.write_text('not a directory')
        with patch.object(donors, '_parse_template', wraps=donors._parse_template) as parse:
            self.assertEqual([row['nodeId'] for row in self.search()], ['73'])
            self.assertEqual([row['nodeId'] for row in self.search()], ['73'])
            self.assertEqual(parse.call_count, 2)

    def test_single_file_symlink_and_overlapping_roots_do_not_repeat_rows(self):
        donor = self.templates / 'donors.moti'
        alias = self.templates / 'alias.moti'
        alias.symlink_to(donor)
        single = donors.find_donors('filter', roots=alias)
        self.assertEqual([row['file'] for row in single], [str(donor)])
        self.assertEqual(donors.find_donors('filter', roots=[alias, self.templates, donor]), single)

    def test_bundled_roots_use_both_signatures_without_walking_when_unchanged(self):
        contents = self.root / 'Example.app' / 'Contents'
        resources = contents / 'Resources'
        shutil.copytree(self.templates, resources)
        info = contents / 'Info.plist'
        signature = contents / '_CodeSignature' / 'CodeResources'
        signature.parent.mkdir()
        for path in (info, signature):
            path.write_text('installed')
        bundled_donor = resources / 'donors.moti'
        with patch.object(donors, 'DEFAULT_ROOTS', (resources,)):
            expected = donors.find_donors('filter')
            with patch.object(donors, '_templates') as walk:
                self.assertEqual(donors.find_donors('filter'), expected)
                donors._INDEXES.clear()
                self.assertEqual(donors.find_donors('filter'), expected)
                walk.assert_not_called()
            for stamp, old, new in ((info, b'Soft', b'Firm'), (signature, b'Firm', b'Hard')):
                bundled_donor.write_bytes(bundled_donor.read_bytes().replace(old, new))
                stamp.write_text('installed update')
                self.assertEqual([row['name'] for row in donors.find_donors('filter')], [new.decode()])
