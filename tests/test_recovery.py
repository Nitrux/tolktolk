#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check deterministic formatting recovery and graceful interruption."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels


class Models:
    contextual = True
    identity = 'recovery-test-model'
    batch_size = 8

    def __init__(self):
        self.translate_context = Mock(return_value='Übersetzung')
        self.batched = Mock(return_value=['Laufzeitumgebung', 'Öffnen'])

    def ensure(self, language):
        return self

    def batches(self, items):
        return ContextualModels.batches(self, items)

    def translate_batch(self, items, language):
        return self.batched(items, language)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'appfinder'
        self.repo.mkdir()
        (self.repo / 'main.cpp').write_text(
            'KAboutData about(QStringLiteral("appfinder"),\n'
            '                 i18n("AppFinder"), QStringLiteral("1.0"));\n'
        )
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.models = Models()
        self.translations = tool.Translations(self.models)
        self.addCleanup(self.translations.db.close)
        self.translations.set_repository(self.repo, [Path('main.cpp')])

    def test_product_display_name_is_preserved_without_inference(self):
        self.models.translate_context.return_value = 'README text\nMore README text'
        self.assertEqual(self.translations.translate('AppFinder', 'de'), 'AppFinder')
        self.models.translate_context.assert_not_called()

    def test_owned_completed_translation_of_product_name_needs_refresh(self):
        marker = self.translations.machine_comment('', [('AppFinder', 'de', '', 'Anwendungsfinder')])
        self.assertTrue(self.translations.needs_refresh('AppFinder', 'Anwendungsfinder', 'de', '', marker))
        self.assertFalse(self.translations.needs_refresh('AppFinder', 'Manuell geändert', 'de', '', marker))

    def test_interrupted_catalog_translation_does_not_publish_partial_file(self):
        path = self.root / 'es.ts'
        path.write_text('<TS><context><name>Main</name><message><source>Runtime</source>'
                        '<translation type="unfinished" /></message></context></TS>')
        before = path.read_bytes()
        self.models.translate_context.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            tool.translate_ts(path, 'es', self.translations)
        self.assertEqual(path.read_bytes(), before)
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_branding_is_excluded_from_batch_requests(self):
        self.translations.prefetch([('AppFinder', 'Details'), ('Runtime', 'Details'), ('Open', 'Details')], 'de')
        self.assertEqual([item[0] for item in self.models.batched.call_args.args[0]], ['Runtime', 'Open'])

    def test_repository_name_alone_does_not_make_ui_text_a_brand(self):
        (self.repo / 'main.cpp').write_text('text: qsTr("AppFinder")\n')
        self.translations.set_repository(self.repo, [Path('main.cpp')])
        self.assertEqual(self.translations.translate('AppFinder', 'de'), 'Übersetzung')
        self.models.translate_context.assert_called_once()

    def test_missing_chinese_placeholder_is_restored_after_full_retries(self):
        self.models.translate_context.return_value = '操作菜单'
        self.assertEqual(self.translations.translate('%1 actions', 'zh_CN'), '%1 操作菜单')
        self.assertEqual(self.models.translate_context.call_count, 2)
        self.assertEqual(self.models.translate_context.call_args.args[0], '%1 actions')
        self.assertEqual(self.translations.translate('%1 actions', 'zh_CN'), '%1 操作菜单')
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_lock_screen_error_keeps_dynamic_error_placeholder(self):
        source = '%1. Try again or cancel to return to the lock screen.'
        self.models.translate_context.return_value = '请重试或取消以返回锁屏。'
        result = self.translations.translate(source, 'zh_CN')
        self.assertTrue(result.startswith('%1. '))
        self.assertEqual(tool.PROTECTED.findall(result), ['%1'])
        self.assertIn('请重试', result)

    def test_final_fragment_cannot_add_unexpected_tokens(self):
        self.models.translate_context.return_value = 'Contenedor |'
        with self.assertRaisesRegex(ValueError, 'expected.*received'):
            self.translations.translate('Container %1', 'es')
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_added_code_quotes_around_source_identifier_are_removed(self):
        source = 'Desktop-file basename ending in .desktop for menu integration.'
        self.models.translate_context.return_value = '以 `.desktop` 结尾的桌面文件基本名称，用于菜单集成。'
        expected = '以 .desktop 结尾的桌面文件基本名称，用于菜单集成。'
        self.assertEqual(self.translations.translate(source, 'zh_CN'), expected)
        self.models.translate_context.assert_called_once()
        self.assertEqual(self.translations.translate(source, 'zh_CN'), expected)
        self.models.translate_context.assert_called_once()

    def test_added_code_quotes_are_normalized_before_batch_validation(self):
        source = 'Desktop-file basename ending in .desktop for menu integration.'
        self.models.batched.return_value = ['以 `.desktop` 结尾的名称。', '打开']
        self.translations.prefetch([(source, 'Details'), ('Open', 'Details')], 'zh_CN')
        self.assertEqual(self.translations.translate(source, 'zh_CN', 'Details'), '以 .desktop 结尾的名称。')
        self.models.translate_context.assert_not_called()

    def test_original_code_quotes_and_unmatched_identifiers_remain_protected(self):
        source = 'Open `.desktop` files with %1.'
        result = '用 %1 打开 `.desktop` 文件。'
        self.assertEqual(tool.normalize_formatting(source, result), result)
        self.assertFalse(tool.invalid_translation(source, result))
        changed = '用 %1 打开 `.service` 文件。'
        self.assertEqual(tool.normalize_formatting(source, changed), changed)
        self.assertTrue(tool.invalid_translation(source, changed))
        plain = 'Open .desktop files.'
        unrelated = '打开 `.service` 文件。'
        self.assertEqual(tool.normalize_formatting(plain, unrelated), unrelated)
        self.assertTrue(tool.invalid_translation(plain, unrelated))

    def test_qt_duration_placeholders_do_not_consume_unit_letters(self):
        self.assertEqual(tool.PROTECTED.findall('%1d %2h'), ['%1', '%2'])
        self.assertEqual(tool.PROTECTED.findall('%1T %2A'), ['%1', '%2'])
        self.models.translate_context.return_value = '%1天 %2小时'
        self.assertEqual(self.translations.translate('%1d %2h', 'zh_CN'), '%1天 %2小时')

    def test_dropped_leading_duration_quantity_is_restored_without_splitting_units(self):
        self.models.translate_context.return_value = '天%2小时'
        self.assertEqual(self.translations.translate('%1d %2h', 'zh_CN'), '%1天%2小时')
        self.assertEqual(self.models.translate_context.call_count, 2)
        self.assertEqual(self.models.translate_context.call_args.args[0], '%1d %2h')

    def test_literal_percentages_are_not_printf_tokens(self):
        source = 'Scale GTK text from 50% to 300%.'
        self.assertEqual(tool.PROTECTED.findall(source), ['%', '%'])
        self.models.translate_context.return_value = 'Escalar el texto GTK del 50% al 300%.'
        self.assertEqual(self.translations.translate(source, 'es'), self.models.translate_context.return_value)
        self.assertEqual(tool.PROTECTED.findall('%s %.2f %02d %1$s %%'),
                         ['%s', '%.2f', '%02d', '%1$s', '%%'])

    def test_punctuation_only_strings_do_not_reach_model_or_batch(self):
        self.assertEqual(self.translations.translate(', ', 'zh_CN'), ', ')
        self.translations.prefetch([(', ', 'Details')], 'zh_CN')
        self.models.translate_context.assert_not_called()
        self.models.batched.assert_not_called()

    def test_fragment_retries_without_source_snippets_if_context_leaks_tokens(self):
        source = "A file named '%1' already exists!\n This action will overwrite '%1'."
        def translate(text, language, reference, **kwargs):
            data = json.loads(reference)
            if not data.get('fragment_instruction'):
                return "文件 %1 %1\n覆盖 %1 %1"
            return {'A file named': '名为', "' already exists!": "' 的文件已存在！",
                    'This action will overwrite': '此操作将覆盖', "'.": "'。"}.get(text, '文件')
        self.models.translate_context.side_effect = translate
        result = self.translations.translate(source, 'zh_CN')
        self.assertEqual(tool.PROTECTED.findall(result), ['%1', '\n', '%1'])
        self.assertTrue(any('fragment_instruction' in call.args[2]
                            for call in self.models.translate_context.call_args_list))

    def test_invalid_xml_cache_is_bypassed_and_full_response_retried(self):
        source = 'The selected archive format is not supported.'
        key = self.translations.cache_context(source, 'de', '')
        self.translations.db.execute('INSERT INTO translations VALUES (?, ?, ?, ?)',
                                     ('de', key, source, 'ArchiverPage\x04'))
        self.models.translate_context.side_effect = ['ArchiverPage\x04', 'Das Archivformat wird nicht unterstützt.']
        self.assertEqual(self.translations.translate(source, 'de'), 'Das Archivformat wird nicht unterstützt.')
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_invalid_xml_batch_results_are_not_cached(self):
        self.models.batched.return_value = ['ArchiverPage\x04', 'Öffnen']
        self.translations.prefetch([('Runtime', 'Details'), ('Open', 'Details')], 'de')
        self.assertEqual(self.translations.translate('Runtime', 'de', 'Details'), 'Übersetzung')
        self.models.translate_context.assert_called_once()
        self.assertEqual(self.translations.translate('Open', 'de', 'Details'), 'Öffnen')

    def test_bad_qt_entry_remains_unfinished_and_other_entries_continue(self):
        path = self.root / 'messages.ts'
        path.write_text('<TS><context><name>Details</name>'
                        '<message><source>Broken entry</source><translation type="unfinished"/></message>'
                        '<message><source>Good entry</source><translation type="unfinished"/></message>'
                        '</context></TS>')
        self.models.batch_size = 1
        self.models.translate_context.side_effect = lambda text, *a, **k: (
            'ArchiverPage\x04' if text == 'Broken entry' else 'Guter Eintrag')
        with self.assertLogs(tool.LOGGER, level='WARNING'):
            self.assertEqual(tool.translate_ts(path, 'de', self.translations), 1)
        messages = ET.parse(path).findall('.//message')
        self.assertEqual(messages[0].find('translation').get('type'), 'unfinished')
        self.assertEqual(messages[0].findtext('translation'), 'Broken entry')
        self.assertEqual(messages[1].findtext('translation'), 'Guter Eintrag')
        self.assertIsNone(self.translations.db.execute(
            'SELECT result FROM translations WHERE source=?', ('Broken entry',)).fetchone())

    def test_bad_gettext_entry_remains_fuzzy_and_other_entries_continue(self):
        template = self.root / 'messages.pot'
        catalog = tool.polib.POFile()
        catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8'}
        for source in ['Broken entry', 'Good entry']:
            catalog.append(tool.polib.POEntry(msgid=source, msgstr=''))
        catalog.save(str(template))
        self.models.batch_size = 1
        self.models.translate_context.side_effect = lambda text, *a, **k: (
            'Ausgabe |' if text == 'Broken entry' else 'Guter Eintrag')
        output = self.root / 'de.po'
        with self.assertLogs(tool.LOGGER, level='WARNING'):
            self.assertEqual(tool.translate_po(template, self.root / 'missing.po', output,
                                                'de', self.translations), 1)
        translated = tool.polib.pofile(str(output))
        self.assertIn('fuzzy', translated.find('Broken entry').flags)
        self.assertEqual(translated.find('Good entry').msgstr, 'Guter Eintrag')

    def test_api_example_lists_are_preserved_without_model_requests(self):
        examples = [
            'CompressedFile.openDir(path) / goUp() / goToRoot()',
            'CompressedFile.extract(where, directory)',
            'Document.search(page, text, caseSensitivity) / getText(rect, pageSize, page)',
            'addCollection(name) / removeCollection(collectionId)',
            'Accounts.saveCalDavAccount(account) / removeCalDavAccount(url)',
            'PicInfoModel.editTag(tag, value) / removeTag(tag)',
        ]
        for source in examples:
            with self.subTest(source=source):
                self.assertEqual(self.translations.translate(source, 'it'), source)
        self.translations.prefetch([(source, 'API') for source in examples], 'de')
        self.models.translate_context.assert_not_called()
        self.models.batched.assert_not_called()

    def test_prose_around_code_references_is_translated_with_identifiers_intact(self):
        source = 'QIODevice::Append is not supported for GZIP'
        self.assertEqual(tool.PROTECTED.findall(source), ['QIODevice::Append'])
        self.models.translate_context.return_value = 'QIODevice::Append n’est pas pris en charge pour GZIP'
        self.assertEqual(self.translations.translate(source, 'fr'), self.models.translate_context.return_value)
        self.assertTrue(tool.invalid_translation(source, 'DAQDevice::Append n’est pas pris en charge pour GZIP'))
        source = 'Use TextField for short, editable values.'
        self.models.translate_context.return_value = 'Utilisez TextField pour les valeurs courtes et modifiables.'
        self.assertEqual(self.translations.translate(source, 'fr'), self.models.translate_context.return_value)
        self.assertTrue(tool.invalid_translation(source, 'Utilisez <Field> pour les valeurs courtes.'))
        self.assertFalse(tool.invalid_translation(source, '使用TextField输入较短的可编辑值。'))
        self.assertFalse(tool.invalid_translation('QIODevice::Append is not supported for GZIP',
                                                 'GZIP不支持QIODevice::Append。'))

    def test_repeated_backticks_only_normalize_verbatim_source_terms(self):
        source = 'Use Workspace Settings to synchronize window border colors and Vicinae with your theme.'
        result = 'Utilisez ``Workspace Settings`` pour synchroniser les couleurs et ``Vicinae`` avec votre thème.'
        normalized = tool.normalize_formatting(source, result)
        self.assertNotIn('`', normalized)
        self.assertFalse(tool.invalid_translation(source, normalized))
        self.assertEqual(tool.normalize_formatting('Use `TextField`.', 'Utilisez ``TextField``.'),
                         'Utilisez `TextField`.')
        bad = 'Utilisez ``DifferentField``.'
        self.assertEqual(tool.normalize_formatting('Use TextField.', bad), bad)

    def test_repair_includes_exact_allowed_tokens_for_unexpected_percentage(self):
        source = 'Power saver at or below'
        self.models.translate_context.side_effect = ['Economia de energia abaixo de %', 'Economia de energia quando igual ou inferior a']
        self.assertEqual(self.translations.translate(source, 'pt_BR'), 'Economia de energia quando igual ou inferior a')
        reference = json.loads(self.models.translate_context.call_args.args[2])
        self.assertEqual(reference['formatting_constraints']['required_tokens'], [])
        self.assertTrue(self.models.translate_context.call_args.kwargs['repair'])

    def test_parenthetical_plural_words_are_not_mistaken_for_api_calls(self):
        for source in ['file(s)', '%n file(s)', 'Status(es)']:
            with self.subTest(source=source):
                self.assertIsNone(tool.CODE_TOKENS.search(source))
        self.models.translate_context.return_value = '%n archivo(s)'
        self.assertEqual(self.translations.translate('%n file(s)', 'es'), '%n archivo(s)')
        self.models.translate_context.assert_called_once()

    def test_entrypoint_returns_interrupt_status_without_traceback(self):
        errors = io.StringIO()
        with patch.object(tool, 'main', side_effect=KeyboardInterrupt), \
                patch.object(tool, 'configure_logging'), redirect_stderr(errors), \
                self.assertLogs(tool.LOGGER, level='INFO') as logs:
            self.assertEqual(tool.entrypoint(), 130)
        self.assertIn('Translation interrupted.', logs.output[0])
        self.assertEqual(errors.getvalue(), '')

    def test_interrupt_during_cleanup_kills_owned_server_and_closes_log(self):
        model = ContextualModels(self.root / 'other-cache')
        process = Mock()
        process.wait.side_effect = [KeyboardInterrupt(), 0]
        model.process = process
        log = io.BytesIO()
        model.log = log
        with self.assertRaises(KeyboardInterrupt):
            model.close()
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertTrue(log.closed)
        self.assertIsNone(model.process)

    def test_hung_server_is_killed_after_shutdown_timeout(self):
        model = ContextualModels(self.root / 'other-cache')
        process = Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('server', 10), 0]
        model.process = process
        model.log = io.BytesIO()
        model.close()
        process.kill.assert_called_once()
        self.assertIsNone(model.process)
        self.assertIsNone(model.log)


if __name__ == '__main__':
    unittest.main()
