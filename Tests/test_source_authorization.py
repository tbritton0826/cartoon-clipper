import datetime
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from UI.source_authorization import SourceAuthorizations


class SourceAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / 'Input'
        (self.root / 'Dogs' / 'Nested').mkdir(parents=True)
        (self.root / 'Dogs2').mkdir()
        for path in ['Dogs/one.mp4', 'Dogs/Nested/two.mp4', 'Dogs2/three.mp4']:
            (self.root / path).write_bytes(b'synthetic')
        self.db = self.base / 'queue.db'
        self.auth = SourceAuthorizations(self.db, self.root)

    def tearDown(self):
        self.temp.cleanup()

    def create(self, **kwargs):
        data = dict(name='Owned',scope='folder',path='Dogs',rights_basis='original',reference='ownership record',authorized_by='owner',authorized_date='2020-01-01',auto_publish=True)
        data.update(kwargs)
        return self.auth.create(**data)

    def test_folder_scope_persists_and_excludes_siblings(self):
        ident = self.create()
        restored = SourceAuthorizations(self.db, self.root)
        self.assertEqual(restored.resolve('Dogs/one.mp4'), [ident])
        self.assertEqual(restored.resolve('Dogs/Nested/two.mp4'), [])
        self.assertEqual(restored.resolve('Dogs2/three.mp4'), [])

    def test_recursive_and_revoke(self):
        ident = self.create(recursive=True)
        self.assertEqual(self.auth.resolve('Dogs/Nested/two.mp4'), [ident])
        self.auth.revoke(ident)
        self.assertEqual(self.auth.resolve('Dogs/one.mp4'), [])

    def test_exact_file_and_expiry(self):
        ident = self.create(scope='file',path='Dogs/one.mp4',expires='2022-12-31')
        self.assertEqual(self.auth.resolve('Dogs/one.mp4',today=datetime.date(2022,1,1)), [ident])
        self.assertEqual(self.auth.resolve('Dogs/one.mp4',today=datetime.date(2023,1,1)), [])
        self.assertEqual(self.auth.resolve('Dogs/Nested/two.mp4',today=datetime.date(2022,1,1)), [])

    def test_series_requires_explicit_episode_list(self):
        with self.assertRaises(ValueError): self.create(scope='series',series='Example')
        ident = self.create(scope='series',series='Example',episode_paths=('Dogs/one.mp4',))
        self.assertEqual(self.auth.resolve('Dogs/one.mp4'), [ident])
        self.assertEqual(self.auth.resolve('Dogs/Nested/two.mp4'), [])

    def test_traversal_and_undocumented_rights_rejected(self):
        with self.assertRaises(ValueError): self.create(path='../Dogs2')
        with self.assertRaises(ValueError): self.create(reference='')
        with self.assertRaises(ValueError): self.create(rights_basis='possession')

    def test_symlink_escape_is_rejected(self):
        link=self.root/'escape'
        try: link.symlink_to(self.base, target_is_directory=True)
        except OSError: self.skipTest('Creating symlinks is unavailable on this host.')
        with self.assertRaises(ValueError): self.create(path='escape')

    def test_symlink_component_rejected_without_os_symlink_privilege(self):
        (self.root/'fake-link').mkdir()
        original = Path.is_symlink
        def is_link(path):
            return path.name == 'fake-link' or original(path)
        with patch.object(Path, 'is_symlink', is_link):
            with self.assertRaises(ValueError): self.create(path='fake-link')

    @unittest.skipUnless(os.name == 'nt', 'Windows junction test')
    def test_windows_junction_cannot_expand_authorized_scope(self):
        link=self.root/'alias'
        target=(self.root/'Dogs').resolve()
        self.assertTrue(target.is_relative_to(self.base.resolve()))
        result=subprocess.run(['cmd','/c','mklink','/J',str(link),str(target)],capture_output=True)
        if result.returncode: self.skipTest('Creating a junction is unavailable on this host.')
        try:
            with self.assertRaises(ValueError): self.create(path='alias')
            tool=Path(__file__).resolve().parent.parent/'Scripts'/'record-provenance.py'
            rejected=subprocess.run([sys.executable,str(tool),'hash',str(self.base),str(link/'one.mp4')],capture_output=True)
            self.assertNotEqual(rejected.returncode,0)
            self.assertEqual(rejected.stdout,b'')
        finally:
            os.rmdir(link)

    def test_edit_preserves_identifier_and_revalidates_scope(self):
        ident=self.create()
        self.auth.update(ident,name='Updated',scope='file',path='Dogs/one.mp4',rights_basis='original',reference='Owned',authorized_by='Owner',authorized_date='2020-01-01',auto_publish=True)
        self.assertEqual(self.auth.resolve('Dogs/one.mp4'),[ident])
        self.assertEqual(self.auth.resolve('Dogs/Nested/two.mp4'),[])
        self.assertEqual(len(self.auth.list()),1)
        self.auth.revoke(ident)
        with self.assertRaises(ValueError): self.auth.set_controls(ident,enabled=True,auto_publish=True)

    def test_per_source_toggles_control_automatic_eligibility(self):
        ident=self.create()
        self.auth.set_controls(ident,enabled=True,auto_publish=False)
        self.assertEqual(self.auth.resolve('Dogs/one.mp4'),[])
        self.assertEqual(self.auth.resolve('Dogs/one.mp4',require_auto=False),[ident])
        self.auth.set_controls(ident,enabled=False,auto_publish=True)
        self.assertEqual(self.auth.resolve('Dogs/one.mp4',require_auto=False),[])
        self.auth.set_controls(ident,enabled=True,auto_publish=True)
        self.assertEqual(self.auth.resolve('Dogs/one.mp4'),[ident])


if __name__ == '__main__':
    unittest.main()
