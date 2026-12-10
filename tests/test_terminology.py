#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check terminology rules, prompt guidance, and preservation of manual edits."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels, translation_prompt, batch_translation_prompt


GLOSSARY = {'es': {
    'Dock': {'preferred': 'Dock', 'context': 'Desktop application dock; distinct from a toolbar.'},
    'Toolbar': {'preferred': 'Barra de herramientas'},
}}


class Models:
    contextual = True
    identity = 'terminology-model'
    batch_size = 8

    def __init__(self):
        self.translate_context = Mock(return_value='Mostrar el Dock')
        self.batched = Mock(return_value=['Mostrar el Dock', 'Ocultar el Dock'])

    def ensure(self, language):
        return self

    def batches(self, items):
        return ContextualModels.batches(self, items)

    def translate_batch(self, items, language):
        return self.batched(items, language)


class TerminologyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        cache = patch.object(tool, 'CACHE', self.root / 'cache')
        cache.start()
        self.addCleanup(cache.stop)
        self.models = Models()

    def translations(self, rules=None):
        translations = tool.Translations(self.models, rules)
        self.addCleanup(translations.db.close)
        return translations

    def test_config_accepts_and_validates_terminology_without_loading_model(self):
        (self.root / 'CMakeLists.txt').write_text('project(test)\n')
        path = self.root / 'config.json'
        path.write_text(json.dumps({'languages': ['es'], 'repositories': ['.'], 'terminology': GLOSSARY}))
        with patch.object(ContextualModels, '_start') as start:
            values = tool.configuration(path, with_inference=True, with_terminology=True)
            self.assertEqual(values[3], GLOSSARY)
            self.assertEqual(len(tool.configuration(path)), 2)
            start.assert_not_called()

    def test_invalid_rules_are_rejected(self):
        for value in (None, [], {'invalid_code': {}}, {'zz': {}}, {'es': []},
                      {'es': {'': {'preferred': 'Dock'}}},
                      {'es': {'Dock': 'Dock'}}, {'es': {'Dock': {}}},
                      {'es': {'Dock': {'preferred': ''}}},
                      {'es': {'Dock': {'preferred': 1}}},
                      {'es': {'Dock': {'preferred': 'Dock', 'context': []}}},
                      {'es': {'Dock': {'preferred': 'Dock', 'extra': True}}},
                      {'es': {'Dock': {'preferred': 'Dock\x04'}}},
                      {'es': {'Dock': {'preferred': 'Dock', 'context': '\x04'}}},
                      {'es': {'%1 Dock': {'preferred': 'Dock'}}},
                      {'es': {'Dock': {'preferred': 'Dock'}, 'dock': {'preferred': 'Muelle'}}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                tool.terminology_options(value)

    def test_standalone_labels_use_preferences_without_inference_or_batching(self):
        translations = self.translations(GLOSSARY)
        self.assertEqual(translations.translate('Dock', 'es'), 'Dock')
        self.assertEqual(translations.translate('toolbar', 'es'), 'Barra de herramientas')
        self.assertEqual(translations.translate('  Dock ', 'es'), '  Dock ')
        translations.prefetch([('Dock', ''), ('Toolbar', '')], 'es')
        self.models.translate_context.assert_not_called()
        self.models.batched.assert_not_called()

    def test_regional_locales_inherit_and_override_base_rules(self):
        rules = dict(GLOSSARY, es_MX={'Toolbar': {'preferred': 'Barra de Herramientas'}})
        translations = self.translations(rules)
        self.assertEqual(translations.translate('Dock', 'es_MX'), 'Dock')
        self.assertEqual(translations.translate('Toolbar', 'es_MX'), 'Barra de Herramientas')
        self.assertEqual(translations.translate('Toolbar', 'es_ES'), 'Barra de herramientas')
        self.assertEqual(translations.terms('Dock', 'fr'), [])

    def test_longer_strings_receive_matching_terms_and_context(self):
        translations = self.translations(GLOSSARY)
        self.assertEqual(translations.translate('Show the Dock', 'es'), 'Mostrar el Dock')
        reference = self.models.translate_context.call_args.args[2]
        terms = json.loads(reference)['terminology']
        self.assertEqual([term['term'] for term in terms], ['Dock'])
        self.assertIn('distinct from a toolbar', terms[0]['context'])
        self.assertIn('Use the preferred terminology', translation_prompt('Show the Dock', 'es', reference))
        self.assertEqual(translations.terms('Docking hardware', 'es'), [])
        self.assertNotIn('terminology', json.loads(translations.reference('Open files', '', 'es')))

    def test_batched_strings_receive_per_entry_guidance(self):
        translations = self.translations(GLOSSARY)
        translations.prefetch([('Show the Dock', 'Panel'), ('Hide the Dock', 'Panel')], 'es')
        items, language = self.models.batched.call_args.args
        self.assertEqual(language, 'es')
        self.assertTrue(all(json.loads(reference).get('terminology') for _, reference in items))
        self.assertIn("Use each entry's preferred terminology", batch_translation_prompt(items, language))
        self.assertEqual(translations.translate('Show the Dock', 'es', 'Panel'), 'Mostrar el Dock')
        self.models.translate_context.assert_not_called()

    def test_only_matching_rules_change_cache_keys(self):
        before = self.translations()
        after = self.translations(GLOSSARY)
        self.assertNotEqual(before.cache_context('Show the Dock', 'es', ''),
                            after.cache_context('Show the Dock', 'es', ''))
        for source, language in [('Docking hardware', 'es'), ('Open files', 'es'), ('Dock', 'fr')]:
            self.assertEqual(before.cache_context(source, language, ''),
                             after.cache_context(source, language, ''))
        changed = self.translations({'es': dict(GLOSSARY['es'], Dock={'preferred': 'Muelle'})})
        self.assertNotEqual(after.cache_context('Dock', 'es', ''), changed.cache_context('Dock', 'es', ''))
        self.assertEqual(after.cache_context('Toolbar', 'es', ''), changed.cache_context('Toolbar', 'es', ''))

    def test_machine_qt_label_refreshes_and_later_manual_edit_survives(self):
        before = self.translations()
        path = self.root / 'messages.ts'
        path.write_text('<TS><context><name>Panel</name><message><source>Dock</source>'
                        '<translation type="unfinished"/></message></context></TS>')
        self.models.translate_context.return_value = 'Barra de herramientas'
        tool.translate_ts(path, 'es', before)
        after = self.translations(GLOSSARY)
        self.assertEqual(tool.translate_ts(path, 'es', after), 1)
        tree = ET.parse(path)
        self.assertEqual(tree.findtext('.//translation'), 'Dock')
        tree.find('.//translation').text = 'Mi Dock'
        tree.write(path)
        changed = self.translations({'es': {'Dock': {'preferred': 'Muelle'}}})
        self.assertEqual(tool.translate_ts(path, 'es', changed), 0)
        self.assertEqual(ET.parse(path).findtext('.//translation'), 'Mi Dock')

    def test_machine_gettext_label_refreshes_and_manual_edit_survives(self):
        before = self.translations()
        template = self.root / 'messages.pot'
        catalog = tool.polib.POFile()
        catalog.metadata = {'Content-Type': 'text/plain; charset=UTF-8'}
        catalog.append(tool.polib.POEntry(msgid='Dock', msgstr='Barra de herramientas',
            tcomment=before.machine_comment('', [('Dock', 'es', '', 'Barra de herramientas')])))
        catalog.save(str(template))
        after = self.translations(GLOSSARY)
        target = self.root / 'es.po'
        self.assertEqual(tool.translate_po(template, self.root / 'missing.po', target, 'es', after), 1)
        catalog = tool.polib.pofile(str(target))
        self.assertEqual(catalog[0].msgstr, 'Dock')
        catalog[0].msgstr = 'Mi Dock'
        catalog.save(str(template))
        self.assertEqual(tool.translate_po(template, self.root / 'missing.po', target, 'es', after), 0)
        self.assertEqual(tool.polib.pofile(str(target))[0].msgstr, 'Mi Dock')

    def test_wrapped_gettext_records_are_replaced_without_duplicate_blocks(self):
        translations = self.translations(GLOSSARY)
        comment = translations.machine_comment('Reviewed terminology.', [('Dock', 'es', '', 'Dock')])
        catalog = tool.polib.POFile()
        catalog.append(tool.polib.POEntry(msgid='Dock', msgstr='Dock', tcomment=comment))
        path = self.root / 'wrapped.po'
        catalog.save(str(path))
        wrapped = tool.polib.pofile(str(path))[0].tcomment
        self.assertIn('TolkTolk records:\n', wrapped)
        self.assertEqual(translations._records(wrapped), translations._records(comment))
        updated = translations.machine_comment(wrapped, [('Dock', 'es', '', 'Dock')])
        self.assertEqual(updated.count('TolkTolk records:'), 1)
        self.assertEqual(updated.count('contextual:'), 1)
        self.assertIn('Reviewed terminology.', updated)

    def test_context_only_rule_change_refreshes_matching_strings(self):
        before = self.translations(GLOSSARY)
        changed = self.translations({'es': {'Dock': {'preferred': 'Dock', 'context': 'Application launcher panel.'},
                                           'Toolbar': GLOSSARY['es']['Toolbar']}})
        self.assertNotEqual(before.cache_context('Show the Dock', 'es', ''),
                            changed.cache_context('Show the Dock', 'es', ''))
        self.assertEqual(before.cache_context('Toolbar', 'es', ''), changed.cache_context('Toolbar', 'es', ''))

    def test_clipboard_term_invalidates_matching_machine_output_only(self):
        before = self.translations()
        after = self.translations({'es': {'Clipboard': {'preferred': 'portapapeles',
                                                       'context': 'Operating-system copy and paste buffer.'}}})
        source = 'Copy Path to Clipboard'
        marker = before.machine_comment('', [(source, 'es', '', 'Copiar ruta a la cola de copia')])
        self.assertTrue(after.needs_refresh(source, 'Copiar ruta a la cola de copia', 'es', '', marker))
        self.assertFalse(after.needs_refresh(source, 'Copiar ruta al portapapeles', 'es', '', marker))
        self.assertEqual(before.cache_context('Open files', 'es', ''), after.cache_context('Open files', 'es', ''))
        self.models.translate_context.return_value = 'Copiar ruta al portapapeles'
        self.assertEqual(after.translate(source, 'es'), 'Copiar ruta al portapapeles')
        terms = json.loads(self.models.translate_context.call_args.args[2])['terminology']
        self.assertEqual(terms[0]['preferred'], 'portapapeles')

    def test_exact_clipboard_phrase_overrides_term_guidance_without_inference(self):
        translations = self.translations({'es': {
            'Clipboard': {'preferred': 'portapapeles'},
            'Copy Path to Clipboard': {'preferred': 'Copiar ruta al portapapeles'},
        }})
        self.assertEqual(translations.translate('Copy Path to Clipboard', 'es'), 'Copiar ruta al portapapeles')
        self.models.translate_context.assert_not_called()

    def test_package_name_list_can_be_explicitly_preserved(self):
        translations = self.translations({'es': {'git vim tmux': {
            'preferred': 'git vim tmux', 'context': 'Literal space-separated package identifiers.',
        }}})
        self.assertEqual(translations.translate('git vim tmux', 'es'), 'git vim tmux')
        self.assertFalse(translations.untranslated_prose('git vim tmux', 'git vim tmux', 'es'))
        self.models.translate_context.assert_not_called()

    def test_explicit_multiword_loanword_is_not_marked_untranslated(self):
        translations = self.translations({'es': {'Window Manager': {'preferred': 'Window Manager'}}})
        path = self.root / 'messages.ts'
        path.write_text('<TS><context><name>Panel</name><message><source>Window Manager</source>'
                        '<translation type="unfinished"/></message></context></TS>')
        self.assertEqual(tool.translate_ts(path, 'es', translations), 1)
        self.assertIsNone(ET.parse(path).find('.//translation').get('type'))
        self.models.translate_context.assert_not_called()


if __name__ == '__main__':
    unittest.main()
