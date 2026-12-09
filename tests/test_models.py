#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Validate Spanish model selection, installation, and Marian tokenization."""

import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool


class ModelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)

    def test_spanish_locales_use_new_model_without_reading_argos_index(self):
        destination = tool.CACHE / 'models/opus-en-es' / tool.OPUS_SPANISH_REVISION
        destination.mkdir(parents=True)
        models = tool.LocalModels()
        with patch.object(tool, '_model_translator', return_value=Mock()) as translator, \
                patch.object(tool.security, 'open_https') as network:
            self.assertIs(models.ensure('es_MX'), models.ensure('es'))
        translator.assert_called_once_with(destination, 'es_MX', 'es')
        network.assert_not_called()

    def test_install_checks_all_files_before_publishing(self):
        contents = {'config.json': b'{}', 'model.bin': b'test model'}
        manifest = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
        destination = self.root / 'models/spanish'
        def response(url, timeout):
            self.assertTrue(url.startswith(tool.OPUS_SPANISH_URL))
            return io.BytesIO(contents[url.rsplit('/', 1)[1]])
        with patch.object(tool, 'OPUS_SPANISH_FILES', manifest), \
                patch.object(tool.security, 'open_https', side_effect=response):
            tool.LocalModels()._install_spanish_model(destination)
        self.assertEqual({p.name: p.read_bytes() for p in destination.iterdir()}, contents)

    def test_bad_checksum_does_not_publish_partial_model(self):
        destination = self.root / 'models/spanish'
        with patch.object(tool, 'OPUS_SPANISH_FILES', {'model.bin': '0' * 64}), \
                patch.object(tool.security, 'open_https', return_value=io.BytesIO(b'bad data')):
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                tool.LocalModels()._install_spanish_model(destination)
        self.assertFalse(destination.exists())
        self.assertEqual(list(destination.parent.iterdir()), [])

    def test_marian_uses_distinct_tokenizers_and_appends_eos(self):
        source = Mock()
        source.encode.return_value = ['source-token']
        target = Mock()
        target.decode.return_value = 'Texto traducido'
        with patch('sentencepiece.SentencePieceProcessor', side_effect=[source, target]) as factory:
            encode, decode = tool._marian_tokenizer(self.root)
        self.assertEqual(encode('Source text'), ['source-token', '</s>'])
        self.assertEqual(decode(['target-token']), 'Texto traducido')
        self.assertEqual([call.kwargs['model_file'] for call in factory.call_args_list], [
            str(self.root / 'source.spm'), str(self.root / 'target.spm'),
        ])
        source.encode.assert_called_once_with('Source text', out_type=str)
        target.decode.assert_called_once_with(['target-token'])

    @unittest.skipUnless(os.environ.get('TOLKTOLK_TEST_SPANISH_MODEL'), 'Requires downloaded OPUS model')
    def test_real_spanish_model_translates_reported_failures(self):
        translate = tool._model_translator(Path(os.environ['TOLKTOLK_TEST_SPANISH_MODEL']), 'es', 'es')
        for source, expected in {
            'Container started': 'Contenedor iniciado',
            'Font antialiasing': 'Antialiasado de fuentes',
            'Check for Updates': 'Comprobar si hay actualizaciones',
            'Date (newest)': 'Fecha (la más reciente)',
            'Log of recent connection events.': 'Registro de eventos de conexión recientes.',
        }.items():
            with self.subTest(source=source):
                self.assertEqual(translate(source), expected)
        models = Mock()
        models.ensure.return_value = translate
        translations = tool.Translations(models)
        self.addCleanup(translations.db.close)
        catalog = self.root / 'messages_es.ts'
        catalog.write_text(
            '<TS language="es"><context><name>Backend</name><message>'
            '<source>Container started</source>'
            '<translation type="unfinished">Container started</translation>'
            '</message></context></TS>'
        )
        self.assertEqual(tool.translate_ts(catalog, 'es', translations), 1)
        self.assertIn('<translation>Contenedor iniciado</translation>', catalog.read_text())
        self.assertEqual(tool.translate_ts(catalog, 'es', translations), 0)


if __name__ == '__main__':
    unittest.main()
