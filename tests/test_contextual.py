#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check contextual inference, cache migration, and preservation of manual translations."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels, translation_prompt
from tolktolk.contexts import RepositoryContext


class FakeModels:
    contextual = True
    identity = 'test-model-v1'

    def __init__(self):
        self.translate_context = Mock(return_value='Entorno de ejecución')

    def ensure(self, language):
        return None if language.startswith('en') else self


class ContextualTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'appfinder'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text(
            '# AppFinder\nA software manager built with [MauiKit](https://mauikit.org).\n'
            '## Requirements\nDo not include this installation section.\n'
        )
        (self.repo / 'Details.qml').write_text(
            'readonly property string itemRuntime: control.value("runtime")\n'
            'label: qsTr("Runtime")\nvalue: control.flatpakRuntime\n'
        )
        self.sources = [Path('Details.qml')]
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.models = FakeModels()
        self.translations = tool.Translations(self.models)
        self.addCleanup(self.translations.db.close)
        self.translations.set_repository(self.repo, self.sources)

    def ts(self, value='Hora de correr', *, comment='', unfinished=False):
        path = self.root / 'es.ts'
        root = ET.Element('TS', language='es')
        context = ET.SubElement(root, 'context')
        ET.SubElement(context, 'name').text = 'Details'
        message = ET.SubElement(context, 'message')
        ET.SubElement(message, 'source').text = 'Runtime'
        ET.SubElement(message, 'translatorcomment').text = comment
        ET.SubElement(message, 'translation', {'type': 'unfinished'} if unfinished else {}).text = value
        ET.ElementTree(root).write(path)
        return path

    def legacy(self, source='Runtime', value='Hora de correr', context='Details\x04'):
        self.translations.db.execute('INSERT INTO translations VALUES (?, ?, ?, ?)',
                                     ('es', context, source, value))
        self.translations.db.commit()

    def test_source_context_uses_literal_not_identifier_substring(self):
        context = json.loads(self.translations.reference('Runtime', 'Details\x04'))
        self.assertIn('software manager', context['description'])
        self.assertIn('MauiKit', context['description'])
        self.assertNotIn('installation section', context['description'])
        self.assertEqual(context['source_snippets'][0]['line'], 2)
        self.assertIn('flatpakRuntime', context['source_snippets'][0]['source'])

    def test_long_surrounding_lines_do_not_hide_the_source_string(self):
        (self.repo / 'Details.qml').write_text(
            ('// ' + 'context ' * 100 + '\n') * 4 + 'label: qsTr("Runtime")\n'
        )
        self.translations.set_repository(self.repo, self.sources)
        reference = json.loads(self.translations.reference('Runtime', 'Details'))
        self.assertIn('qsTr("Runtime")', reference['source_snippets'][0]['source'])

    def test_gettext_location_selects_correct_use_of_repeated_string(self):
        (self.repo / 'Details.qml').write_text(
            'status: qsTr("Open")\n\nbutton: qsTr("Open")\n'
        )
        self.translations.set_repository(self.repo, self.sources)
        self.translations.add_hint('Open', 'verb', locations=[('Details.qml', '3')])
        reference = json.loads(self.translations.reference('Open', 'verb'))
        self.assertEqual(reference['source_snippets'][0]['line'], 3)

    def test_model_receives_repository_context_and_cache_is_reused(self):
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Details\x04'), 'Entorno de ejecución')
        reference = self.models.translate_context.call_args.args[2]
        self.assertIn('software manager', reference)
        self.assertIn('flatpakRuntime', reference)
        self.translations.translate('Runtime', 'es', 'Details\x04')
        self.models.translate_context.assert_called_once()

    def test_context_changes_invalidate_cached_output(self):
        self.translations.translate('Runtime', 'es', 'Details\x04')
        (self.repo / 'Details.qml').write_text('label: qsTr("Runtime")\nvalue: control.videoDuration\n')
        self.translations.set_repository(self.repo, self.sources)
        self.models.translate_context.return_value = 'Duración'
        self.assertEqual(self.translations.translate('Runtime', 'es', 'Details\x04'), 'Duración')
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_legacy_completed_machine_translation_is_refreshed(self):
        path = self.ts(comment='Machine translated by TolkTolk.')
        self.legacy()
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 1)
        tree = ET.parse(path)
        self.assertEqual(tree.findtext('.//translation'), 'Entorno de ejecución')
        self.assertIn('TolkTolk records:', tree.findtext('.//translatorcomment'))
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)

    def test_model_change_refreshes_owned_output_without_legacy_cache(self):
        path = self.ts(unfinished=True)
        tool.translate_ts(path, 'es', self.translations)
        self.translations.db.execute('DELETE FROM translations')
        self.models.identity = 'test-model-v2'
        self.models.translate_context.return_value = 'Entorno para ejecutar aplicaciones'
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 1)
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Entorno para ejecutar aplicaciones')

    def test_manual_edit_is_preserved_after_model_change(self):
        path = self.ts(unfinished=True)
        tool.translate_ts(path, 'es', self.translations)
        tree = ET.parse(path)
        tree.find('.//translation').text = 'Entorno de ejecución de Flatpak'
        tree.write(path)
        self.models.identity = 'test-model-v2'
        self.models.translate_context.reset_mock()
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Entorno de ejecución de Flatpak')
        self.models.translate_context.assert_not_called()

    def test_previous_machine_value_is_not_owned_after_replacement(self):
        path = self.ts(unfinished=True)
        tool.translate_ts(path, 'es', self.translations)
        self.models.identity = 'test-model-v2'
        self.models.translate_context.return_value = 'Motor de ejecución'
        tool.translate_ts(path, 'es', self.translations)
        tree = ET.parse(path)
        tree.find('.//translation').text = 'Entorno de ejecución'
        tree.write(path)
        self.models.identity = 'test-model-v3'
        self.models.translate_context.reset_mock()
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.models.translate_context.assert_not_called()

    def test_blank_strings_do_not_invoke_inference(self):
        self.assertEqual(self.translations.translate(' \n', 'es', 'Details'), ' \n')
        self.models.translate_context.assert_not_called()

    def test_changed_developer_hint_invalidates_plural_reference(self):
        context = self.translations.plural_context('Details', 'es', 0)
        self.translations.add_hint('Runtime', 'Details', comment='Software dependency')
        first = self.translations.cache_context('Runtime', 'es', context)
        self.translations.add_hint('Runtime', 'Details', comment='Media duration')
        self.assertNotEqual(first, self.translations.cache_context('Runtime', 'es', context))

    def test_unknown_human_translation_is_preserved(self):
        path = self.ts(value='Entorno personalizado')
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.models.translate_context.assert_not_called()

    def test_legacy_machine_comment_without_matching_cache_is_preserved(self):
        path = self.ts(comment='Machine translated by TolkTolk.')
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 0)
        self.models.translate_context.assert_not_called()

    def test_gettext_migrates_cached_output_and_keeps_manual_edits(self):
        path = self.root / 'messages.pot'
        catalog = tool.polib.POFile()
        catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8'}
        catalog.append(tool.polib.POEntry(msgid='Runtime', msgstr='Hora de correr',
                                         tcomment='Machine translated by TolkTolk.'))
        catalog.append(tool.polib.POEntry(msgid='Open', msgstr='Abrir manualmente'))
        catalog.save(str(path))
        self.legacy(context='')
        target = self.root / 'es.po'
        self.assertEqual(tool.translate_po(path, self.root / 'missing.po', target, 'es', self.translations), 1)
        updated = tool.polib.pofile(str(target))
        self.assertEqual(updated.find('Runtime').msgstr, 'Entorno de ejecución')
        self.assertEqual(updated.find('Open').msgstr, 'Abrir manualmente')
        self.assertIn('TolkTolk records:', updated.find('Runtime').tcomment)

    def test_plural_forms_get_distinct_contexts_and_preserve_manual_form(self):
        path = self.ts(unfinished=True)
        tree = ET.parse(path)
        message = tree.find('.//message')
        message.set('numerus', 'yes')
        message.find('source').text = '%n file(s)'
        element = message.find('translation')
        element.text = None
        ET.SubElement(element, 'numerusform')
        ET.SubElement(element, 'numerusform')
        tree.write(path)
        self.models.translate_context.side_effect = lambda source, language, reference, **kwargs: (
            '%n archivo' if 'Plural form 0;' in reference else '%n archivos'
        )
        tool.translate_ts(path, 'es', self.translations)
        tree = ET.parse(path)
        self.assertEqual([form.text for form in tree.findall('.//numerusform')], ['%n archivo', '%n archivos'])
        tree.findall('.//numerusform')[1].text = '%n documentos'
        tree.write(path)
        self.models.identity = 'test-model-v2'
        self.models.translate_context.reset_mock()
        self.assertEqual(tool.translate_ts(path, 'es', self.translations), 1)
        self.assertEqual(ET.parse(path).findall('.//numerusform')[1].text, '%n documentos')
        self.models.translate_context.assert_called_once()

    def test_pipe_separator_is_repaired_and_bad_cached_output_is_bypassed(self):
        source = '© %1 Made by Nitrux | Built with MauiKit'
        bad = '© %1 Hecho por Nitrux Silencio Construido con MauiKit'
        good = '© %1 Hecho por Nitrux | Construido con MauiKit'
        context = ''
        key = self.translations.cache_context(source, 'es', context)
        self.translations.db.execute('INSERT INTO translations VALUES (?, ?, ?, ?)',
                                     ('es', key, source, bad))
        marker = self.translations.machine_comment('', [(source, 'es', context, bad)])
        self.assertTrue(self.translations.needs_refresh(source, bad, 'es', context, marker))
        self.models.translate_context.side_effect = [bad, good]
        self.assertEqual(self.translations.translate(source, 'es', context), good)
        self.assertTrue(self.models.translate_context.call_args.kwargs['repair'])
        self.assertEqual(self.translations.translate(source, 'es', context), good)
        self.assertEqual(self.models.translate_context.call_count, 2)

    def test_lost_pipe_separator_is_rejected_if_repair_fails(self):
        self.models.translate_context.return_value = 'Hecho por Nitrux Silencio Construido con MauiKit'
        with self.assertRaisesRegex(ValueError, 'formatting tokens'):
            self.translations.translate('Made by Nitrux | Built with MauiKit', 'es')
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_completed_gettext_entry_with_lost_separator_is_regenerated(self):
        source = '© %1 Made by Nitrux | Built with MauiKit'
        bad = '© %1 Hecho por Nitrux Silencio Construido con MauiKit'
        good = '© %1 Hecho por Nitrux | Construido con MauiKit'
        path = self.root / 'messages.pot'
        catalog = tool.polib.POFile()
        catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8'}
        catalog.append(tool.polib.POEntry(msgid=source, msgstr=bad,
                                         tcomment='Machine translated by TolkTolk.'))
        catalog.save(str(path))
        self.legacy(source=source, value=bad, context='')
        self.models.translate_context.return_value = good
        target = self.root / 'es.po'
        self.assertEqual(tool.translate_po(path, self.root / 'missing.po', target, 'es', self.translations), 1)
        self.assertEqual(tool.polib.pofile(str(target))[0].msgstr, good)

    def test_format_repair_retries_whole_string_with_context(self):
        self.models.translate_context.side_effect = ['Contenedor', 'Contenedor %1']
        self.assertEqual(self.translations.translate('Container %1', 'es', 'Details'), 'Contenedor %1')
        self.assertTrue(self.models.translate_context.call_args.kwargs['repair'])
        self.assertEqual(self.models.translate_context.call_args.args[0], 'Container %1')

    def test_bad_format_is_not_cached(self):
        self.models.translate_context.return_value = 'Contenedor'
        with self.assertRaisesRegex(ValueError, 'formatting tokens'):
            self.translations.translate('Container %1', 'es', 'Details')
        self.assertIsNone(self.translations.db.execute('SELECT result FROM translations').fetchone())

    def test_prompt_includes_locale_and_no_target_specific_translation(self):
        prompt = translation_prompt('Runtime', 'pt_BR', 'Flatpak dependency label')
        self.assertIn('Portuguese (Brazil)', prompt)
        self.assertIn('Flatpak dependency label', prompt)
        self.assertNotIn('Hora de correr', prompt)

    def test_backend_accepts_structured_output_and_rejects_truncation(self):
        model = ContextualModels(self.root / 'other-cache')
        response = {'choices': [{'finish_reason': 'stop', 'message': {
            'content': json.dumps({'translation': 'Entorno de ejecución'}),
        }}]}
        with patch.object(model, 'ensure', return_value=model), \
                patch.object(model, '_request', return_value=response):
            self.assertEqual(model.translate_context('Runtime', 'es', 'Flatpak'), 'Entorno de ejecución')
            response['choices'][0]['finish_reason'] = 'length'
            with self.assertRaisesRegex(RuntimeError, 'truncated'):
                model.translate_context('Runtime', 'es', 'Flatpak')

    def test_supported_languages_and_english_bypass(self):
        model = ContextualModels(self.root / 'other-cache')
        for locale in ('es', 'zh_CN', 'de', 'pt_BR', 'it', 'fr'):
            model.validate_language(locale)
        with patch.object(model, '_start') as start:
            self.assertIsNone(model.ensure('en_GB'))
            start.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'unsupported'):
                model.ensure('ga')

    def runtime_bundle(self, entries):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for name, content, link in entries:
                item = tarfile.TarInfo(name)
                item.mode = 0o755
                if link is not None:
                    item.type = tarfile.SYMTYPE
                    item.linkname = link
                    archive.addfile(item)
                else:
                    item.size = len(content)
                    archive.addfile(item, io.BytesIO(content))
        return buffer.getvalue()

    def install_runtime(self, bundle):
        model = ContextualModels(self.root / 'runtime-cache')
        manifest = {'x86_64': ('runtime.tar.gz', hashlib.sha256(bundle).hexdigest())}
        with patch('tolktolk.contextual.RUNTIME_FILES', manifest), \
                patch('tolktolk.contextual.platform.machine', return_value='x86_64'), \
                patch('tolktolk.contextual.platform.system', return_value='Linux'), \
                patch('tolktolk.contextual.shutil.which', return_value=None), \
                patch.object(tool.security, 'open_https', return_value=io.BytesIO(bundle)):
            return model._runtime()

    def test_runtime_installs_verified_files_and_materializes_links(self):
        from tolktolk.contextual import RUNTIME_VERSION
        prefix = 'llama-' + RUNTIME_VERSION + '/'
        bundle = self.runtime_bundle([
            (prefix + 'llama-server', b'test executable', None),
            (prefix + 'libtest.so.1', b'test library', None),
            (prefix + 'libtest.so', b'', 'libtest.so.1'),
        ])
        executable = Path(self.install_runtime(bundle))
        self.assertEqual(executable.read_bytes(), b'test executable')
        library = executable.parent / 'libtest.so'
        self.assertFalse(library.is_symlink())
        self.assertEqual(library.read_bytes(), b'test library')

    def test_runtime_rejects_archive_path_escape(self):
        bundle = self.runtime_bundle([('../escape', b'bad', None)])
        with self.assertRaises(ValueError):
            self.install_runtime(bundle)
        self.assertFalse((self.root / 'escape').exists())

    def test_runtime_rejects_archive_link_escape(self):
        bundle = self.runtime_bundle([('link', b'', '../escape')])
        with self.assertRaises(ValueError):
            self.install_runtime(bundle)

    def test_model_checksum_failure_does_not_publish_download(self):
        model = ContextualModels(self.root / 'other-cache')
        with patch('tolktolk.contextual.MODEL_SIZE', 3), \
                patch('tolktolk.contextual.MODEL_SHA256', '0' * 64), \
                patch.object(tool.security, 'open_https', return_value=io.BytesIO(b'bad')):
            with self.assertRaisesRegex(ValueError, 'checksum'):
                model._model()
        self.assertFalse(any((self.root / 'other-cache').rglob('*.gguf')))


if __name__ == '__main__':
    unittest.main()
