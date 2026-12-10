#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Validate JSON inference controls and batched catalog updates."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels, batch_translation_prompt, inference_options


class BatchModels:
    contextual = True
    identity = 'batch-test-model'
    batch_size = 8

    def __init__(self):
        self.values = {'Runtime': 'Entorno de ejecución', 'Application': 'Aplicación',
                       'Open': 'Abrir', 'Container %1': 'Contenedor %1'}
        self.translate_context = Mock(side_effect=lambda source, *args, **kwargs: self.values[source])
        self.batch_calls = []
        self.batch_results = None

    def ensure(self, language):
        return self

    def batches(self, items):
        return ContextualModels.batches(self, items)

    def translate_batch(self, items, language):
        self.batch_calls.append(items)
        if isinstance(self.batch_results, Exception):
            raise self.batch_results
        if self.batch_results is not None:
            return self.batch_results
        return [self.values[source] for source, _ in items]


class ThroughputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'application'
        self.repo.mkdir()
        (self.repo / 'CMakeLists.txt').write_text('find_package(MauiKit4 REQUIRED)\n')
        (self.repo / 'Details.qml').write_text(''.join(
            'text: qsTr(' + json.dumps(source) + ')\n'
            for source in ['Runtime', 'Application', 'Open', 'Container %1']
        ))
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.models = BatchModels()
        self.translations = tool.Translations(self.models)
        self.addCleanup(self.translations.db.close)
        self.translations.set_repository(self.repo, [Path('Details.qml')])

    def ts(self, entries):
        root = ET.Element('TS', language='es')
        context = ET.SubElement(root, 'context')
        ET.SubElement(context, 'name').text = 'Details'
        for source, translated in entries:
            message = ET.SubElement(context, 'message')
            ET.SubElement(message, 'source').text = source
            attributes = {'type': 'unfinished'} if translated is None else {}
            ET.SubElement(message, 'translation', attributes).text = translated
        path = self.root / 'messages_es.ts'
        ET.ElementTree(root).write(path)
        return path

    def test_optional_json_settings_resolve_paths_beside_config(self):
        config = self.root / 'config.json'
        config.write_text(json.dumps({
            'languages': ['es'], 'repositories': ['application'],
            'inference': {'threads': 12, 'gpu_layers': 'all', 'batch_size': 4,
                          'model': 'models/model.gguf', 'server': 'bin/llama-server'},
        }))
        languages, repos = tool.configuration(config)
        self.assertEqual((languages, repos), (['es'], [self.repo]))
        _, _, settings = tool.configuration(config, with_inference=True)
        self.assertEqual(settings, {
            'threads': 12, 'gpu_layers': 'all', 'batch_size': 4, 'gpu_server': False,
            'devices': None, 'split_mode': None, 'tensor_split': None, 'parallel_requests': 1,
            'model_path': str(self.root / 'models/model.gguf'),
            'server': str(self.root / 'bin/llama-server'),
        })

    def test_old_configs_get_defaults(self):
        settings = inference_options({}, self.root)
        self.assertGreater(settings['threads'], 0)
        self.assertEqual(settings['gpu_layers'], 'auto')
        self.assertEqual(settings['batch_size'], 1)
        self.assertIsNone(settings['model_path'])
        self.assertIsNone(settings['server'])
        self.assertEqual(inference_options({'server': 'llama-server'}, self.root)['server'], 'llama-server')

    def test_invalid_inference_settings_are_rejected_before_inference(self):
        for options in (None, [], {'unknown': 1}, {'threads': 0}, {'threads': True},
                        {'threads': '8'}, {'batch_size': 0}, {'batch_size': 33},
                        {'gpu_layers': -1}, {'gpu_layers': False}, {'gpu_layers': 'cuda'},
                        {'model': ''}, {'server': 123}):
            with self.subTest(options=options), patch.object(ContextualModels, '_start') as start:
                with self.assertRaises(ValueError):
                    inference_options(options, self.root)
                start.assert_not_called()

    def test_model_and_server_environment_variables_no_longer_override_json(self):
        with patch.dict('os.environ', {'TOLKTOLK_MODEL': '/missing/model.gguf',
                                      'TOLKTOLK_LLAMA_SERVER': '/missing/server'}):
            model = ContextualModels(self.root / 'other-cache', threads=3, gpu_layers=0, batch_size=2)
        self.assertIsNone(model.model_path)
        self.assertEqual(model.server, 'llama-server')
        self.assertEqual((model.threads, model.gpu_layers, model.batch_size), (3, 0, 2))

    def test_runtime_receives_configured_threads_and_gpu_layers(self):
        model = ContextualModels(self.root / 'other-cache', threads=12, gpu_layers='all', batch_size=4)
        process = Mock()
        process.poll.return_value = None
        with patch.object(model, '_runtime', return_value='/bin/server'), \
                patch.object(model, '_model', return_value=self.root / 'model.gguf'), \
                patch.object(model, '_request', return_value={'status': 'ok'}), \
                patch('tolktolk.contextual.subprocess.Popen', return_value=process) as launch:
            model._start()
            arguments = launch.call_args.args[0]
            self.assertEqual(arguments[arguments.index('--threads') + 1], '12')
            self.assertEqual(arguments[arguments.index('--gpu-layers') + 1], 'all')
            model.close()
        process.terminate.assert_called_once()

    def test_related_qt_entries_share_request_and_manual_translation_is_preserved(self):
        path = self.ts([('Runtime', None), ('Application', None), ('Open', 'Abrir manualmente')])
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 2)
        self.assertEqual(len(self.models.batch_calls), 1)
        self.assertEqual([source for source, _ in self.models.batch_calls[0]], ['Runtime', 'Application'])
        self.models.translate_context.assert_not_called()
        self.assertEqual([node.text for node in ET.parse(path).findall('.//translation')],
                         ['Entorno de ejecución', 'Aplicación', 'Abrir manualmente'])
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.assertEqual(len(self.models.batch_calls), 1)

    def test_gettext_batches_only_entries_needing_translation(self):
        template = self.root / 'messages.pot'
        catalog = tool.polib.POFile()
        catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8'}
        for source, result in [('Runtime', ''), ('Application', ''), ('Open', 'Abrir manualmente')]:
            catalog.append(tool.polib.POEntry(msgid=source, msgstr=result))
        catalog.save(str(template))
        destination = self.root / 'es.po'
        self.assertEqual(tool.translate_po(template, self.root / 'missing.po', destination,
                                          'es', self.translations), 2)
        self.assertEqual(len(self.models.batch_calls), 1)
        self.models.translate_context.assert_not_called()
        self.assertEqual(tool.polib.pofile(str(destination)).find('Open').msgstr, 'Abrir manualmente')

    def test_invalid_batch_entry_is_repaired_individually_without_discarding_valid_entry(self):
        path = self.ts([('Container %1', None), ('Application', None)])
        self.models.batch_results = ['Contenedor', 'Aplicación']
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 2)
        self.models.translate_context.assert_called_once()
        self.assertEqual(self.models.translate_context.call_args.args[0], 'Container %1')
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Contenedor %1')

    def test_failed_batch_falls_back_to_individual_requests(self):
        path = self.ts([('Runtime', None), ('Application', None)])
        self.models.batch_results = RuntimeError('truncated response')
        with self.assertLogs(tool.LOGGER, level='WARNING'):
            self.assertEqual(tool.translate_ts(path, 'es', self.translations), 2)
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_first_failed_batch_stops_remaining_groups_languages_and_repositories(self):
        self.models.batch_size = 2
        self.models.batch_results = RuntimeError('truncated response')
        requests = [('Runtime', 'First'), ('Application', 'First'),
                    ('Open', 'Second'), ('Container %1', 'Second')]
        with self.assertLogs(tool.LOGGER, level='WARNING') as logs:
            self.translations.prefetch(requests, 'es')
        self.assertEqual(len(self.models.batch_calls), 1)
        self.assertIn('rest of this run', logs.output[0])
        self.translations.prefetch(requests, 'zh_CN')
        self.translations.set_repository(self.repo, [Path('Details.qml')])
        self.translations.prefetch(requests, 'de')
        self.assertEqual(len(self.models.batch_calls), 1)
        self.assertEqual(self.translations.translate('Runtime', 'es', 'First'), 'Entorno de ejecución')

    def test_failed_batch_keeps_successful_cached_batches(self):
        self.models.batch_size = 2
        calls = 0
        def translate_batch(items, language):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('invalid response')
            return [self.models.values[source] for source, _ in items]
        self.models.translate_batch = translate_batch
        with self.assertLogs(tool.LOGGER, level='WARNING'):
            self.translations.prefetch([(source, 'Details') for source in
                ['Runtime', 'Application', 'Open', 'Container %1']], 'es')
        self.assertEqual(calls, 2)
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Details'), 'Entorno de ejecución')
        self.models.translate_context.assert_not_called()
        self.assertEqual(self.translations.translate('Open', 'es', 'Details'), 'Abrir')
        self.models.translate_context.assert_called_once()

    def test_actual_model_defaults_to_individual_requests_without_cache_invalidation(self):
        settings = inference_options({}, self.root)
        default = ContextualModels(self.root / 'other-cache', **settings)
        batched = ContextualModels(self.root / 'other-cache', batch_size=8)
        self.assertEqual(default.batch_size, 1)
        self.assertEqual(default.identity, batched.identity)

    def test_batch_size_one_disables_batching(self):
        self.models.batch_size = 1
        path = self.ts([('Runtime', None), ('Application', None)])
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 2)
        self.assertFalse(self.models.batch_calls)
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_prefetch_deduplicates_requests_and_reuses_valid_cache(self):
        requests = [('Runtime', 'Details\x04'), ('Application', 'Details\x04')]
        self.translations.prefetch(requests + requests, 'es')
        self.assertEqual(len(self.models.batch_calls), 1)
        self.assertEqual(len(self.models.batch_calls[0]), 2)
        self.translations.prefetch(requests, 'es')
        self.assertEqual(len(self.models.batch_calls), 1)

    def test_batch_prompt_shares_description_and_repeated_source_snippet(self):
        reference = {'project': 'appfinder', 'description': 'Shared app description',
                     'source_snippets': [{'file': 'Details.qml', 'line': 1, 'source': 'shared source'}]}
        items = [(source, json.dumps({**reference, 'translation_context': source}))
                 for source in ['Runtime', 'Application']]
        prompt = batch_translation_prompt(items, 'es')
        self.assertEqual(prompt.count('Shared app description'), 1)
        self.assertEqual(prompt.count('shared source'), 1)
        self.assertIn('Runtime', prompt)
        self.assertIn('Application', prompt)

    def test_overlapping_source_windows_are_shared_without_losing_labels(self):
        first = {'project': 'appfinder', 'source_snippets': [
            {'file': 'Details.qml', 'line': 2, 'source': 'first\nsecond\nthird'},
        ]}
        second = {'project': 'appfinder', 'source_snippets': [
            {'file': 'Details.qml', 'line': 3, 'source': 'second\nthird\nfourth'},
        ]}
        prompt = batch_translation_prompt([('Runtime', json.dumps(first)),
                                           ('Application', json.dumps(second))], 'es')
        data = json.loads(prompt.split('Reference context and source strings (JSON encoded):\n')[1])
        self.assertEqual(len(data['source_snippets']), 1)
        self.assertEqual(data['source_snippets'][0]['source'], 'first\nsecond\nthird\nfourth')
        self.assertEqual([entry['context']['source_snippets'] for entry in data['entries']], [[0], [0]])

    def test_same_source_with_different_context_keeps_distinct_results(self):
        self.models.batch_results = ['Entorno de ejecución', 'Duración']
        self.translations.prefetch([('Runtime', 'Software'), ('Runtime', 'Media')], 'es')
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Software'), 'Entorno de ejecución')
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Media'), 'Duración')
        self.models.translate_context.assert_not_called()

    def test_batch_refresh_preserves_later_manual_edit(self):
        path = self.ts([('Runtime', None), ('Application', None)])
        tool.translate_ts(path, 'es', self.translations)
        tree = ET.parse(path)
        tree.findall('.//translation')[0].text = 'Entorno de ejecución de Flatpak'
        tree.write(path)
        self.models.identity = 'batch-test-model-v2'
        self.models.values['Application'] = 'Aplicación actualizada'
        tool.translate_ts(path, 'es', self.translations)
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Entorno de ejecución de Flatpak')
        self.models.translate_context.assert_called_once()
        self.assertEqual(self.models.translate_context.call_args.args[0], 'Application')

    def test_batches_respect_count_and_reference_budget(self):
        model = ContextualModels(self.root / 'other-cache', batch_size=2)
        self.assertEqual([len(batch) for batch in model.batches([('Open', '{}')] * 5)], [2, 2, 1])
        self.assertEqual([len(batch) for batch in model.batches([('Open', 'x' * 13000)] * 2)], [1, 1])

    def test_batch_response_uses_ids_instead_of_response_order(self):
        model = ContextualModels(self.root / 'other-cache')
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
            'translations': {'1: Application': 'Aplicación', '0: Runtime': 'Entorno de ejecución'},
        })}}]}
        with patch.object(model, 'ensure', return_value=model), \
                patch.object(model, '_request', return_value=response):
            self.assertEqual(model.translate_batch([('Runtime', '{}'), ('Application', '{}')], 'es'),
                             ['Entorno de ejecución', 'Aplicación'])
            response['choices'][0]['message']['content'] = json.dumps({'translations': {'0': 'Entorno'}})
            with self.assertRaisesRegex(RuntimeError, 'missing or invalid'):
                model.translate_batch([('Runtime', '{}'), ('Application', '{}')], 'es')
            response['choices'][0]['finish_reason'] = 'length'
            with self.assertRaisesRegex(RuntimeError, 'truncated'):
                model.translate_batch([('Runtime', '{}'), ('Application', '{}')], 'es')

    def test_batch_ids_bind_response_fields_to_exact_source(self):
        items = [('Auto-hide', '{}'), ('Icon size', '{}')]
        prompt = batch_translation_prompt(items, 'es')
        data = json.loads(prompt.split('Reference context and source strings (JSON encoded):\n')[1])
        self.assertEqual([entry['id'] for entry in data['entries']], ['0: Auto-hide', '1: Icon size'])
        model = ContextualModels(self.root / 'other-cache')
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
            'translations': {'0: Icon size': 'Tamaño del icono', '1: Auto-hide': 'Ocultar automáticamente'},
        })}}]}
        with patch.object(model, 'ensure', return_value=model), \
                patch.object(model, '_request', return_value=response) as request:
            with self.assertRaisesRegex(RuntimeError, 'missing or invalid'):
                model.translate_batch(items, 'es')
            schema = request.call_args.args[1]['response_format']['json_schema']['schema']
            self.assertEqual(schema['properties']['translations']['required'],
                             ['0: Auto-hide', '1: Icon size'])

    def test_batch_duplicate_source_keeps_contexts_distinct(self):
        model = ContextualModels(self.root / 'other-cache')
        response = {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
            'translations': {'0: Runtime': 'Entorno de ejecución', '1: Runtime': 'Duración'},
        })}}]}
        with patch.object(model, 'ensure', return_value=model), \
                patch.object(model, '_request', return_value=response):
            self.assertEqual(model.translate_batch([('Runtime', 'Software'), ('Runtime', 'Media')], 'es'),
                             ['Entorno de ejecución', 'Duración'])

    def test_speed_settings_do_not_invalidate_existing_model_identity(self):
        one = ContextualModels(self.root / 'one', threads=1, batch_size=1, gpu_layers=0)
        many = ContextualModels(self.root / 'many', threads=12, batch_size=8, gpu_layers='all')
        self.assertEqual(one.identity, many.identity)


if __name__ == '__main__':
    unittest.main()
