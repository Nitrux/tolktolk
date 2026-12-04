#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Extract, translate, compile, and connect MauiKit application translations."""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime
from email.utils import format_datetime
from contextlib import contextmanager
import fcntl
import gettext
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import polib
from babel import Locale
from babel.messages.plurals import get_plural
from defusedxml.ElementTree import parse as parse_xml

from . import __appname__, __version__, security

LOGGER = logging.getLogger(__appname__)

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = (
    Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tolktolk/config.json'
)
CACHE = Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')) / 'tolktolk'
INDEX = 'https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json'
INCLUDE = 'include("${CMAKE_CURRENT_SOURCE_DIR}/translations/Translations.cmake" OPTIONAL)'
SOURCE_SUFFIXES = {'.cpp', '.cc', '.cxx', '.h', '.hpp', '.qml', '.js'}
# Preserve formatting tokens byte for byte, including Qt and printf placeholders.
PROTECTED = re.compile(
    r'https?://[^\s<>"\']+|<[^>]+>|&(?:#\d+|#x[\da-fA-F]+|\w+);|'
    r'%(?:(?:\d+\$)?[-+#0 ]*(?:\d+|\*)?(?:\.(?:\d+|\*))?'
    r'[hljztL]*[diuoxXfFeEgGaAcsp]|L?[1-9]\d*|L?n|%)|'
    r'\{[^{}]*\}|`[^`]*`|[\n\r\t]|&(?=\w)'
)
KEYWORDS = [
    'i18n:1', 'i18nc:1c,2', 'i18np:1,2', 'i18ncp:1c,2,3',
    'i18nd:2', 'i18ndc:2c,3', 'i18ndp:2,3', 'i18ndcp:2c,3,4',
    'xi18n:1', 'xi18nc:1c,2', 'xi18np:1,2', 'xi18ncp:1c,2,3',
    'I18N_NOOP:1', 'I18NC_NOOP:1c,2', 'I18N_NOOP2:1c,2',
    'ki18n:1', 'ki18nc:1c,2', 'ki18np:1,2', 'ki18ncp:1c,2,3',
]


