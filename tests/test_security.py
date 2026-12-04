#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Regression tests for repository boundaries and untrusted model/catalog data."""

import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Security regressions exercise internal trust boundaries directly.
# pylint: disable=protected-access
from tolktolk import main, security  # pylint: disable=wrong-import-position


class _SecurityFixture(unittest.TestCase):
    """Provide isolated repository and cache fixtures for security checks."""

    def setUp(self):
        """Create isolated repository, cache, and external-file fixtures."""
        # The temporary directory spans setUp, the test, and tearDown.
        self.temporary = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        self.old_cache = main.CACHE
        main.CACHE = self.root / 'cache'

    def tearDown(self):
        """Restore the cache location and remove temporary fixtures."""
        main.CACHE = self.old_cache
        self.temporary.cleanup()


class FileSecurityTests(_SecurityFixture):
    """Exercise repository writes, source boundaries, and cache permissions."""

    def test_git_inspection_does_not_execute_repository_fsmonitor(self):
        """Listing repository sources must not execute a configured monitor command."""
        marker = self.outside / 'executed'
        script = self.repo / 'monitor.sh'
        script.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\nprintf "token\\0"\n')
        script.chmod(0o700)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        subprocess.run(
            ['git', '-C', str(self.repo), 'config', 'core.fsmonitor', str(script)], check=True
        )
        main.files_for(self.repo)
        main.expose_generated_files(self.repo, {self.repo / 'catalog.po': 'catalog'})
        self.assertFalse(marker.exists())

    def test_output_directory_symlink_cannot_escape_repository(self):
        """An untrusted output directory must not redirect writes elsewhere."""
        (self.repo / 'translations').symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            main.write(self.repo / 'translations/Translations.cmake', 'overwrite', root=self.repo)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_output_leaf_symlink_is_preserved(self):
        """Reject output links without overwriting their external targets."""
        victim = self.outside / 'victim'
        victim.write_text('original')
        link = self.repo / 'catalog.po'
        link.symlink_to(victim)
        with self.assertRaises(ValueError):
            main.write(link, 'overwrite', root=self.repo)
        self.assertEqual(victim.read_text(), 'original')
        self.assertTrue(link.is_symlink())

    def test_parent_swap_cannot_redirect_atomic_write(self):
        """Directory-relative I/O must reject a link inserted after path validation."""
        parent = self.repo / 'translations'
        parent.mkdir()
        checked = security.repository_path

        def swap(repo, path, **kwargs):
            """Replace the validated directory before the writer opens it."""
            result = checked(repo, path, **kwargs)
            parent.rmdir()
            parent.symlink_to(self.outside, target_is_directory=True)
            return result

        with patch.object(security, 'repository_path', side_effect=swap):
            with self.assertRaises(OSError):
                main.write(parent / 'catalog.po', 'overwrite', root=self.repo)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_unsafe_publish_does_not_write_other_outputs(self):
        """Validate all output paths before publishing any catalog."""
        (self.repo / 'po').symlink_to(self.outside, target_is_directory=True)
        outputs = {self.repo / 'safe.txt': 'safe', self.repo / 'po/unsafe.po': 'unsafe'}
        with self.assertRaises(ValueError):
            main._publish_catalogs(self.repo, ['es'], outputs, self.root)
        self.assertFalse((self.repo / 'safe.txt').exists())
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_atomic_write_keeps_mode_and_unchanged_timestamp(self):
        """Safe writes must retain existing permissions and idempotence."""
        path = self.repo / 'po/es/catalog.po'
        main.write(path, 'catalog')
        path.chmod(0o640)
        before = path.stat()
        main.write(path, 'catalog', root=self.repo)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        main.write(path, 'updated', root=self.repo)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(path.read_text(), 'updated')
        self.assertEqual(list(path.parent.glob('.tolktolk-*')), [])

    def test_external_source_symlink_is_rejected(self):
        """Source discovery must not read through a link outside the repository."""
        external = self.outside / 'private.cpp'
        external.write_text('i18n("private");')
        link = self.repo / 'source.cpp'
        link.symlink_to(external)
        with self.assertRaises(ValueError):
            security.repository_path(self.repo, link)

    def test_internal_source_symlink_remains_supported(self):
        """A read-only source link within the repository remains valid."""
        source = self.repo / 'source.cpp'
        source.write_text('i18n("public");')
        link = self.repo / 'linked.cpp'
        link.symlink_to(source)
        self.assertEqual(security.repository_path(self.repo, link).read_text(), source.read_text())

    def test_newline_source_name_cannot_inject_file_list_entries(self):
        """A filename must not inject another path into xgettext's line-based list."""
        source = Path('normal.cpp\n' + str(self.outside / 'secret.cpp'))
        with self.assertRaises(ValueError):
            main.extract_gettext(self.repo, [source], self.root / 'catalog.pot', 'example')

    def test_symlinked_lock_does_not_truncate_target(self):
        """Opening a malicious run.lock must leave its target intact."""
        main.CACHE.mkdir()
        victim = self.outside / 'victim'
        victim.write_text('original')
        (main.CACHE / 'run.lock').symlink_to(victim)
        with self.assertRaises(OSError):
            with main.lock():
                self.fail('A symlinked lock must not be acquired')
        self.assertEqual(victim.read_text(), 'original')

    def test_cache_root_and_database_symlinks_are_rejected(self):
        """Do not create cache or SQLite data through user-supplied links."""
        main.CACHE.symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            with main.lock():
                self.fail('A symlinked cache root must not be used')
        self.assertEqual(list(self.outside.iterdir()), [])
        main.CACHE.unlink()
        main.CACHE.mkdir()
        victim = self.outside / 'database'
        victim.write_text('original')
        (main.CACHE / 'translations-v2.sqlite3').symlink_to(victim)
        with self.assertRaises(ValueError):
            main.Translations(None)
        self.assertEqual(victim.read_text(), 'original')

    def test_preexisting_cache_is_made_private(self):
        """Restrict cache data left readable by previous versions."""
        main.CACHE.mkdir(mode=0o755)
        main.CACHE.chmod(0o755)
        security.cache_directory(main.CACHE)
        self.assertEqual(stat.S_IMODE(main.CACHE.stat().st_mode), 0o700)

    def test_writable_cache_root_is_rejected(self):
        """A shared writable cache must not be accepted for trusted model data."""
        main.CACHE.mkdir()
        main.CACHE.chmod(0o777)
        with self.assertRaises(ValueError):
            with main.lock():
                self.fail('An externally writable cache must not be used')


