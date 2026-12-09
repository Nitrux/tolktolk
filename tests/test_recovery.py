#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check deterministic formatting recovery and graceful interruption."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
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
        self.assertEqual(self.models.translate_context.call_count, 3)
        self.assertEqual(self.models.translate_context.call_args.args[0], 'actions')
        self.assertEqual(self.translations.translate('%1 actions', 'zh_CN'), '%1 操作菜单')
        self.assertEqual(self.models.translate_context.call_count, 3)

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