def run(arguments, *, cwd=None):
    """Run a command and return its standard output, raising on failure."""
    result = subprocess.run([str(arg) for arg in arguments], cwd=cwd,
                            text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{' '.join(map(str, arguments[:2]))}: {result.stderr or result.stdout}")
    return result.stdout


def write(path, content, *, root=None):
    """Replace a file atomically without following output symlinks."""
    data = content if isinstance(content, bytes) else content.encode('utf-8')
    if root is None:
        root = path.parent
        while not root.exists() and not root.is_symlink():
            root = root.parent
    security.atomic_write(root, path, data)


def files_for(repo):
    """Use tracked and nonignored sources, never build trees or the .git directory."""
    paths = run(
        ['git', '-c', 'core.fsmonitor=false', 'ls-files', '-z',
         '--cached', '--others', '--exclude-standard'], cwd=repo,
    )
    return sorted(
        {
            Path(name)
            for name in paths.split('\0')
            if name
            and 'translations' not in Path(name).parts
            and not any(part.startswith(('build', 'cmake-build', '.')) for part in Path(name).parts)
            and (repo / name).is_file()
        }
    )


def inspect_repo(repo):
    """Validate a MauiKit repository and identify its sources, domains, and translation APIs."""
    files = files_for(repo)
    cmake = [name for name in files if name.name == 'CMakeLists.txt' or name.suffix == '.cmake']
    cmake_text = '\n'.join(
        security.repository_path(repo, repo / name).read_text() for name in cmake
    )
    # Remove line comments so commented-out dependencies do not qualify a repository.
    if not re.search(r'find_package\s*\(\s*MauiKit', re.sub(r'(?m)#.*$', '', cmake_text), re.I):
        raise ValueError(f'{repo}: no CMake MauiKit dependency found')
    sources = [name for name in files if name.suffix in SOURCE_SUFFIXES]
    text = '\n'.join(security.repository_path(repo, repo / name).read_text(errors='replace')
        for name in sources)
    # Prefer the runtime domain; project/repository names need not match it.
    domains = set(
        re.findall(
            r'setApplicationDomain\(\s*(?:(?:QByteArrayLiteral|QStringLiteral)\()?"([\w.-]+)"', text
        )
    )
    domains.update(re.findall(r'TRANSLATION_DOMAIN\s*=\s*\\?"([\w.-]+)', cmake_text))
    domains.discard('')
    has_gettext = bool(re.search(r'\b(?:i18n\w*|xi18n\w*|ki18n\w*|I18N_\w+)\s*\(', text))
    if has_gettext and not domains:
        raise ValueError(f'{repo}: cannot determine the gettext domain from the source')
    has_qt = bool(
        re.search(r'\b(?:qsTr|qsTranslate|qsTrId|tr|QT_TR_NOOP|QT_TRANSLATE_NOOP)\s*\(', text)
    )
    return sources, sorted(domains), has_gettext, has_qt


def _download_model(package, language, directory):
    """Download a model archive using its available HTTPS mirrors."""
    archive = directory / 'model.zip'
    errors = []
    for link in package['links']:
        if not link.startswith('https://'):
            continue
        try:
            request = urllib.request.Request(
                link, headers={'User-Agent': f'TolkTolk/{__version__}'},
            )
            with security.open_https(request, timeout=120) as response, archive.open(
                'wb'
            ) as output:
                security.copy_limited(response, output, security.MAX_MODEL_BYTES)
            return archive
        except OSError as error:
            errors.append(str(error))
    raise RuntimeError(f'Cannot download {language} model: {errors}')


def _unpack_model(archive, unpacked, language, code):
    """Extract a model archive and verify its paths, language pair, and model data."""
    with zipfile.ZipFile(archive) as model_zip:
        entries = model_zip.infolist()
        if (len(entries) > security.MAX_ARCHIVE_FILES
                or sum(entry.file_size for entry in entries) > security.MAX_UNPACKED_BYTES):
            raise ValueError('Model archive exceeds the permitted extraction size')
        for entry in entries:
            if stat.S_IFMT(entry.external_attr >> 16) not in {0, stat.S_IFREG, stat.S_IFDIR}:
                raise ValueError('Model archive contains a special file')
            if not (unpacked / entry.filename).resolve().is_relative_to(unpacked.resolve()):
                raise ValueError('Unsafe model archive path')
        model_zip.extractall(unpacked)
    roots = list(unpacked.glob('*/metadata.json'))
    if len(roots) != 1:
        raise ValueError(f'{language}: invalid model package')
    metadata = json.loads(roots[0].read_text())
    if metadata['from_code'] != 'en' or metadata['to_code'] != code:
        raise ValueError('Model package language mismatch')
    if not (roots[0].parent / 'model/model.bin').is_file():
        raise ValueError('Missing CTranslate2 model')


def _sentencepiece_tokenizer(model_root):
    """Return SentencePiece encoding and decoding functions for a model."""
    # Keep native model libraries lazy so repository checks do not initialize them.
    import sentencepiece  # pylint: disable=import-outside-toplevel

    # SentencePiece generates these constructor arguments and methods at runtime.
    # pylint: disable=unexpected-keyword-arg,no-member
    tokenizer = sentencepiece.SentencePieceProcessor(
        model_file=str(model_root / 'sentencepiece.model')
    )

    def encode(source):
        """Encode text into SentencePiece string tokens."""
        return tokenizer.encode(source, out_type=str)

    return encode, tokenizer.decode


def _bpe_tokenizer(model_root, code):
    """Return Moses and BPE encoding and decoding functions for a model."""
    # Load tokenizer libraries only when the selected model needs them.
    # pylint: disable=import-outside-toplevel
    from sacremoses import MosesTokenizer, MosesDetokenizer, MosesPunctNormalizer
    from subword_nmt.apply_bpe import BPE

    with (model_root / 'bpe.model').open() as stream:
        bpe = BPE(stream)
    normalizer = MosesPunctNormalizer(lang='en')
    tokenizer = MosesTokenizer(lang='en')
    detokenizer = MosesDetokenizer(lang=code)

    def encode(source):
        """Normalize and tokenize English text before applying BPE."""
        tokens = tokenizer.tokenize(normalizer.normalize(source), return_str=True)
        return bpe.process_line(tokens).split()

    def decode(tokens):
        """Merge BPE tokens and detokenize them in the target language."""
        return detokenizer.detokenize(' '.join(tokens).replace('@@ ', '').split())

    return encode, decode


def _model_translator(model_root, language, code):
    """Create a CPU translator using the tokenizer supplied by a model package."""
    # Initializing the native runtime is unnecessary for repository checks.
    import ctranslate2  # pylint: disable=import-outside-toplevel

    translator = ctranslate2.Translator(
        str(model_root / 'model'), device='cpu', compute_type='int8'
    )
    if (model_root / 'sentencepiece.model').is_file():
        encode, decode = _sentencepiece_tokenizer(model_root)
    elif (model_root / 'bpe.model').is_file():
        encode, decode = _bpe_tokenizer(model_root, code)
    else:
        raise ValueError(f'{language}: unsupported model tokenizer')

    def translate(source):
        """Translate a message without silently truncating its input."""
        tokens = encode(source)
        if len(tokens) > 512:
            raise ValueError(f'{language}: UI message exceeds model input length')
        result = translator.translate_batch([tokens], beam_size=4, max_input_length=0,
                                            max_decoding_length=1024)[0]
        return decode(result.hypotheses[0]).strip()

    return translate


class LocalModels:
    """Run Argos model packages directly with the CPU CTranslate2 runtime."""
    def __init__(self):
        """Initialize the model index and loaded translator cache."""
        self.index = None
        self.models = {}

    def language_code(self, language):
        """Map a locale to the corresponding Argos language code."""
        locale = Locale.parse(language.split('@')[0])
        if locale.language == 'zh':
            return (
                'zt' if locale.territory in {'TW', 'HK', 'MO'} or locale.script == 'Hant' else 'zh'
            )
        if locale.language == 'pt' and locale.territory == 'BR':
            return 'pb'
        return locale.language

    def ensure(self, language):
        """Download or load a translator for the locale, returning None for English."""
        code = self.language_code(language)
        if code == 'en':
            return None
        if code in self.models:
            return self.models[code]
        destination = CACHE / 'models' / code
        metadata_files = list(destination.glob('*/metadata.json'))
        if not metadata_files:
            self._install_model(language, code, destination)
            metadata_files = list(destination.glob('*/metadata.json'))
        # Bound memory use independently of the number of configured languages.
        self.models.clear()
        self.models[code] = _model_translator(metadata_files[0].parent, language, code)
        return self.models[code]

    def _install_model(self, language, code, destination):
        """Download and validate an English-to-language model before caching it."""
        if self.index is None:
            LOGGER.info('Downloading translation model index...')
            with security.open_https(INDEX, timeout=60) as response:
                buffer = io.BytesIO()
                security.copy_limited(response, buffer, security.MAX_INDEX_BYTES)
                self.index = json.loads(buffer.getvalue())
        candidates = [p for p in self.index if p['from_code'] == 'en' and p['to_code'] == code]
        if not candidates:
            raise ValueError(f'{language}: no English-to-{code} local model is available')
        package = max(
            candidates, key=lambda p: tuple(int(v) for v in p['package_version'].split('.'))
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        LOGGER.info('Downloading English → %s model (first run only)...', language)
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            directory = Path(directory)
            archive = _download_model(package, language, directory)
            unpacked = directory / 'unpacked'
            _unpack_model(archive, unpacked, language, code)
            unpacked.replace(destination)


class Translations:
    """Cache machine translations while preserving message formatting tokens."""
    def __init__(self, models):
        """Open the persistent translation cache and retain the model provider."""
        security.cache_directory(CACHE)
        database = CACHE / 'translations-v2.sqlite3'
        if database.is_symlink():
            raise ValueError('Refusing a symlinked translation cache')
        self.db = sqlite3.connect(database)
        self.db.execute(
            'CREATE TABLE IF NOT EXISTS translations '
            '(language TEXT, context TEXT, source TEXT, result TEXT, '
            'PRIMARY KEY(language, context, source))'
        )
        self.models = models

    def translate(self, source, language, context=''):
        """Return a cached or new translation while preserving formatting tokens."""
        row = self.db.execute(
            'SELECT result FROM translations WHERE language=? AND context=? AND source=?',
            (language, context, source),
        ).fetchone()
        if row:
            return row[0]
        translate = self.models.ensure(language)
        if translate is None:
            result = source
        else:
            # Try complete sentences first, retaining their grammatical context.
            candidate = translate(source) if source.strip() else source
            if Counter(PROTECTED.findall(source)) == Counter(PROTECTED.findall(candidate)):
                result = candidate
            else:
                result = self.protected_fragments(source, translate)
        if source.strip() and not result.strip():
            raise ValueError(f'Empty machine translation for {source!r}')
        if Counter(PROTECTED.findall(source)) != Counter(PROTECTED.findall(result)):
            raise ValueError(f'Translation changed formatting tokens: {source!r}')
        self.db.execute(
            'INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?)',
            (language, context, source, result),
        )
        self.db.commit()
        return result

    def protected_fragments(self, source, translate):
        """Translate text between protected tokens without modifying those tokens."""
        # If a model alters tokens, translate only the text between them.
        parts = []
        position = 0
        for token in PROTECTED.finditer(source):
            parts.append(self.fragment(source[position:token.start()], translate))
            parts.append(token.group())
            position = token.end()
        parts.append(self.fragment(source[position:], translate))
        result = ''.join(parts)
        return result

    @staticmethod
    def fragment(source, translate):
        """Translate a text fragment while retaining its surrounding whitespace."""
        if not source.strip() or not any(c.isalpha() for c in source):
            return source
        leading = source[:len(source) - len(source.lstrip())]
        trailing = source[len(source.rstrip()):]
        return leading + translate(source.strip()) + trailing


def extract_gettext(repo, sources, destination, domain):
    """Extract messages for one gettext domain into a stable POT catalog."""
    # Domain-specific calls may refer to another installed framework. Extract only
    # calls owned by this catalog, while preserving source-relative locations.
    sanitized = destination.parent / ('sources-' + domain)
    sanitized.mkdir()
    for source in sources:
        text = security.repository_path(repo, repo / source).read_text(errors='replace')
        def domain_call(match):
            """Exclude calls to other gettext domains from this catalog extraction."""
            name, called_domain = match.group(1), match.group(2)
            return (
                (name if called_domain == domain else 'tolktolk_external_' + name)
                + '("'
                + called_domain
                + '"'
            )
        text = re.sub(r'\b(i18nd(?:cp|c|p)?)\s*\(\s*"([\w.-]+)"', domain_call, text)
        target = sanitized / source
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    source_list = destination.parent / 'sources.txt'
    source_list.write_text('\n'.join(str(p) for p in sources) + '\n')
    run(
        [
            'xgettext',
            '--language=C++',
            '--from-code=UTF-8',
            '--keyword',
            *[f'--keyword={keyword}' for keyword in KEYWORDS],
            *[
                f'--flag={keyword.split(":", maxsplit=1)[0]}:{argument}:kde-format'
                for keyword in KEYWORDS
                for argument in keyword.split(':')[1].split(',')
                if not argument.endswith('c')
            ],
            '--add-comments=TRANSLATORS',
            '--sort-output',
            '--force-po',
            '--package-name=' + repo.name,
            '--msgid-bugs-address=https://github.com/Nitrux/' + repo.name + '/issues',
            '--files-from=' + str(source_list),
            '--output=' + str(destination),
        ],
        cwd=sanitized,
    )
    # Extraction timestamps must not create diffs on every invocation.
    catalog = polib.pofile(str(destination))
    catalog.metadata.pop('POT-Creation-Date', None)
    catalog.save(str(destination))


def translate_po(template, existing, destination, language, translations):
    """Merge and translate a PO catalog, save it, and return the changed entry count."""
    if existing.is_file():
        run(
            [
                'msgmerge',
                '--quiet',
                '--no-fuzzy-matching',
                '--no-wrap',
                '--output-file=' + str(destination),
                existing,
                template,
            ]
        )
        catalog = polib.pofile(str(destination))
    else:
        catalog = polib.pofile(str(template))
    plural = get_plural(Locale.parse(language.split('@')[0]))
    catalog.metadata.update({'Language': language, 'MIME-Version': '1.0',
                             'Content-Type': 'text/plain; charset=UTF-8',
                             'Content-Transfer-Encoding': '8bit', 'Plural-Forms': str(plural),
                             'X-Generator': 'TolkTolk'})
    plural_function = gettext.c2py(plural.plural_expr)
    witnesses = {}
    for n in [1, 0, *range(2, 1001), 1000000]:
        witnesses.setdefault(plural_function(n), n)
    changed = 0
    for entry in catalog:
        if entry.obsolete or entry.translated():
            continue
        if entry.msgid_plural:
            for index in range(plural.num_plurals):
                key = index if index in entry.msgstr_plural else str(index)
                if 'fuzzy' not in entry.flags and entry.msgstr_plural.get(key):
                    continue
                source = entry.msgid if witnesses.get(index) == 1 else entry.msgid_plural
                entry.msgstr_plural[key] = translations.translate(
                    source, language, entry.msgctxt or ''
                )
        else:
            entry.msgstr = translations.translate(entry.msgid, language, entry.msgctxt or '')
        entry.flags = [flag for flag in entry.flags if flag != 'fuzzy']
        entry.tcomment = (entry.tcomment + '\nMachine translated by TolkTolk.').strip()
        changed += 1
    catalog.save(str(destination))
    return changed


def qt_tool(name):
    """Return the path to a bundled Qt Linguist executable or raise if missing."""
    # Locate the Qt tools only when Qt catalogs are being processed.
    import PySide6  # pylint: disable=import-outside-toplevel
    tool = Path(PySide6.__file__).parent / name
    if not tool.is_file():
        raise RuntimeError(f'Missing bundled Qt tool: {tool}')
    return tool


def reuse_qt_translations(repo, target, language):
    """Keep finished translations from existing application and vendor TS files."""
    entries = {}
    for source in files_for(repo):
        if source.suffix != '.ts':
            continue
        try:
            root = parse_xml(security.repository_path(repo, repo / source)).getroot()
        except ET.ParseError:
            continue  # A .ts file may be TypeScript rather than a Qt catalog.
        if root.tag != 'TS' or root.get('language', '').replace('-', '_') != language:
            continue
        for context in root.findall('context'):
            for message in context.findall('message'):
                translation = message.find('translation')
                if translation is not None and translation.get('type') not in {
                    'unfinished',
                    'obsolete',
                    'vanished',
                }:
                    key = (
                        context.findtext('name'),
                        message.findtext('source'),
                        message.findtext('comment'),
                        message.get('numerus'),
                        message.get('id'),
                    )
                    entries.setdefault(key, translation)
    tree = parse_xml(target)
    for context in tree.getroot().findall('context'):
        for message in context.findall('message'):
            translation = message.find('translation')
            if translation is not None and translation.get('type') != 'unfinished':
                continue
            key = (
                context.findtext('name'),
                message.findtext('source'),
                message.findtext('comment'),
                message.get('numerus'),
                message.get('id'),
            )
            if key in entries:
                if translation is not None:
                    message.remove(translation)
                message.append(deepcopy(entries[key]))
    tree.write(target, encoding='utf-8', xml_declaration=True)


def translate_ts(path, language, translations):
    """Translate unfinished TS messages, save the catalog, and return the changed count."""
    tree = parse_xml(path)
    root = tree.getroot()
    changed = 0
    for context in root.findall('context'):
        name = context.findtext('name', '')
        for message in context.findall('message'):
            translation = message.find('translation')
            if translation is not None and translation.get('type') in {'obsolete', 'vanished'}:
                continue
            if translation is None:
                translation = ET.SubElement(message, 'translation', {'type': 'unfinished'})
            if translation.get('type') != 'unfinished' and (translation.text or list(translation)):
                continue
            source = message.findtext('source', '')
            cache_context = name + '\x04' + message.findtext('comment', '')
            if message.get('numerus') == 'yes':
                forms = translation.findall('numerusform')
                if not forms:
                    raise ValueError(f'{path}: Qt did not supply plural forms for {source!r}')
                for form in forms:
                    form.text = translations.translate(source, language, cache_context)
            else:
                translation.text = translations.translate(source, language, cache_context)
            translation.attrib.pop('type', None)
            changed += 1
    ET.indent(tree, space='    ')
    tree.write(path, encoding='utf-8', xml_declaration=True)
    return changed


def changelog_entry(repo, languages):
    """Return a new Debian changelog stanza and existing content, or None if absent."""
    path = security.repository_path(repo, repo / 'debian/changelog', writing=True)
    if not path.is_file():
        return None
    content = path.read_text()
    header = re.match(r'^(\S+) \(([^)]+)\) ([^\n]+)\n', content)
    maintainer = re.search(r'^ -- (.+?)  .+$', content, re.M)
    if not header or not maintainer:
        raise ValueError(f'{path}: cannot preserve the existing changelog conventions')
    package, version, remainder = header.groups()
    updated = re.sub(r'\d+(?!.*\d)', lambda match: str(int(match.group()) + 1), version)
    if updated == version:
        raise ValueError(f'{path}: cannot increment the package version')
    date = format_datetime(datetime.now().astimezone())
    stanza = (f'{package} ({updated}) {remainder}\n\n'
              f'  * Update translation catalogs for {", ".join(languages)}.\n\n'
              f' -- {maintainer.group(1)}  {date}\n\n')
    return stanza + content


def expose_generated_files(repo, outputs):
    """Stage Git ignore exceptions for generated files hidden by existing rules."""
    paths = [path.relative_to(repo).as_posix() for path in outputs]
    result = subprocess.run(
        ['git', '-c', 'core.fsmonitor=false', 'check-ignore', '-z', '--stdin'],
        cwd=repo,
        input='\0'.join(paths) + '\0',
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr)
    ignored = [name for name in result.stdout.split('\0') if name]
    if not ignored:
        return
    ignore = security.repository_path(repo, repo / '.gitignore', writing=True)
    content = ignore.read_text() if ignore.is_file() else ''
    exceptions = []
    for name in ignored:
        path = Path(name)
        for ancestor in reversed(path.parents):
            if ancestor == Path('.'):
                continue
            pattern = '!/' + ancestor.as_posix() + '/'
            if pattern not in exceptions:
                exceptions.append(pattern)
        exceptions.append('!/' + name)
    outputs[ignore] = (
        content
        + ('' if not content or content.endswith('\n') else '\n')
        + '\n# Generated application translation catalogs.\n'
        + '\n'.join(exceptions)
        + '\n'
    )


def _gettext_catalogs(repo, languages, translations, inspected, stage):
    """Extract, translate, and compile a repository's gettext catalogs in staging."""
    outputs = {}
    sources, domains = inspected[:2]
    for domain in domains:
        template = stage / (domain + '.pot')
        extract_gettext(repo, sources, template, domain)
        outputs[repo / 'po' / (domain + '.pot')] = template
        for language in languages:
            relative = Path('po') / language / (domain + '.po')
            po = stage / relative
            po.parent.mkdir(parents=True, exist_ok=True)
            count = translate_po(
                template, security.repository_path(repo, repo / relative, writing=True),
                po, language, translations,
            )
            mo = po.with_suffix('.mo')
            run(['msgfmt', '--check', '--check-format', '-o', mo, po])
            outputs[repo / relative] = po
            outputs[repo / 'translations/locale' / language / 'LC_MESSAGES' / (domain + '.mo')] = mo
            LOGGER.info('%s/%s: %s new gettext translations', domain, language, count)
    return outputs


def _qt_catalogs(repo, languages, translations, sources, stage):
    """Extract, translate, and compile Qt catalogs and return their resource paths."""
    outputs = {}
    qm_files = []
    for language in languages:
        relative = Path('translations/qt') / f'messages_{language}.ts'
        ts = stage / relative
        ts.parent.mkdir(parents=True, exist_ok=True)
        existing = security.repository_path(repo, repo / relative, writing=True)
        if existing.is_file():
            shutil.copy2(existing, ts)
        # Omit absolute source locations so the generated TS remains portable.
        run([qt_tool('lupdate'), *[repo / name for name in sources], '-locations', 'none',
             '-no-obsolete', '-source-language', 'en', '-target-language', language, '-ts', ts])
        reuse_qt_translations(repo, ts, language)
        count = translate_ts(ts, language, translations)
        qm = ts.with_suffix('.qm')
        run([qt_tool('lrelease'), '-silent', '-nounfinished', ts, '-qm', qm])
        outputs[repo / relative] = ts
        outputs[(repo / relative).with_suffix('.qm')] = qm
        qm_files.append(Path('qt') / qm.name)
        LOGGER.info('Qt/%s: %s new translations', language, count)
    return outputs, qm_files


def _translation_support(repo, qm_files):
    """Prepare CMake integration and resources for the generated catalogs."""
    outputs = {}
    resource = hashlib.sha256(str(repo.name).encode()).hexdigest()[:16]
    if qm_files:
        qrc = ET.Element('RCC')
        section = ET.SubElement(qrc, 'qresource', {'prefix': '/tolktolk/' + resource})
        # Retain existing languages when they are removed from the configuration.
        retained = {
            p.relative_to(repo / 'translations') for p in (repo / 'translations/qt').glob('*.qm')
        }
        for qm in sorted(retained | set(qm_files)):
            security.repository_path(repo, repo / 'translations' / qm)
            ET.SubElement(section, 'file', {'alias': qm.name}).text = qm.as_posix()
        ET.indent(qrc)
        outputs[repo / 'translations' / f'tolktolk_{resource}.qrc'] = (
            ET.tostring(qrc, encoding='unicode') + '\n'
        )
        outputs[repo / 'translations/translator.cpp'] = (
            (HERE / 'templates/translator.cpp').read_text().replace('@RESOURCE@', resource)
        )
    outputs[repo / 'translations/Translations.cmake'] = (
        (HERE / 'templates/Translations.cmake').read_text().replace('@RESOURCE@', resource)
    )
    cmake = security.repository_path(repo, repo / 'CMakeLists.txt', writing=True)
    text = cmake.read_text()
    if INCLUDE not in text:
        outputs[cmake] = (
            text
            + ('' if text.endswith('\n') else '\n')
            + '\n# Generated translation catalogs.\n'
            + INCLUDE
            + '\n'
        )
    return outputs


def _publish_catalogs(repo, languages, outputs, stage):
    """Publish validated catalogs, ignore exceptions, and any changelog update."""
    for path in outputs:
        security.repository_path(repo, path, writing=True)
    expose_generated_files(repo, outputs)
    changed = any(
        not path.is_file()
        or path.read_bytes()
        != (value.read_bytes() if isinstance(value, Path) else value.encode('utf-8'))
        for path, value in outputs.items()
    )
    if changed:
        changelog = changelog_entry(repo, languages)
        if changelog is not None:
            staged_changelog = stage / 'changelog'
            staged_changelog.write_text(changelog)
            if shutil.which('dpkg-parsechangelog'):
                run(['dpkg-parsechangelog', '-l', staged_changelog])
            outputs[repo / 'debian/changelog'] = staged_changelog
    for path, value in outputs.items():
        write(path, value.read_bytes() if isinstance(value, Path) else value, root=repo)


def generate(repo, languages, translations, inspected):
    """Generate and validate translations before writing a repository's output files."""
    sources, _, has_gettext, has_qt = inspected
    with tempfile.TemporaryDirectory(prefix='tolktolk-') as temporary:
        stage = Path(temporary)
        outputs = {}
        if has_gettext:
            outputs.update(_gettext_catalogs(repo, languages, translations, inspected, stage))
        qm_files = []
        if has_qt:
            qt_outputs, qm_files = _qt_catalogs(repo, languages, translations, sources, stage)
            outputs.update(qt_outputs)
        if not has_gettext and not has_qt:
            LOGGER.info('No marked translation strings found.')
            return
        outputs.update(_translation_support(repo, qm_files))
        # Publish only after every requested catalog in this repository passes validation.
        _publish_catalogs(repo, languages, outputs, stage)


def configuration(path):
    """Validate a user configuration and resolve its languages and repository paths."""
    config = json.loads(path.read_text())
    if set(config) != {'languages', 'repositories'}:
        raise ValueError('Configuration must contain only languages and repositories')
    if not isinstance(config['languages'], list) or not config['languages']:
        raise ValueError('languages must be a nonempty list of locale codes')
    languages = list(dict.fromkeys(config['languages']))
    for language in languages:
        if not isinstance(language, str) or not re.fullmatch(
            r'[a-z]{2,3}(?:_[A-Za-z]{2,4})?(?:_[A-Z]{2})?(?:@[a-z]+)?', language
        ):
            raise ValueError(f'Invalid language code: {language!r}')
        get_plural(Locale.parse(language.split('@')[0]))
    if not isinstance(config['repositories'], list) or not config['repositories']:
        raise ValueError('repositories must be a nonempty list of repository paths')
    repositories = []
    for entry in config['repositories']:
        repo = Path(entry).expanduser()
        if not repo.is_absolute():
            repo = path.parent / repo
        repo = repo.resolve()
        if not (repo / 'CMakeLists.txt').is_file():
            raise ValueError(f'{repo}: missing CMakeLists.txt')
        if repo not in repositories:
            repositories.append(repo)
    return languages, repositories


@contextmanager
def lock():
    """Hold an exclusive cache lock to prevent simultaneous translation runs."""
    security.cache_directory(CACHE)
    descriptor = os.open(CACHE / 'run.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'r+') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Lock is not a regular file')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another translation run is already active') from None
        yield


def _report_inspections(inspected):
    """Report source counts and translation APIs for each inspected repository."""
    for repo, (sources, domains, has_gettext, has_qt) in inspected.items():
        LOGGER.info('%s: %s source files; gettext=%s; Qt=%s',
                    repo.name, len(sources), domains if has_gettext else [], has_qt)


def main():
    """Parse command options and inspect repositories or generate their translations."""
    parser = argparse.ArgumentParser(prog=__appname__, description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        '--check',
        action='store_true',
        help='Inspect selected repositories without downloading models or editing repositories',
    )
    args = parser.parse_args()
    languages, repositories = configuration(args.config.resolve())
    for tool in ['git', 'xgettext', 'msgmerge', 'msgfmt']:
        if not shutil.which(tool):
            raise RuntimeError(f'Required executable is unavailable: {tool}')
    inspected = {repo: inspect_repo(repo) for repo in repositories}
    if args.check:
        _report_inspections(inspected)
        return
    with lock():
        models = LocalModels()
        # Fail unsupported languages before changing any selected repository.
        for language in languages:
            models.ensure(language)
        translations = Translations(models)
        failures = []
        for repo in repositories:
            LOGGER.info('%s:', repo.name)
            try:
                generate(repo, languages, translations, inspected[repo])
            except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
                failures.append(repo.name)
                LOGGER.error('%s: %s', repo.name, error)
        if failures:
            raise RuntimeError('Failed repositories: ' + ', '.join(failures))
        LOGGER.info('Translations generated. Build and install the selected applications normally.')


def configure_logging():
    """Format progress and errors while preserving their output streams."""
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
    output = logging.StreamHandler(sys.stdout)
    output.addFilter(lambda record: record.levelno < logging.ERROR)
    errors = logging.StreamHandler(sys.stderr)
    errors.setLevel(logging.ERROR)
    for handler in (output, errors):
        handler.setFormatter(formatter)
    LOGGER.handlers = [output, errors]
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


def entrypoint():
    """Run the command and return an exit status after reporting supported errors."""
    configure_logging()
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        LOGGER.error('%s', error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(entrypoint())
