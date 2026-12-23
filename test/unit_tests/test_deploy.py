#!/usr/bin/env python3

import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
from distutils.dir_util import copy_tree
from string import Template
from unittest import mock

from esp_docs.deploy_docs import build_doc_tarball


class TestBuildTarball(unittest.TestCase):
    BUILD_DIR_TEMPLATE_PATH = '_build_deploy'
    PDF_NAME_TEMPLATE = Template('esp-idf-$lang-$ver-esp32.pdf')
    VERSION = 'v5.1-dev-50-g790aa40c38'

    LANGUAGES = ['en', 'zh_CN']

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

        copy_tree(self.BUILD_DIR_TEMPLATE_PATH, self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def check_file_exists(self, tarball_path, file_names):
        with tarfile.open(tarball_path) as f:
            output = f.getnames()
            for name in file_names:
                self.assertTrue(any(name in o for o in output))

    def test_build_tarball_tag(self):
        version_pdfs = [self.PDF_NAME_TEMPLATE.substitute(ver=self.VERSION, lang=lang) for lang in self.LANGUAGES]
        tarball_path, _ = build_doc_tarball('v4.1.0', None, self.temp_dir.name)

        self.check_file_exists(tarball_path, version_pdfs)

    def test_build_tarball_latest(self):
        version_pdfs = [self.PDF_NAME_TEMPLATE.substitute(ver=self.VERSION, lang=lang) for lang in self.LANGUAGES]
        tarball_path, _ = build_doc_tarball('latest', self.VERSION, self.temp_dir.name)

        self.check_file_exists(tarball_path, version_pdfs)

    def test_build_tarball_stable(self):
        version_pdfs = [self.PDF_NAME_TEMPLATE.substitute(ver=self.VERSION, lang=lang) for lang in self.LANGUAGES]
        tarball_path, _ = build_doc_tarball('stable', self.VERSION, self.temp_dir.name)

        self.check_file_exists(tarball_path, version_pdfs)

    # Different git repos using different numbers of digits for a commit ID
    # depending on how many is needed for a unique description
    # Check symlink succeeds even if they dont fully match
    def test_build_tarball_latest_short_sha1(self):
        version_pdfs = [self.PDF_NAME_TEMPLATE.substitute(ver=self.VERSION, lang=lang) for lang in self.LANGUAGES]

        version_short_sha1 = self.VERSION[:-1]
        tarball_path, _ = build_doc_tarball('latest', version_short_sha1, self.temp_dir.name)

        self.check_file_exists(tarball_path, version_pdfs)

    def test_build_tarball_latest_long_sha1(self):
        version_pdfs = [self.PDF_NAME_TEMPLATE.substitute(ver=self.VERSION, lang=lang) for lang in self.LANGUAGES]

        version_long_sha1 = self.VERSION + '5'
        tarball_path, _ = build_doc_tarball('latest', version_long_sha1, self.temp_dir.name)

        self.check_file_exists(tarball_path, version_pdfs)

    def test_build_tarball_latest_random_sha(self):
        version_pdfs = [self.PDF_NAME_TEMPLATE.substitute(ver=self.VERSION, lang=lang) for lang in self.LANGUAGES]

        version_long_sha1 = 'ra1n-dom-ID'
        tarball_path, _ = build_doc_tarball('latest', version_long_sha1, self.temp_dir.name)

        self.check_file_exists(tarball_path, version_pdfs)


class TestBuildTarballDeduplication(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.build_dir = self.temp_dir.name
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop('DOCS_DEPLOY_DISABLE_DEDUPLICATE', None)

    def _write_file(self, path, content, mode=0o644):
        path = os.path.join(self.build_dir, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(content)
        os.chmod(path, mode)
        return path

    def test_deduplication_and_extraction(self):
        payload = b'shared static content' * 100
        pdf = b'%PDF-1.4\n' + b'pdf content' * 100
        source_paths = []
        for lang in ('en', 'zh_CN'):
            for target in ('esp32', 'esp32s3'):
                source_paths.append(self._write_file(
                    f'{lang}/{target}/html/_static/board.png', payload
                ))
            self._write_file(f'{lang}/esp32/html/_static/empty.css', b'')
            self._write_file(f'{lang}/esp32/latex/build/manual.pdf', pdf)
        self._write_file('en/esp32/html/_static/tool.sh', payload, 0o644)
        self._write_file('zh_CN/esp32/html/_static/tool.sh', payload, 0o755)
        self._write_file('en/esp32/html/_sources/index.rst.txt', payload)
        existing_link = os.path.join(self.build_dir, 'zh_CN/esp32/html/_static/link.png')
        os.link(source_paths[2], existing_link)
        original_inodes = [os.stat(path).st_ino for path in source_paths]

        tarball, version_paths = build_doc_tarball('latest', 'abc123', self.build_dir)
        self.assertEqual(version_paths, [
            f'{lang}/latest/{target}'
            for lang in ('en', 'zh_CN') for target in ('esp32', 'esp32s3')
        ])
        self.assertEqual(len(set(original_inodes)), 4)
        self.assertEqual([os.stat(path).st_ino for path in source_paths], original_inodes)
        boards = [
            f'{lang}/latest/{target}/_static/board.png'
            for lang in ('en', 'zh_CN') for target in ('esp32', 'esp32s3')
        ]
        pdfs = [f'{lang}/latest/esp32/manual.pdf' for lang in ('en', 'zh_CN')]
        link = 'zh_CN/latest/esp32/_static/link.png'
        with tarfile.open(tarball, 'r:gz') as tf:
            members = {m.name: m for m in tf.getmembers()}
            self.assertFalse(any('/_sources' in name for name in members))
            self.assertTrue(members[boards[0]].isreg())
            for name in boards[1:] + [link]:
                self.assertTrue(members[name].islnk(), name)
                self.assertEqual(members[name].linkname, boards[0])
                self.assertEqual(members[name].size, 0)
            for name in boards:
                self.assertTrue(members[name].mode & stat.S_IWGRP)
            for lang in ('en', 'zh_CN'):
                self.assertTrue(members[f'{lang}/latest/esp32/_static/empty.css'].isreg())
            self.assertTrue(members['zh_CN/latest/esp32/_static/tool.sh'].isreg())
            self.assertTrue(members[pdfs[0]].isreg())
            self.assertTrue(members[pdfs[1]].islnk())
            self.assertEqual(members[pdfs[1]].linkname, pdfs[0])
            for name in pdfs:
                self.assertEqual(members[name].mode & 0o777, 0o644)

        with tempfile.TemporaryDirectory() as extract_dir:
            subprocess.run(['tar', '-zxf', tarball, '-C', extract_dir], check=True)
            for paths, content in ((boards + [link], payload), (pdfs, pdf)):
                extracted = [os.path.join(extract_dir, path) for path in paths]
                self.assertEqual(len({os.stat(path).st_ino for path in extracted}), 1)
                for path in extracted:
                    with open(path, 'rb') as f:
                        self.assertEqual(f.read(), content)

    def test_disable_deduplication_env(self):
        for lang in ('en', 'zh_CN'):
            self._write_file(f'{lang}/esp32/html/board.png', b'shared content')
        for value, expected_links in ((None, 1), ('', 1), ('0', 1), ('1', 0), ('false', 0), (' ', 0)):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop('DOCS_DEPLOY_DISABLE_DEDUPLICATE', None)
                else:
                    os.environ['DOCS_DEPLOY_DISABLE_DEDUPLICATE'] = value
                tarball, _ = build_doc_tarball('latest', 'abc123', self.build_dir)
                with tarfile.open(tarball, 'r:gz') as tf:
                    members = [m for m in tf.getmembers() if m.name.endswith('/board.png')]
                self.assertEqual(len(members), 2)
                self.assertEqual(sum(m.islnk() for m in members), expected_links)


if __name__ == '__main__':
    unittest.main()
