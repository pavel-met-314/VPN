import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('install_shadow',
    Path(__file__).resolve().parents[1]/'13w-install-shadow.py')
installer=importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'package.tar.gz'

    def package(self,names,symlink=False):
        with tarfile.open(self.path,'w:gz') as tar:
            for name in names:
                member=tarfile.TarInfo(name)
                if symlink:
                    member.type=tarfile.SYMTYPE
                    member.linkname='/etc/family-portal/config.yaml'
                    tar.addfile(member)
                else:
                    member.size=3
                    tar.addfile(member,io.BytesIO(b'abc'))
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_exact_package_is_read_without_extraction(self):
        digest=self.package(installer.FILES)
        self.assertEqual(set(installer.package_files(self.path,digest)),installer.FILES)
        self.assertEqual(list(Path(self.temp.name).iterdir()),[self.path])

    def test_bad_hash_path_traversal_duplicate_and_links_rejected(self):
        digest=self.package(installer.FILES)
        with self.assertRaises(ValueError):
            installer.package_files(self.path,'0'*64)
        for names,link in ((list(installer.FILES)+['../../etc/passwd'],False),
                           (list(installer.FILES)+[next(iter(installer.FILES))],False),
                           (installer.FILES,True)):
            digest=self.package(names,link)
            with self.assertRaises(ValueError):
                installer.package_files(self.path,digest)