class ModelSecurityTests(_SecurityFixture):
    """Exercise untrusted network responses, archives, and Qt catalogs."""

    def test_http_redirect_is_rejected_before_opening(self):
        """An HTTPS model URL must not downgrade its redirected connection."""
        handler = security.HTTPSRedirectHandler()
        request = urllib.request.Request('https://example.org/model')
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(request, None, 302, 'Found', {}, 'http://example.org/model')
        redirected = handler.redirect_request(
            request, None, 302, 'Found', {}, 'https://cdn.example.org/model'
        )
        self.assertEqual(redirected.full_url, 'https://cdn.example.org/model')

    def test_non_https_urls_are_rejected_before_network_access(self):
        """Local files and other protocols must never be treated as model downloads."""
        with patch.object(security.urllib.request, 'build_opener') as opener:
            for url in [
                'file:///etc/passwd',
                'http://example.org/model',
                'ftp://example.org/model',
            ]:
                with self.subTest(url=url), self.assertRaises(urllib.error.URLError):
                    security.open_https(url, timeout=1)
            opener.assert_not_called()

    def test_download_size_limits_are_enforced(self):
        """Oversized responses must fail before their excess bytes reach disk."""
        output = io.BytesIO()
        security.copy_limited(io.BytesIO(b'1234'), output, 4)
        self.assertEqual(output.getvalue(), b'1234')
        with self.assertRaises(ValueError):
            security.copy_limited(io.BytesIO(b'12345'), io.BytesIO(), 4)
        package = {'links': ['https://example.org/model']}
        with patch.object(security, 'MAX_MODEL_BYTES', 4):
            with patch.object(security, 'open_https', return_value=io.BytesIO(b'12345')):
                with self.assertRaises(ValueError):
                    main._download_model(package, 'es', self.root)

    def _archive(self, special=False):
        """Create a small model archive with optional symbolic-link metadata."""
        archive = self.root / 'model.zip'
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as model:
            model.writestr(
                'package/metadata.json', json.dumps({'from_code': 'en', 'to_code': 'es'})
            )
            model.writestr('package/model/model.bin', b'\0' * 1024)
            if special:
                link = zipfile.ZipInfo('package/symlink')
                link.external_attr = (stat.S_IFLNK | 0o777) << 16
                model.writestr(link, '../../outside')
        return archive

    def test_zip_bomb_and_special_files_are_rejected_before_extraction(self):
        """Reject over-budget expansion, too many entries, and special files."""
        archive = self._archive()
        unpacked = self.root / 'unpacked'
        with patch.object(security, 'MAX_UNPACKED_BYTES', 100):
            with self.assertRaises(ValueError):
                main._unpack_model(archive, unpacked, 'es', 'es')
        self.assertFalse(unpacked.exists())
        with patch.object(security, 'MAX_ARCHIVE_FILES', 1):
            with self.assertRaises(ValueError):
                main._unpack_model(archive, unpacked, 'es', 'es')
        self.assertFalse(unpacked.exists())
        with self.assertRaises(ValueError):
            main._unpack_model(self._archive(special=True), unpacked, 'es', 'es')
        self.assertFalse(unpacked.exists())

    def test_valid_model_archive_remains_supported(self):
        """A normal model package still unpacks with its required metadata."""
        unpacked = self.root / 'unpacked'
        main._unpack_model(self._archive(), unpacked, 'es', 'es')
        self.assertTrue((unpacked / 'package/model/model.bin').is_file())

    def test_entity_bearing_catalog_is_rejected(self):
        """Reject entity declarations rather than expanding attacker-controlled XML."""
        catalog = self.root / 'messages_es.ts'
        catalog.write_text('''<!DOCTYPE TS [<!ENTITY injected "untrusted">]>
<TS language="es"><context><name>Main</name><message>
<source>&injected;</source><translation type="unfinished"/>
</message></context></TS>''')
        before = catalog.read_bytes()
        with self.assertRaises(ValueError):
            main.translate_ts(catalog, 'es', None)
        self.assertEqual(catalog.read_bytes(), before)

    def test_standard_qt_doctype_remains_supported(self):
        """Qt's ordinary entity-free DOCTYPE must remain compatible."""
        catalog = self.root / 'messages_es.ts'
        catalog.write_text('''<!DOCTYPE TS><TS language="es"><context><name>Main</name>
<message><source>Hello</source><translation>Hola</translation></message>
</context></TS>''')
        self.assertEqual(main.translate_ts(catalog, 'es', None), 0)


if __name__ == '__main__':
    unittest.main()
