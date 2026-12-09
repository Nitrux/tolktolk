#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

import gettext
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool


class Models:
    def ensure(self, language):
        return lambda source: {'Hello': 'Hola', 'Open': 'Abrir', 'Move': 'Mover',
                               'file': 'archivo', 'files': 'archivos'}.get(source, source.replace('Open', 'Abrir'))


class TranslationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.previous_cache = tool.CACHE
        tool.CACHE = self.root / 'cache'
        self.repo = self.root / 'application'
        self.repo.mkdir()
        tool.run(['git', 'init', '-q', self.repo])
        (self.repo / 'CMakeLists.txt').write_text('project(example)\nfind_package(MauiKit4 REQUIRED)\n')
        (self.repo / 'main.cpp').write_text('''
#include <KLocalizedString>
void f() {
    KLocalizedString::setApplicationDomain("example");
    i18n("Open");
    i18nc("verb", "Move");
    i18np("%1 file", "%1 files", 2);
    i18nd("another-framework", "External framework string");
}
''')
        (self.repo / 'Main.qml').write_text('''import QtQuick
Item {
    property string greeting: qsTr("Hello")
    property string count: qsTr("%n file(s)", "", 2)
    property string protectedText: qsTr("<b>Open</b> %1\\nhttps://nxos.org")
}
''')
        self.translations = tool.Translations(Models())

    def tearDown(self):
        self.translations.db.close()
        tool.CACHE = self.previous_cache
        self.temporary.cleanup()

    def test_user_configuration_relative_paths(self):
        path = self.root / 'config.json'
        path.write_text(tool.json.dumps({
            'languages': ['es'],
            'repositories': ['application', str(self.repo)],
        }))
        languages, repositories = tool.configuration(path)
        self.assertEqual(languages, ['es'])
        self.assertEqual(repositories, [self.repo.resolve()])

    def test_both_catalogs_runtime_and_repeatability(self):
        po = self.repo / 'po/es/example.po'
        po.parent.mkdir(parents=True)
        po.write_text('msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=UTF-8\\n"\n\nmsgid "Open"\nmsgstr "Traducción humana"\n')
        existing_ts = self.repo / 'old_es.ts'
        existing_ts.write_text('<TS language="es"><context><name>Main</name><message><source>Hello</source><translation>Saludo humano</translation></message></context></TS>')
        inspected = tool.inspect_repo(self.repo)
        self.assertEqual(inspected[1], ['example'])
        tool.generate(self.repo, ['es'], self.translations, inspected)
        catalog = tool.polib.pofile(str(po))
        self.assertEqual(catalog.find('Open').msgstr, 'Traducción humana')
        self.assertIsNone(catalog.find('External framework string'))
        self.assertEqual(catalog.find('Move', msgctxt='verb').msgstr, 'Mover')
        self.assertTrue(all(entry.translated() for entry in catalog if not entry.obsolete))
        with (self.repo / 'translations/locale/es/LC_MESSAGES/example.mo').open('rb') as stream:
            runtime = gettext.GNUTranslations(stream)
        self.assertEqual(runtime.gettext('Open'), 'Traducción humana')
        self.assertIn('%1', runtime.ngettext('%1 file', '%1 files', 2))
        from PySide6.QtCore import QCoreApplication, QTranslator
        application = QCoreApplication.instance() or QCoreApplication([])
        translator = QTranslator()
        self.assertTrue(translator.load(str(self.repo / 'translations/qt/messages_es.qm')))
        application.installTranslator(translator)
        self.assertEqual(QCoreApplication.translate('Main', 'Hello'), 'Saludo humano')
        self.assertIn('2', QCoreApplication.translate('Main', '%n file(s)', '', 2))
        application.removeTranslator(translator)
        before = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob('*') if p.is_file() and '.git' not in p.parts}
        tool.generate(self.repo, ['es'], self.translations, tool.inspect_repo(self.repo))
        after = {p.relative_to(self.repo): p.read_bytes() for p in self.repo.rglob('*') if p.is_file() and '.git' not in p.parts}
        self.assertEqual(before, after)
        self.assertEqual((self.repo / 'CMakeLists.txt').read_text().count(tool.INCLUDE), 1)
        tool.run(['git', 'diff', '--check'], cwd=self.repo)

    def test_debian_changelog_preserves_conventions(self):
        path = self.repo / 'debian/changelog'
        path.parent.mkdir()
        previous = ('example (1.2.3-4) unstable; urgency=medium\n\n'
                    '  * Existing changes.\n\n'
                    ' -- Example Maintainer <example@example.org>  Fri, 04 Dec 2026 10:00:00 -0600\n')
        path.write_text(previous)
        tool.generate(self.repo, ['es'], self.translations, tool.inspect_repo(self.repo))
        updated = path.read_text()
        self.assertTrue(updated.startswith('example (1.2.3-5) unstable; urgency=medium\n'))
        self.assertTrue(updated.endswith(previous))
        tool.generate(self.repo, ['es'], self.translations, tool.inspect_repo(self.repo))
        self.assertEqual(path.read_text(), updated)

    def test_generated_build_inputs_are_not_ignored(self):
        (self.repo / '.gitignore').write_text('*.cmake\n*.qm\n*.mo\n')
        tool.generate(self.repo, ['es'], self.translations, tool.inspect_repo(self.repo))
        result = tool.run(['git', 'status', '--short', '--untracked-files=all'], cwd=self.repo)
        self.assertIn('translations/Translations.cmake', result)
        self.assertIn('translations/qt/messages_es.qm', result)
        self.assertIn('translations/locale/es/LC_MESSAGES/example.mo', result)

    def test_immutable_tokens_and_cached_translation(self):
        source = '&Open <b>%1</b> %n %L2 %.2f {name}\nhttps://nxos.org &amp;'
        result = self.translations.translate(source, 'es')
        self.assertEqual(tool.Counter(tool.PROTECTED.findall(source)), tool.Counter(tool.PROTECTED.findall(result)))
        self.assertIn('Abrir', result)
        self.assertEqual(self.translations.translate(source, 'es'), result)

    def test_literal_ampersand_translation(self):
        source = 'Graphics & Photography'
        for candidate in ('Gráficos &Fotografía', 'Gráficos y Fotografía'):
            def translate(text):
                return {
                    source: candidate, 'Graphics': 'Gráficos', 'Photography': 'Fotografía',
                }[text]

            with self.subTest(candidate=candidate), patch.object(
                self.translations.models, 'ensure', return_value=translate,
            ):
                self.translations.db.execute('DELETE FROM translations')
                result = self.translations.translate(source, 'es')
                expected = candidate if '&' in candidate else 'Gráficos & Fotografía'
                self.assertEqual(result, expected)
                self.assertEqual(self.translations.translate(source, 'es'), expected)
                self.assertEqual(tool.PROTECTED.findall(result), ['&'])

    def test_failed_compilation_does_not_publish(self):
        inspected = tool.inspect_repo(self.repo)
        original = tool.run
        def fail(arguments, **kwargs):
            if str(arguments[0]).endswith('lrelease'):
                raise RuntimeError('Simulated compiler failure')
            return original(arguments, **kwargs)
        tool.run = fail
        try:
            with self.assertRaisesRegex(RuntimeError, 'Simulated'):
                tool.generate(self.repo, ['es'], self.translations, inspected)
        finally:
            tool.run = original
        self.assertFalse((self.repo / 'po').exists())
        self.assertFalse((self.repo / 'translations').exists())
        self.assertNotIn(tool.INCLUDE, (self.repo / 'CMakeLists.txt').read_text())


if __name__ == '__main__':
    unittest.main()
