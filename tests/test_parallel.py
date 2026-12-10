#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check independent inference concurrency, cache writes, and interruption."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels, inference_options


class Models:
    contextual = True
    identity = 'parallel-test-model'
    batch_size = 1
    parallel_requests = 2

    def __init__(self):
        self.values = {'Runtime': 'Entorno de ejecución', 'Application': 'Aplicación',
                       'Open': 'Abrir', 'Container %1': 'Contenedor %1'}
        self.ensure = Mock(return_value=self)
        self.translate_context = Mock(side_effect=lambda source, *a, **k: self.values[source])
        self.translate_batch = Mock(side_effect=AssertionError('Unexpected combined model request'))
        self.close = Mock()


class ParallelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.models = Models()
        self.translations = tool.Translations(self.models)
        self.addCleanup(self.translations.db.close)
        self.requests = [(source, 'Details') for source in self.models.values]

    def test_requests_overlap_with_bounded_concurrency_and_keep_source_mapping(self):
        barrier = threading.Barrier(2, timeout=5)
        lock = threading.Lock()
        active = peak = 0
        thread_ids = set()
        def translate(source, *args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                thread_ids.add(threading.get_ident())
            try:
                barrier.wait()
                return self.models.values[source]
            finally:
                with lock:
                    active -= 1
        self.models.translate_context.side_effect = translate
        self.translations.prefetch(self.requests, 'es')
        self.assertEqual(peak, 2)
        self.assertNotIn(threading.get_ident(), thread_ids)
        self.assertEqual(self.models.translate_context.call_count, 4)
        for source, context in self.requests:
            self.assertEqual(self.translations.translate(source, 'es', context), self.models.values[source])
        self.translations.prefetch(self.requests, 'es')
        self.assertEqual(self.models.translate_context.call_count, 4)
        self.models.translate_batch.assert_not_called()
        self.models.close.assert_not_called()

    def test_failed_individual_request_uses_normal_retry_and_keeps_other_cache_results(self):
        failed = False
        def translate(source, *args, **kwargs):
            nonlocal failed
            if source == 'Runtime' and not failed:
                failed = True
                raise OSError('connection interrupted')
            return self.models.values[source]
        self.models.translate_context.side_effect = translate
        self.translations.prefetch(self.requests[:2], 'es')
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Details'), 'Entorno de ejecución')
        self.assertEqual(self.translations.translate('Application', 'es', 'Details'), 'Aplicación')
        self.assertEqual(self.models.translate_context.call_count, 3)
        self.models.close.assert_not_called()

    def test_invalid_parallel_result_is_not_cached(self):
        self.models.translate_context.return_value = None
        self.models.translate_context.side_effect = lambda source, *a, **k: 'Changed %9'
        self.translations.prefetch(self.requests[:2], 'es')
        self.assertEqual(self.translations.db.execute('SELECT COUNT(*) FROM translations').fetchone()[0], 0)
        self.models.translate_context.side_effect = lambda source, *a, **k: self.models.values[source]
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Details'), 'Entorno de ejecución')

    def test_manual_qt_translation_is_preserved(self):
        path = self.root / 'es.ts'
        path.write_text('<TS><context><name>Details</name>'
                        '<message><source>Open</source><translation>Abrir manualmente</translation></message>'
                        '<message><source>Runtime</source><translation type="unfinished"/></message>'
                        '<message><source>Application</source><translation type="unfinished"/></message>'
                        '</context></TS>')
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 2)
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Abrir manualmente')
        self.assertEqual({call.args[0] for call in self.models.translate_context.call_args_list},
                         {'Runtime', 'Application'})

    def test_interrupt_closes_server_before_waiting_for_workers_and_cancels_queue(self):
        started = threading.Event()
        released = threading.Event()
        def translate(source, *args, **kwargs):
            started.set()
            if not released.wait(5):
                raise RuntimeError('Server was not closed on interruption')
            return self.models.values[source]
        def interrupt(*args, **kwargs):
            self.assertTrue(started.wait(5))
            raise KeyboardInterrupt
        self.models.translate_context.side_effect = translate
        self.models.close.side_effect = released.set
        with patch.object(tool, 'wait', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.translations.prefetch(self.requests, 'es')
        self.models.close.assert_called_once()
        self.assertLessEqual(self.models.translate_context.call_count, 2)
        self.assertEqual(self.translations.db.execute('SELECT COUNT(*) FROM translations').fetchone()[0], 0)

    def test_json_concurrency_validation(self):
        options = inference_options({'parallel_requests': 4}, self.root)
        self.assertEqual(options['parallel_requests'], 4)
        self.assertEqual(inference_options({}, self.root)['parallel_requests'], 1)
        for value in [0, 9, True, '4', 1.5, None]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    inference_options({'parallel_requests': value}, self.root)
                with self.assertRaises(ValueError):
                    ContextualModels(self.root, parallel_requests=value)
        with self.assertRaisesRegex(ValueError, 'batch_size = 1'):
            inference_options({'parallel_requests': 4, 'batch_size': 8}, self.root)
        with self.assertRaisesRegex(ValueError, 'batch_size = 1'):
            ContextualModels(self.root, parallel_requests=4, batch_size=8)

    def test_runtime_allocates_one_context_slot_per_independent_request(self):
        model = ContextualModels(self.root / 'runtime', parallel_requests=4)
        self.addCleanup(model.close)
        process = Mock()
        process.poll.return_value = None
        with patch.object(model, '_runtime', return_value='/fake/server'), \
                patch.object(model, '_model', return_value=self.root / 'model.gguf'), \
                patch.object(model, '_request', return_value={'status': 'ok'}), \
                patch('tolktolk.contextual.subprocess.Popen', return_value=process) as launch:
            model._start()
            args = launch.call_args.args[0]
            self.assertEqual(args[args.index('--parallel') + 1], '4')
            self.assertEqual(args[args.index('--ctx-size') + 1], '16384')
            model.close()
        single = ContextualModels(self.root / 'other-runtime')
        self.assertEqual(single.identity, model.identity)

    def test_closed_server_cannot_restart_from_cancelled_worker(self):
        model = ContextualModels(self.root / 'runtime')
        model.close()
        with patch.object(model, '_start') as start:
            with self.assertRaisesRegex(RuntimeError, 'closed'):
                model.ensure('es')
            start.assert_not_called()


if __name__ == '__main__':
    unittest.main()
