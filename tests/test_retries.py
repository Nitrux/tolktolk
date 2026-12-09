#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Exercise automatic retries without native translation models or Qt build tools."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool


class RetryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.model = Mock(side_effect=lambda text: text)
        self.models = Mock()
        self.models.ensure.return_value = self.model
        self.translations = tool.Translations(self.models)
        self.addCleanup(self.translations.db.close)

    def cache(self, source, result, context=''):
        self.translations.db.execute(
            'INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?)',
            ('es', context, source, result),
        )
        self.translations.db.commit()

    def ts(self, messages):
        path = self.root / 'messages_es.ts'
        root = ET.Element('TS', {'language': 'es'})
        context = ET.SubElement(root, 'context')
        ET.SubElement(context, 'name').text = 'Backend'
        for source, result, attributes in messages:
            message = ET.SubElement(context, 'message')
            ET.SubElement(message, 'source').text = source
            ET.SubElement(message, 'translation', attributes).text = result
        ET.ElementTree(root).write(path, encoding='utf-8')
        return path

    def test_cached_unchanged_prose_is_retried_and_replaced(self):
        self.cache('Container created', 'Container created')
        self.model.side_effect = lambda text: {
            'Container created': 'Container created', 'container created': 'Contenedor creado',
        }[text]
        self.assertEqual(self.translations.translate('Container created', 'es'), 'Contenedor creado')
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.translations.translate('Container created', 'es'), 'Contenedor creado')
        self.assertEqual(self.model.call_count, 2)

    def test_retry_keeps_protected_tokens(self):
        source = '<b>Container created</b> %L2 https://example.org/API'
        self.model.side_effect = lambda text: text.replace('container created', 'contenedor creado')
        result = self.translations.translate(source, 'es')
        self.assertEqual(result, '<b>contenedor creado</b> %L2 https://example.org/API')
        self.assertEqual(tool.PROTECTED.findall(result), tool.PROTECTED.findall(source))

    def test_case_only_changes_are_not_accepted_or_cached(self):
        self.cache('Container created', 'Container created')
        self.model.side_effect = str.lower
        with self.assertLogs(tool.LOGGER, level='WARNING') as logs:
            self.assertEqual(self.translations.translate('Container created', 'es'), 'Container created')
        self.assertIn('will retry', logs.output[0])
        self.assertEqual(self.model.call_count, 2)
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_names_acronyms_and_tokens_are_preserved(self):
        for source in ('AppFinder', 'Debian (Snapshot)', 'Visual Studio Code', 'IPC',
                       '%1h %2m', 'https://example.org/hello/world', '`flatpak install`'):
            with self.subTest(source=source):
                self.assertEqual(self.translations.translate(source, 'es'), source)
        self.assertEqual(self.model.call_count, 7)

    def test_technical_examples_are_not_retried_as_prose(self):
        literals = (
            '/path/to/libraries', '/path/to/container-home', '/boot/efi', '/var/lib',
            'linux/amd64', 'server.example.com/share', 'text/plain',
            'org.example.Application', 'org.example.Application.desktop',
            'nudge-osd --volume-up', 'init-package init-package-extra',
            'Accounts.refresh()', 'StaticArchive.isSupported(url)',
            'addCollection(name) / removeCollection(collectionId)',
            'PDFViewer.open(path) / nextPage() / previousPage() / goTo(destination)',
            'Document.search(page, text, caseSensitivity) / getText(rect, pageSize, page)',
            'Terminal.session / Terminal.kterminal', 'QMLTermWidget.font / colorScheme',
        )
        for source in literals:
            with self.subTest(source=source):
                self.assertEqual(self.translations.translate(source, 'es'), source)
        self.assertEqual(self.model.call_count, len(literals))

    def test_prose_around_technical_terms_is_still_detected(self):
        for source in ('Container started', 'OAuth 2 token endpoint', 'Date (newest)',
                       'DNS over HTTPS', 'Font antialiasing', 'IANA timezone',
                       'EPUB support is unavailable', '%1 terminal panes',
                       'MediaPlayer backend API', 'Maui.FlexSectionItem feedback',
                       'Use Accounts.refresh() to refresh accounts'):
            with self.subTest(source=source):
                self.assertTrue(tool.untranslated_prose(source, source, 'es'))

    def test_english_prose_does_not_need_retry(self):
        self.models.ensure.return_value = None
        self.assertEqual(self.translations.translate('Container created', 'en_US'), 'Container created')
        self.model.assert_not_called()
        self.assertIsNotNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_qt_retries_cached_machine_prose_and_preserves_existing_translations(self):
        path = self.ts([
            ('Container created', 'Container created', {}),
            ('Removing add-on', 'Quitando complemento', {}),
            ('Exit with parent process', 'Exit with parent process', {}),
            ('Debian (Snapshot)', 'Debian (Snapshot)', {}),
        ])
        self.cache('Container created', 'Container created', 'Backend\x04')
        self.model.side_effect = lambda text: text.replace('container created', 'Contenedor creado')
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 1)
        messages = ET.parse(path).findall('.//message')
        self.assertEqual([m.findtext('translation') for m in messages], [
            'Contenedor creado', 'Quitando complemento', 'Exit with parent process', 'Debian (Snapshot)',
        ])
        self.assertIn('Machine translated by TolkTolk.', messages[0].findtext('translatorcomment'))
        self.model.reset_mock()
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.model.assert_not_called()

    def test_qt_unresolved_entry_remains_unfinished_and_can_recover(self):
        path = self.ts([('Container created', '', {'type': 'unfinished'})])
        with self.assertLogs(tool.LOGGER, level='WARNING'):
            self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.assertEqual(ET.parse(path).find('.//translation').get('type'), 'unfinished')
        self.model.side_effect = lambda text: 'Contenedor creado'
        tool.translate_ts(path, 'es', self.translations)
        result = ET.parse(path).find('.//translation')
        self.assertEqual(result.text, 'Contenedor creado')
        self.assertIsNone(result.get('type'))

    def test_qt_marker_allows_retry_without_old_cache(self):
        path = self.ts([('Container created', 'Container created', {})])
        tree = ET.parse(path)
        ET.SubElement(tree.find('.//message'), 'translatorcomment').text = 'Machine translated by TolkTolk.'
        tree.write(path)
        self.model.side_effect = lambda text: 'Contenedor creado'
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 1)
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Contenedor creado')

    def test_qt_plural_retry_preserves_completed_forms(self):
        path = self.ts([('%n container created', None, {})])
        tree = ET.parse(path)
        message = tree.find('.//message')
        message.set('numerus', 'yes')
        translation = message.find('translation')
        ET.SubElement(translation, 'numerusform').text = '%n container created'
        ET.SubElement(translation, 'numerusform').text = '%n contenedores creados'
        tree.write(path)
        self.cache('%n container created', '%n container created', 'Backend\x04')
        self.model.side_effect = lambda text: text.replace('container created', 'contenedor creado')
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 1)
        result = ET.parse(path).find('.//translation')
        self.assertEqual([form.text for form in result], [
            '%n contenedor creado', '%n contenedores creados',
        ])
        self.assertIsNone(result.get('type'))

    def po(self, entries):
        catalog = tool.polib.POFile()
        catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8'}
        for entry in entries:
            catalog.append(entry)
        path = self.root / 'source.pot'
        catalog.save(str(path))
        return path

    def test_gettext_retries_machine_entries_and_preserves_other_entries(self):
        path = self.po([
            tool.polib.POEntry(msgid='Container created', msgstr='Container created',
                              tcomment='Machine translated by TolkTolk.'),
            tool.polib.POEntry(msgid='Exit with parent process', msgstr='Exit with parent process'),
            tool.polib.POEntry(msgid='Removing add-on', msgstr='Quitando complemento'),
        ])
        self.model.side_effect = lambda text: text.replace('container created', 'Contenedor creado')
        target = self.root / 'es.po'
        self.assertEqual(tool.translate_po(path, self.root / 'missing.po', target, 'es', self.translations), 1)
        catalog = tool.polib.pofile(str(target))
        self.assertEqual(catalog.find('Container created').msgstr, 'Contenedor creado')
        self.assertEqual(catalog.find('Exit with parent process').msgstr, 'Exit with parent process')
        self.assertEqual(catalog.find('Removing add-on').msgstr, 'Quitando complemento')

    def test_gettext_unresolved_entry_remains_fuzzy(self):
        path = self.po([tool.polib.POEntry(msgid='Container created')])
        target = self.root / 'es.po'
        with self.assertLogs(tool.LOGGER, level='WARNING'):
            self.assertEqual(tool.translate_po(
                path, self.root / 'missing.po', target, 'es', self.translations,
            ), 0)
        entry = tool.polib.pofile(str(target))[0]
        self.assertIn('fuzzy', entry.flags)
        self.assertFalse(entry.translated())
        self.assertEqual(entry.msgstr, 'Container created')

    def test_gettext_plural_retry_keeps_translated_forms(self):
        path = self.po([tool.polib.POEntry(
            msgid='%n container created', msgid_plural='%n containers created',
            msgstr_plural={0: '%n container created', 1: '%n contenedores creados'},
            tcomment='Machine translated by TolkTolk.',
        )])
        self.model.side_effect = lambda text: text.replace('container created', 'contenedor creado')
        target = self.root / 'es.po'
        tool.translate_po(path, self.root / 'missing.po', target, 'es', self.translations)
        entry = tool.polib.pofile(str(target))[0]
        self.assertEqual(entry.msgstr_plural, {0: '%n contenedor creado', 1: '%n contenedores creados'})
        self.assertNotIn('fuzzy', entry.flags)

    def test_gettext_single_form_language_discards_template_extra_forms(self):
        template = self.po([tool.polib.POEntry(
            msgid='%n file', msgid_plural='%n files', msgstr_plural={0: '', 1: ''},
        )])
        self.model.side_effect = lambda text: '%n 个文件'
        target = self.root / 'zh_CN.po'
        self.assertEqual(tool.translate_po(template, self.root / 'missing.po', target,
                                          'zh_CN', self.translations), 1)
        catalog = tool.polib.pofile(str(target))
        self.assertIn('nplurals=1', catalog.metadata['Plural-Forms'])
        self.assertEqual(catalog[0].msgstr_plural, {0: '%n 个文件'})
        tool.run(['msgfmt', '--check', '--check-format', '-o', self.root / 'zh_CN.mo', target])

    def test_gettext_completed_single_form_merge_preserves_manual_translation(self):
        template = self.po([tool.polib.POEntry(
            msgid='%n file', msgid_plural='%n files', msgstr_plural={0: '', 1: ''},
        )])
        existing = self.root / 'existing.po'
        catalog = tool.polib.pofile(str(template))
        catalog.metadata['Language'] = 'zh_CN'
        catalog.metadata['Plural-Forms'] = 'nplurals=1; plural=0;'
        catalog[0].msgstr_plural = {0: '%n 文件（人工翻译）', 1: '%n unused extra form'}
        catalog.save(str(existing))
        target = self.root / 'zh_CN.po'
        self.assertEqual(tool.translate_po(template, existing, target, 'zh_CN', self.translations), 0)
        self.assertEqual(tool.polib.pofile(str(target))[0].msgstr_plural,
                         {0: '%n 文件（人工翻译）'})
        self.model.assert_not_called()
        tool.run(['msgfmt', '--check', '--check-format', '-o', self.root / 'zh_CN.mo', target])

    def test_gettext_missing_target_plural_forms_are_created(self):
        template = self.po([tool.polib.POEntry(
            msgid='%n file', msgid_plural='%n files', msgstr_plural={0: '', 1: ''},
        )])
        self.model.side_effect = lambda text: '%n файл'
        target = self.root / 'ru.po'
        self.assertEqual(tool.translate_po(template, self.root / 'missing.po', target,
                                          'ru', self.translations), 1)
        self.assertEqual(tool.polib.pofile(str(target))[0].msgstr_plural,
                         {0: '%n файл', 1: '%n файл', 2: '%n файл'})
        tool.run(['msgfmt', '--check', '--check-format', '-o', self.root / 'ru.mo', target])


if __name__ == '__main__':
    unittest.main()
