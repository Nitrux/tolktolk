#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""Exercise non-Maui gettext extraction and existing native catalog installation."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from tolktolk import main as tool


class NativeGettextTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repo = Path(self.temporary.name) / 'application'
        self.repo.mkdir()
        tool.run(['git', 'init', '-q', self.repo])
        (self.repo / 'CMakeLists.txt').write_text('project(example LANGUAGES CXX)\nfind_package(Intl)\n')
        (self.repo / 'main.cpp').write_text('''
#define N_(message) message
void f() {
    bindtextdomain("example", "/usr/share/locale");
    dgettext("example", "Open");
    dngettext("example", "one file", "many files", count);
    dgettext("other", "Foreign message");
    notify("normal", "icon", N_("Capture saved"), N_("Saved to: %1"));
    translated(choice ? N_("Open Pix") : N_("Open Clip"));
    translatedPluralFormat("Starts in %1 second", "Starts in %1 seconds", count);
}
''')

    def test_native_domain_detection_and_message_extraction(self):
        inspected = tool.inspect_repo(self.repo)
        # Explicit runtime domains take precedence over the repository name.
        self.assertEqual(inspected[1], ['example'])
        self.assertEqual(inspected[2:], (True, False))
        pot = Path(self.temporary.name) / 'example.pot'
        tool.extract_gettext(self.repo, inspected[0], pot, 'example')
        catalog = tool.polib.pofile(str(pot))
        self.assertEqual({entry.msgid for entry in catalog}, {
            'Open', 'one file', 'Capture saved', 'Saved to: %1',
            'Open Pix', 'Open Clip', 'Starts in %1 second',
        })
        self.assertEqual(catalog.find('one file').msgid_plural, 'many files')
        self.assertEqual(catalog.find('Starts in %1 second').msgid_plural, 'Starts in %1 seconds')

    def test_existing_native_mo_install_path_is_preserved(self):
        inspected = tool.inspect_repo(self.repo)
        native_mo = self.repo / 'po/es/LC_MESSAGES/example.mo'
        native_mo.parent.mkdir(parents=True)
        native_mo.write_bytes(b'old catalog')
        stage = Path(self.temporary.name) / 'stage'
        stage.mkdir()
        def translate(template, existing, destination, language, translations):
            catalog = tool.polib.pofile(str(template))
            catalog.metadata.update({'Language': language, 'Plural-Forms': 'nplurals=2; plural=(n != 1);'})
            for entry in catalog:
                if entry.msgid_plural:
                    entry.msgstr_plural = {0: entry.msgid, 1: entry.msgid_plural}
                else:
                    entry.msgstr = entry.msgid
            catalog.save(str(destination))
            return len(catalog)
        from unittest.mock import patch
        with patch.object(tool, 'translate_po', side_effect=translate):
            outputs = tool._gettext_catalogs(self.repo, ['es'], Mock(), inspected, stage)
        self.assertIn(native_mo, outputs)
        self.assertNotIn(self.repo / 'translations/locale/es/LC_MESSAGES/example.mo', outputs)
        self.assertTrue(outputs[native_mo].read_bytes())


if __name__ == '__main__':
    unittest.main()
