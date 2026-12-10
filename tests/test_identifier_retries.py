#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check source-aware identifiers and retries without unrelated reference material."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels, translation_prompt


class Models:
    contextual = True
    identity = 'identifier-retry-model'
    batch_size = 8
    parallel_requests = 1

    def __init__(self):
        self.translate_context = Mock(return_value='Desconocido')
        self.batched = Mock(return_value=['MauiKit', 'Documento'])
        self.close = Mock()

    def ensure(self, language):
        return self

    def batches(self, items):
        return ContextualModels.batches(self, items)

    def translate_batch(self, items, language):
        return self.batched(items, language)


class IdentifierRetryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'application'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('# Application\nBuilt with MauiKit and LayerShell.\n')
        (self.repo / 'Labels.qml').write_text('Label { text: qsTr("Unknown") }\nLabel { text: qsTr("Document") }\n')
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.models = Models()
        self.translations = tool.Translations(self.models)
        self.addCleanup(self.translations.db.close)
        self.translations.set_repository(self.repo, [Path('Labels.qml')])

    def test_dotted_abbreviations_can_be_localized_while_domains_are_preserved(self):
        for abbreviation in ['e.g.', 'i.e.', 'p.ej.', 'z.B.', 'p.ex.']:
            with self.subTest(abbreviation=abbreviation):
                self.assertEqual(tool.PROTECTED.findall(abbreviation), [])
        source = 'Enter the domain only (e.g. accounts.google.com).'
        self.assertEqual(tool.PROTECTED.findall(source), ['accounts.google.com'])
        self.assertFalse(tool.invalid_translation(source, 'Introduce solo el dominio (p.ej. accounts.google.com).'))
        self.assertTrue(tool.invalid_translation(source, 'Introduce el dominio accounts.google.org.'))

    def test_capitalization_does_not_invent_formatting_tokens(self):
        source = 'Mock dialogs: appimage, legacy, package, vm, hardware'
        self.assertFalse(tool.invalid_translation(source, 'Testdialoge: AppImage, legacy, package, vm, hardware'))
        self.assertFalse(tool.invalid_translation('Unknown', 'MauiKit'))
        # Context leakage is a separate error, not invented identifier formatting.
        reference = self.translations.reference('Unknown', 'Labels\x04', 'de')
        self.assertTrue(tool.reference_leak('Unknown', 'MauiKit', reference))

    def test_source_identifiers_and_units_still_have_to_match_exactly(self):
        self.assertFalse(tool.invalid_translation('Use TextField here.', '使用TextField。'))
        self.assertTrue(tool.invalid_translation('Use TextField here.', '使用TextArea。'))
        self.assertFalse(tool.invalid_translation('Start (MiB)', 'Début (MiB)'))
        self.assertTrue(tool.invalid_translation('Start (MiB)', 'Début (GiB)'))
        self.assertTrue(tool.invalid_translation('Use %1 MiB (%2 GiB).', 'Utilisez %1 MiB (%2 GiBL).'))
        self.assertTrue(tool.invalid_translation('QIODevice::Append is unsupported.', 'DAQDevice::Append est indisponible.'))

    def test_property_lists_are_preserved_without_inference(self):
        sources = ['DocumentHandler.fileUrl / text / modified / autoSave',
                   'DocumentHandler.formatName / enableSyntaxHighlighting / theme']
        for source in sources:
            self.assertTrue(tool.technical_literal(source))
            self.assertFalse(tool.untranslated_prose(source, source, 'zh_CN'))
            self.assertEqual(self.translations.translate(source, 'zh_CN'), source)
        self.translations.prefetch([(source, 'Details') for source in sources], 'it')
        self.models.translate_context.assert_not_called()
        self.models.batched.assert_not_called()
        self.assertFalse(tool.technical_literal('Maui.FlexSectionItem feedback'))
        self.assertFalse(tool.technical_literal('Open documents / Save files'))

    def test_missing_value_marker_is_preserved_without_model_requests(self):
        self.assertEqual(self.translations.translate('N/A', 'fr'), 'N/A')
        self.translations.prefetch([('N/A', 'Details')], 'it')
        self.models.translate_context.assert_not_called()
        self.models.batched.assert_not_called()

    def test_fragment_retry_keeps_separator_after_parenthesized_unit(self):
        source = 'Use %1 MiB (%2 GiB). Remaining space is free.'
        def translate(text, *args, **kwargs):
            return {'Use': 'Utilisez', 'Remaining space is free.': 'L’espace restant est libre.'}.get(text, 'invalid %9')
        self.models.translate_context.side_effect = translate
        self.assertEqual(self.translations.translate(source, 'fr'),
                         'Utilisez %1 MiB (%2 GiB). L’espace restant est libre.')

    def test_repair_keeps_semantic_hints_and_removes_readme_code_and_qt_class(self):
        reference = json.dumps({
            'project': 'application', 'domain': 'MauiKit software', 'description': 'Built with MauiKit.',
            'source_snippets': [{'file': 'Other.qml', 'source': 'Unrelated source'}],
            'translation_context': 'OtherController\x04@action:button\x1fPlural form 1; representative count 2',
            'developer_comment': 'A list of files.',
            'terminology': [{'term': 'Dock', 'preferred': 'Dock'},
                            {'term': 'Clipboard', 'preferred': 'portapapeles'}],
        })
        repaired = json.loads(tool.repair_reference('Show %1 files in the Dock', reference))
        self.assertEqual(set(repaired), {'translation_context', 'developer_comment', 'terminology', 'formatting_constraints'})
        self.assertNotIn('OtherController', repaired['translation_context'])
        self.assertNotIn('\x04', repaired['translation_context'])
        self.assertNotIn('\x1f', repaired['translation_context'])
        self.assertIn('Plural form 1', repaired['translation_context'])
        self.assertIn('@action:button', repaired['translation_context'])
        self.assertEqual(repaired['terminology'], [{'term': 'Dock', 'preferred': 'Dock'}])
        self.assertEqual(repaired['formatting_constraints']['required_tokens'], ['%1'])
        prompt = translation_prompt('Show %1 files in the Dock', 'es', json.dumps(repaired), repair=True)
        self.assertNotIn('Built with MauiKit', prompt)
        self.assertNotIn('Nitrux Linux desktop', prompt)
        self.assertNotIn('a media runtime', prompt)
        self.assertIn('Translate only the source string', prompt)

    def test_reference_leak_retries_without_repeating_the_reference(self):
        self.models.translate_context.side_effect = ['Built with MauiKit', 'Desconocido']
        self.assertEqual(self.translations.translate('Unknown', 'es', 'Labels\x04'), 'Desconocido')
        calls = self.models.translate_context.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn('MauiKit', calls[0].args[2])
        self.assertNotIn('MauiKit', calls[1].args[2])
        self.assertNotIn('source_snippets', calls[1].args[2])
        self.assertTrue(calls[1].kwargs['repair'])
        self.assertEqual(self.translations.translate('Unknown', 'es', 'Labels\x04'), 'Desconocido')
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_reference_only_identifiers_are_not_cached_if_retry_still_leaks(self):
        self.models.translate_context.return_value = 'MauiKit'
        with self.assertRaisesRegex(tool.TranslationError, 'unrelated reference identifiers'):
            self.translations.translate('Unknown', 'es', 'Labels\x04')
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_existing_reference_leak_is_bypassed_but_manual_edits_are_preserved(self):
        source, context = 'Unknown', 'Labels\x04'
        key = self.translations.cache_context(source, 'es', context)
        self.translations.db.execute('INSERT INTO translations VALUES (?, ?, ?, ?)', ('es', key, source, 'MauiKit'))
        marker = self.translations.machine_comment('', [(source, 'es', context, 'MauiKit')])
        self.assertTrue(self.translations.needs_refresh(source, 'MauiKit', 'es', context, marker))
        self.assertFalse(self.translations.needs_refresh(source, 'Etiqueta revisada', 'es', context, marker))
        self.assertEqual(self.translations.translate(source, 'es', context), 'Desconocido')
        self.models.translate_context.assert_called_once()

    def test_source_and_glossary_names_are_allowed_in_output(self):
        reference = json.dumps({'description': 'Built with MauiKit and LayerShell.'})
        self.assertFalse(tool.reference_leak('About MauiKit', 'Acerca de MauiKit', reference))
        reference = json.dumps({'description': 'Built with MauiKit.', 'terminology': [
            {'term': 'Framework', 'preferred': 'MauiKit'},
        ]})
        self.assertFalse(tool.reference_leak('About the Framework', 'Acerca de MauiKit', reference))

    def test_combined_prefetch_cannot_cache_reference_leak(self):
        self.translations.prefetch([('Unknown', 'Details'), ('Document', 'Details')], 'es')
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations WHERE source=?', ('Unknown',)).fetchone())
        self.assertEqual(self.translations.translate('Document', 'es', 'Details'), 'Documento')
        self.models.translate_context.assert_not_called()

    def test_independent_prefetch_uses_isolated_retry_before_caching(self):
        self.models.batch_size = 1
        self.models.parallel_requests = 2
        self.models.translate_context.side_effect = lambda source, *a, **k: (
            'Documento' if source == 'Document' else 'Desconocido' if k.get('repair') else 'MauiKit')
        self.translations.prefetch([('Unknown', 'Details'), ('Document', 'Details')], 'es')
        self.assertEqual(self.models.translate_context.call_count, 3)
        self.assertEqual(self.translations.translate('Unknown', 'es', 'Details'), 'Desconocido')
        self.assertEqual(self.translations.translate('Document', 'es', 'Details'), 'Documento')
        self.assertEqual(self.models.translate_context.call_count, 3)
        repaired = next(call for call in self.models.translate_context.call_args_list if call.kwargs.get('repair'))
        self.assertNotIn('MauiKit', repaired.args[2])


if __name__ == '__main__':
    unittest.main()
