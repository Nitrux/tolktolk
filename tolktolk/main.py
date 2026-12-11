#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Extract, translate, compile, and connect MauiKit application translations."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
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
from babel import Locale, UnknownLocaleError
from babel.messages.plurals import get_plural
from defusedxml.ElementTree import parse as parse_xml

from . import __appname__, __version__, security
from .contextual import ContextualModels, inference_options
from .contexts import RepositoryContext

LOGGER = logging.getLogger(__appname__)

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = (
    Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'tolktolk/config.json'
)
CACHE = Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')) / 'tolktolk'
INDEX = 'https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json'
OPUS_SPANISH_REVISION = '452971fec59e5a4093f8630e55022909dc5beceb'
OPUS_SPANISH_URL = (
    'https://huggingface.co/CristianRojaas/opus-mt-en-es-ct2-int8/resolve/'
    + OPUS_SPANISH_REVISION + '/'
)
OPUS_SPANISH_FILES = {
    'config.json': '72901fbd8abd89fb5cf4a388f26fc681f5c4c58a1e1a88b30b879f107270e7ee',
    'model.bin': '30c5c2de08329c61860777fbe471e2dd413f64adbde543b2848b5ac3b5d6f865',
    'shared_vocabulary.json': '5d57da3a8899ca0a45f085eff04c41553d784a981544702996001911b9dd0af1',
    'source.spm': '4dd547c24816a335e7b0b2e63376a8f1b3cbfc671eda5ab808dd44fdadaa8791',
    'target.spm': 'e236ee6d866b635c0142114f8647f39831f9d92534aa2aad75c942f6a78ad0e3',
}
INCLUDE = 'include("${CMAKE_CURRENT_SOURCE_DIR}/translations/Translations.cmake" OPTIONAL)'
SOURCE_SUFFIXES = {'.cpp', '.cc', '.cxx', '.h', '.hpp', '.qml', '.js'}
# Preserve formatting tokens byte for byte, including Qt and printf placeholders.
FORMATTING = re.compile(
    r'https?://[^\s<>"\']+|<[^>]+>|&(?:#\d+|#x[\da-fA-F]+|\w+);|'
    r'%(?:\d+\$[-+#0 ]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hljztL]*[diuoxXfFeEgGaAcsp]|'
    r'L?[1-9]\d*|L?n)|'
    r'(?<!\d)%(?:[-+#0 ]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hljztL]*[diuoxXfFeEgGaAcsp]|%)|'
    r'\{[^{}]*\}|`[^`]*`|[\n\r\t]|&|\||%'
)
# Code references are immutable even when mixed with translatable prose.
CODE_TOKENS = re.compile(
    r'(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?:(?:::|\.)[A-Za-z_][A-Za-z0-9_]*)+\([^()\n]*\)|'
    r'(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*\((?!(?:s|es)\))[^()\n]*\)|'
    r'(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)+(?![A-Za-z0-9_])|'
    # Short dotted abbreviations (e.g., i.e., p.ej., z.B.) are prose, not identifiers.
    r'(?<![A-Za-z0-9_.])(?=[A-Za-z0-9_.]*[A-Za-z_][A-Za-z0-9_]{2})'
    r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+(?![A-Za-z0-9_])'
)
PROTECTED = re.compile(FORMATTING.pattern + '|' + CODE_TOKENS.pattern)
CAMEL_WORD = re.compile(r'(?<![A-Za-z0-9_])[A-Za-z_]*[a-z][A-Z][A-Za-z0-9_]*(?![A-Za-z0-9_])')
PROPERTY_LIST = re.compile(
    r'\s*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+'
    r'(?:\s+/\s+[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)+\s*'
)


def protected_pattern(source):
    """Protect bare CamelCase names only when they actually occur inside this source."""
    names = sorted({name for name in CAMEL_WORD.findall(source) if name != source.strip()},
                   key=lambda name: (-len(name), name))
    if not names:
        return PROTECTED
    return re.compile(PROTECTED.pattern + r'|(?<![A-Za-z0-9_])(?:'
                      + '|'.join(re.escape(name) for name in names) + r')(?![A-Za-z0-9_])')


def technical_literal(source):
    return (source.strip().casefold() == 'n/a'
            or bool(PROPERTY_LIST.fullmatch(source))
            or not any(char.isalpha() for char in protected_pattern(source).sub('', source)))

INVALID_XML = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


class TranslationError(ValueError):
    """A model response that must remain unpublished and eligible for retry."""


def normalize_formatting(source, result):
    """Remove model-added code quotes around text copied verbatim from the source."""
    def unquote(match):
        quoted, text = match.group(), match.group(2)
        original = re.search(r'(?<!`)(`+)' + re.escape(text) + r'\1(?!`)', source)
        if original:
            return original.group()
        return text if text in source else quoted

    return re.sub(r'(?<!`)(`+)([^`\n]+)\1(?!`)', unquote, result)


def repair_reference(source, reference):
    """Retry with source-specific hints, excluding README prose and neighboring code."""
    original = json.loads(reference)
    data = {key: original[key] for key in ('developer_comment', 'terminology') if original.get(key)}
    context = original.get('translation_context', original.get('context', ''))
    # Qt's class name is extraction metadata; retain disambiguation and plural hints.
    if '\x04' in context:
        context = context.split('\x04', 1)[1]
    context = context.replace('\x1f', '; ').strip()
    if context:
        data['translation_context'] = context
    if 'terminology' in data:
        data['terminology'] = [rule for rule in data['terminology'] if re.search(
            r'(?<!\w)' + re.escape(rule['term']) + r'(?!\w)', source, re.IGNORECASE,
        )]
    data['formatting_constraints'] = {
        'required_tokens': protected_pattern(source).findall(source),
        'rule': 'Keep each listed token exactly as often as listed. Do not add placeholders, percent signs, markup, code references, or line breaks.',
    }
    return json.dumps(data, ensure_ascii=False)


def reference_leak(source, result, reference):
    """Reject reference-only identifiers echoed into an unrelated translation."""
    data = json.loads(reference)
    allowed = source + ' ' + ' '.join(rule['preferred'] for rule in data.get('terminology', []))
    candidates = {name for name in CAMEL_WORD.findall(reference)
                  if not re.search(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])',
                                   allowed, re.IGNORECASE)}
    return any(re.search(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])',
                         result, re.IGNORECASE) for name in candidates)


def invalid_translation(source, result):
    pattern = protected_pattern(source)
    return (bool(INVALID_XML.search(result))
            or Counter(pattern.findall(source)) != Counter(pattern.findall(result)))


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
    """Identify CMake repository sources, gettext domains, and translation APIs."""
    files = files_for(repo)
    cmake = [name for name in files if name.name == 'CMakeLists.txt' or name.suffix == '.cmake']
    cmake_text = '\n'.join(
        security.repository_path(repo, repo / name).read_text() for name in cmake
    )
    if not (repo / 'CMakeLists.txt').is_file():
        raise ValueError(f'{repo}: missing CMakeLists.txt')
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
    native_domains = set(re.findall(
        r'\b(?:bindtextdomain|textdomain)\s*\(\s*"([\w.-]+)"', text,
    ))
    if not domains and not native_domains:
        native_domains.update(re.findall(
            r'\b(?:dgettext|dcgettext|dngettext|dcngettext)\s*\(\s*"([\w.-]+)"', text,
        ))
    domains.update(native_domains)
    domains.discard('')
    has_gettext = bool(re.search(r'\b(?:i18n\w*|xi18n\w*|ki18n\w*|I18N_\w+|gettext|dgettext|dcgettext|ngettext|dngettext|dcngettext)\s*\(', text))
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


def _marian_tokenizer(model_root):
    """Use Marian's separate source/target vocabularies and source EOS token."""
    import sentencepiece  # pylint: disable=import-outside-toplevel

    source = sentencepiece.SentencePieceProcessor(model_file=str(model_root / 'source.spm'))
    target = sentencepiece.SentencePieceProcessor(model_file=str(model_root / 'target.spm'))

    def encode(text):
        """Encode a Marian input, including its required end-of-sentence marker."""
        return source.encode(text, out_type=str) + ['</s>']

    return encode, target.decode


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
        str(model_root / 'model' if (model_root / 'model').is_dir() else model_root),
        device='cpu', compute_type='int8'
    )
    if (model_root / 'source.spm').is_file() and (model_root / 'target.spm').is_file():
        encode, decode = _marian_tokenizer(model_root)
    elif (model_root / 'sentencepiece.model').is_file():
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
    """Run local translation models with the CPU CTranslate2 runtime."""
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
        if code == 'es':
            model_root = CACHE / 'models/opus-en-es' / OPUS_SPANISH_REVISION
            if not model_root.exists():
                self._install_spanish_model(model_root)
        else:
            destination = CACHE / 'models' / code
            metadata_files = list(destination.glob('*/metadata.json'))
            if not metadata_files:
                self._install_model(language, code, destination)
                metadata_files = list(destination.glob('*/metadata.json'))
            model_root = metadata_files[0].parent
        # Bound memory use independently of the number of configured languages.
        self.models.clear()
        self.models[code] = _model_translator(model_root, language, code)
        return self.models[code]

    def _install_spanish_model(self, destination):
        """Install a pinned OPUS-MT model only after all file checksums match."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        LOGGER.info('Downloading OPUS-MT English → Spanish model (first run only)...')
        with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
            stage = Path(temporary) / 'model'
            stage.mkdir()
            for name, expected in OPUS_SPANISH_FILES.items():
                path = stage / name
                with security.open_https(OPUS_SPANISH_URL + name, timeout=120) as response, path.open(
                    'wb'
                ) as output:
                    security.copy_limited(response, output, security.MAX_MODEL_BYTES)
                digest = hashlib.sha256()
                with path.open('rb') as downloaded:
                    for chunk in iter(lambda: downloaded.read(1024 * 1024), b''):
                        digest.update(chunk)
                if digest.hexdigest() != expected:
                    raise ValueError(f'OPUS-MT model checksum mismatch: {name}')
            stage.replace(destination)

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


def untranslated_prose(source, result, language):
    """Flag unchanged English phrases, excluding names, acronyms, and token-only text."""
    if source.strip().casefold() != result.strip().casefold():
        return False
    if Locale.parse(language.split('@')[0]).language == 'en':
        return False
    if PROPERTY_LIST.fullmatch(source):
        return False
    text = FORMATTING.sub('', source).strip()
    # Paths, MIME types, command options, and API examples are not prose.
    if re.fullmatch(r'[\w~@%+.-]*(?:[/\\][\w~@%+.-]+)+', text):
        return False
    if re.fullmatch(r'[\w./+-]+(?:\s+--[\w-]+(?:=[^\s]+)?)+', text):
        return False
    if re.fullmatch(r'[a-z0-9]+(?:[-_][a-z0-9]+)+(?:\s+[a-z0-9]+(?:[-_][a-z0-9]+)+)*', text):
        return False
    prose = re.sub(r'\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\([^()\n]*\)', '', text)
    prose = re.sub(r'\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+', '', prose)
    prose = re.sub(r'\b[A-Za-z_]*[a-z][A-Z]\w*\b', '', prose)
    if not prose.strip(' \t\n/|,;'):
        return False
    words = re.findall(r"[A-Za-z]+(?:[-'][A-Za-z]+)*", text)
    words = [word for word in words if len(word) > 1]
    return len(words) > 1 and any(word.islower() for word in words)


def terminology_options(value):
    """Validate per-locale preferred UI terms without changing formatting tokens."""
    if not isinstance(value, dict):
        raise ValueError('terminology must be an object keyed by locale')
    result = {}
    for language, terms in value.items():
        if not isinstance(language, str) or not re.fullmatch(
            r'[a-z]{2,3}(?:_[A-Za-z]{2,4})?(?:_[A-Z]{2})?(?:@[a-z]+)?', language,
        ):
            raise ValueError(f'Invalid terminology language code: {language!r}')
        try:
            locale = str(Locale.parse(language.split('@')[0]))
        except (ValueError, UnknownLocaleError) as error:
            raise ValueError(f'Invalid terminology language code: {language!r}') from error
        if '@' in language:
            locale += '@' + language.split('@', 1)[1]
        if locale in result or not isinstance(terms, dict):
            raise ValueError(f'terminology.{language} must be a unique locale object')
        normalized = {}
        for term, rule in terms.items():
            if (not isinstance(term, str) or not term.strip() or term != term.strip()
                    or INVALID_XML.search(term) or term.casefold() in normalized):
                raise ValueError(f'terminology.{language} contains an invalid or duplicate term')
            if (not isinstance(rule, dict) or 'preferred' not in rule
                    or set(rule) - {'preferred', 'context'}
                    or not isinstance(rule['preferred'], str) or not rule['preferred'].strip()
                    or not isinstance(rule.get('context', ''), str)
                    or INVALID_XML.search(rule.get('context', ''))):
                raise ValueError(f'terminology.{language}.{term} requires preferred text and optional context')
            if invalid_translation(term, rule['preferred']):
                raise ValueError(f'terminology.{language}.{term} changes formatting tokens or contains invalid characters')
            normalized[term.casefold()] = {'term': term, 'preferred': rule['preferred'],
                                           'context': rule.get('context', '')}
        result[locale] = normalized
    return result


class Translations:
    """Cache machine translations while preserving message formatting tokens."""
    def __init__(self, models, terminology=None):
        """Open the persistent translation cache and retain the model provider."""
        self.terminology = terminology_options({} if terminology is None else terminology)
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
        self.contextual = bool(getattr(type(models), 'contextual', False))
        self.repository_context = None
        self.batch_failed = False

    def set_repository(self, repo, sources):
        """Capture the application and relevant code before translating its catalogs."""
        if self.contextual:
            self.repository_context = RepositoryContext(repo, sources)

    def add_hint(self, source, context, *, locations=(), comment=''):
        if self.repository_context is not None:
            self.repository_context.add_hint(source, context, locations=locations, comment=comment)

    def terms(self, source, language):
        if language is None or not self.terminology:
            return []
        locale = Locale.parse(language.split('@')[0])
        names = [locale.language, str(locale)]
        if '@' in language:
            names.append(str(locale) + '@' + language.split('@', 1)[1])
        rules = {}
        for name in names:
            rules.update(self.terminology.get(name, {}))
        return [rules[key] for key in sorted(rules) if re.search(
            r'(?<!\w)' + re.escape(rules[key]['term']) + r'(?!\w)', source, re.IGNORECASE,
        )]

    def preferred(self, source, language):
        return next((rule['preferred'] for rule in self.terms(source, language)
                     if rule['term'].casefold() == source.strip().casefold()), None)

    def untranslated_prose(self, source, result, language):
        return (untranslated_prose(source, result, language)
                and (self.preferred(source, language) is None
                     or self.preferred(source, language).strip() != result.strip()))

    def reference(self, source, context, language=None):
        if self.repository_context is None:
            reference = json.dumps({'domain': 'Nitrux Linux desktop software', 'context': context})
        else:
            reference = self.repository_context.describe(source, context)
        terms = self.terms(source, language)
        if terms:
            data = json.loads(reference)
            data['terminology'] = terms
            return json.dumps(data, sort_keys=True, ensure_ascii=False)
        return reference

    def cache_context(self, source, language, context):
        if not self.contextual:
            return context
        data = [self.models.identity, language, self.reference(source, context, language)]
        return 'contextual:' + hashlib.sha256(json.dumps(data).encode()).hexdigest()

    @staticmethod
    def _record_block(comment):
        for marker in re.finditer(r'^TolkTolk records:[ \t]*', comment, re.M):
            offset = marker.end()
            offset += len(comment[offset:]) - len(comment[offset:].lstrip())
            try:
                records, length = json.JSONDecoder().raw_decode(comment[offset:])
                if (isinstance(records, list) and all(
                    isinstance(item, list) and len(item) == 2
                    and all(isinstance(value, str) for value in item) for item in records
                )):
                    return records, marker.start(), offset + length
            except ValueError:
                pass
        return [], None, None

    @staticmethod
    def _records(comment):
        return Translations._record_block(comment)[0]

    def plural_context(self, context, language, index):
        if not self.contextual:
            return context
        rule = gettext.c2py(get_plural(Locale.parse(language.split('@')[0])).plural_expr)
        count = next((n for n in [1, 0, *range(2, 201), 1000000] if rule(n) == index), index)
        return context + f'\x1fPlural form {index}; representative count {count}; locale {language}'

    def needs_refresh(self, source, result, language, context, comment):
        """Refresh owned machine output, preserving values edited after generation."""
        if not self.contextual:
            return False
        key = self.cache_context(source, language, context)
        digest = hashlib.sha256(result.encode()).hexdigest()
        records = self._records(comment)
        if records:
            owned = [record for record in records if record[0] == digest]
            invalid_format = (invalid_translation(source, result)
                              or reference_leak(source, result, self.reference(source, context, language)))
            invalid_name = self.is_project_name(source) and result != source
            return bool(owned) and ([digest, key] not in owned or invalid_format or invalid_name)
        current = self.db.execute(
            'SELECT result FROM translations WHERE language=? AND context=? AND source=?',
            (language, key, source),
        ).fetchone()
        if current is not None and current[0] == result:
            return (invalid_translation(source, result)
                    or reference_leak(source, result, self.reference(source, context, language))
                    or (self.is_project_name(source) and result != source))
        legacy_context = context.split('\x1f', 1)[0]
        legacy = self.db.execute(
            'SELECT result FROM translations WHERE language=? AND context=? AND source=?',
            (language, legacy_context, source),
        ).fetchone()
        return legacy is not None and legacy[0] == result

    def machine_comment(self, comment, records, preserved=()):
        """Record each generated value and its model/context identity."""
        marker = 'Machine translated by TolkTolk.'
        if not self.contextual:
            return comment if marker in comment else (comment + '\n' + marker).strip()
        previous, start, end = self._record_block(comment)
        updated = [[hashlib.sha256(result.encode()).hexdigest(),
                    self.cache_context(source, language, context)]
                   for source, language, context, result in records]
        # Keep ownership of untouched plural forms without claiming manually edited values.
        hashes = {hashlib.sha256(result.encode()).hexdigest() for result in preserved}
        updated.extend(record for record in previous if record[0] in hashes and record not in updated)
        if start is not None:
            comment = comment[:start] + comment[end:]
        lines = comment.splitlines()
        if marker not in comment:
            lines.append(marker)
        lines.append('TolkTolk records: ' + json.dumps(sorted(updated)))
        return '\n'.join(lines).strip()

    def is_project_name(self, source):
        return (self.contextual and self.repository_context is not None
                and source.casefold() in self.repository_context.project_names)

    def _contextual_result(self, source, language, reference):
        """Share isolated semantic retries between direct and prefetched requests."""
        result = self.models.translate_context(source, language, reference)
        if not isinstance(result, str):
            return result
        result = normalize_formatting(source, result)
        if (invalid_translation(source, result) or reference_leak(source, result, reference)
                or self.untranslated_prose(source, result, language)):
            result = self.models.translate_context(
                source, language, repair_reference(source, reference), repair=True,
            )
            if isinstance(result, str):
                result = normalize_formatting(source, result)
        return result

    def translate(self, source, language, context=''):
        """Translate with UI context, caching by model, locale, and context fingerprint."""
        if (not source.strip() or self.is_project_name(source)
                or (self.contextual and technical_literal(source))):
            return source
        preferred = self.preferred(source, language)
        if preferred is not None:
            return source[:len(source) - len(source.lstrip())] + preferred + source[len(source.rstrip()):]
        pattern = protected_pattern(source)
        reference = self.reference(source, context, language) if self.contextual else None
        cache_context = self.cache_context(source, language, context)
        row = self.db.execute(
            'SELECT result FROM translations WHERE language=? AND context=? AND source=?',
            (language, cache_context, source),
        ).fetchone()
        if (row and not self.untranslated_prose(source, row[0], language)
                and not invalid_translation(source, row[0])
                and not (reference and reference_leak(source, row[0], reference))):
            return row[0]
        translate = self.models.ensure(language)
        if translate is None:
            result = source
        elif self.contextual:
            result = self._contextual_result(source, language, reference)
            leading = pattern.match(source)
            if (leading and leading.group() not in result
                    and invalid_translation(source, result)):
                separator = re.match(r'[.,:;!?]*\s*', source[leading.end():]).group()
                restored = leading.group() + separator + result
                if not invalid_translation(source, restored):
                    result = restored
            if (Counter(pattern.findall(source)) != Counter(pattern.findall(result))
                    and pattern.search(source)):
                # Restore tokens ourselves if the model still cannot copy them faithfully.
                def translate_fragment(fragment):
                    prefix = re.match(r'^\W*', fragment)
                    separator = prefix.group() if prefix else ''
                    prose = fragment[len(separator):]
                    if not any(char.isalpha() for char in prose):
                        return fragment
                    result = normalize_formatting(prose, self.models.translate_context(
                        prose, language, repair_reference(prose, reference), repair=True,
                    ))
                    if invalid_translation(prose, result):
                        # Keep the last retry focused on the fragment itself.
                        fragment_reference = json.loads(repair_reference(prose, reference))
                        fragment_reference['fragment_instruction'] = (
                            'Translate only the supplied fragment. Do not copy placeholders, '
                            'line breaks, or other parts of the surrounding message.'
                        )
                        result = normalize_formatting(prose, self.models.translate_context(
                            prose, language, json.dumps(fragment_reference), repair=True,
                        ))
                    return separator + result

                result = self.protected_fragments(source, translate_fragment)
        else:
            candidate = translate(source) if source.strip() else source
            if Counter(pattern.findall(source)) == Counter(pattern.findall(candidate)):
                result = candidate
            else:
                result = self.protected_fragments(source, translate)
            if self.untranslated_prose(source, result, language):
                result = self.protected_fragments(source, lambda text: translate(text.lower()))
        if source.strip() and not result.strip():
            raise TranslationError(f'Empty machine translation for {source!r}')
        if INVALID_XML.search(result):
            raise TranslationError(f'Translation contains invalid XML characters: {source!r}')
        if Counter(pattern.findall(source)) != Counter(pattern.findall(result)):
            raise TranslationError(
                f'Translation changed formatting tokens: {source!r}; '
                f'expected {pattern.findall(source)!r}, received {pattern.findall(result)!r}'
            )
        if reference and reference_leak(source, result, reference):
            raise TranslationError(f'Translation included unrelated reference identifiers: {source!r}')
        if self.untranslated_prose(source, result, language):
            self.db.execute(
                'DELETE FROM translations WHERE language=? AND context=? AND source=?',
                (language, cache_context, source),
            )
            self.db.commit()
            LOGGER.warning('%s: model left prose untranslated; will retry: %r', language, source)
            return source
        self.db.execute(
            'INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?)',
            (language, cache_context, source, result),
        )
        self.db.commit()
        return result

    def _prefetch_individual(self, entries, language, parallel):
        """Run bounded independent requests; keep SQLite writes in the caller thread."""
        if not entries:
            return
        self.models.ensure(language)
        LOGGER.info('%s: generating %s uncached entries with %s independent requests',
                    language, len(entries), parallel)
        executor = ThreadPoolExecutor(max_workers=parallel)
        pending = {}
        remaining = iter(entries)

        def submit_next():
            entry = next(remaining, None)
            if entry is not None:
                source, _, _, reference = entry
                pending[executor.submit(self._contextual_result, source, language, reference)] = entry

        try:
            for _ in range(parallel):
                submit_next()
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    source, _, key, reference = pending.pop(future)
                    try:
                        result = future.result()
                    except (OSError, ValueError, RuntimeError):
                        result = None  # Let translate() handle normal retries and reporting.
                    if isinstance(result, str):
                        result = normalize_formatting(source, result)
                        if (result.strip() and not self.untranslated_prose(source, result, language)
                                and not invalid_translation(source, result)
                                and not reference_leak(source, result, reference)):
                            self.db.execute('INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?)',
                                            (language, key, source, result))
                            self.db.commit()
                    submit_next()
        except BaseException:
            for future in pending:
                future.cancel()
            # Closing the owned server unblocks in-flight HTTP reads on interruption.
            self.models.close()
            raise
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

    def prefetch(self, requests, language):
        """Prefetch uncached entries with independent requests or optional model batches."""
        individual = self.batch_failed or getattr(self.models, 'batch_size', 1) == 1
        parallel = getattr(self.models, 'parallel_requests', 1)
        if (not self.contextual or (individual and parallel == 1)
                or (not individual and not callable(getattr(type(self.models), 'translate_batch', None)))
                or Locale.parse(language.split('@')[0]).language == 'en'):
            return
        groups = {}
        seen = set()
        for source, context in requests:
            if (technical_literal(source)
                    or self.is_project_name(source) or self.preferred(source, language) is not None):
                continue
            key = self.cache_context(source, language, context)
            if (source, key) in seen:
                continue
            seen.add((source, key))
            reference = self.reference(source, context, language)
            row = self.db.execute(
                'SELECT result FROM translations WHERE language=? AND context=? AND source=?',
                (language, key, source),
            ).fetchone()
            if (row and not self.untranslated_prose(source, row[0], language)
                    and not invalid_translation(source, row[0])
                    and not reference_leak(source, row[0], reference)):
                continue
            data = json.loads(reference)
            component = context.split('\x1f', 1)[0].split('\x04', 1)[0]
            snippets = data.get('source_snippets', [])
            if snippets:
                component = snippets[0]['file']
            groups.setdefault(component, []).append((source, context, key, reference))
        if individual:
            self._prefetch_individual([entry for entries in groups.values() for entry in entries],
                                      language, parallel)
            return
        for entries in groups.values():
            lookup = {(source, reference): (context, key)
                      for source, context, key, reference in entries}
            items = [(source, reference) for source, _, _, reference in entries]
            for batch in self.models.batches(items):
                if len(batch) < 2:
                    continue
                try:
                    results = self.models.translate_batch(batch, language)
                    if len(results) != len(batch):
                        raise RuntimeError('Batch returned an incorrect number of translations')
                except (OSError, ValueError, RuntimeError) as error:
                    self.batch_failed = True
                    LOGGER.warning(
                        'Batch translation failed; using individual requests for the rest of this run: %s', error,
                    )
                    return
                rows = []
                for (source, reference), result in zip(batch, results):
                    if isinstance(result, str):
                        result = normalize_formatting(source, result)
                    if (not isinstance(result, str) or not result.strip()
                            or self.untranslated_prose(source, result, language)
                            or invalid_translation(source, result)
                            or reference_leak(source, result, reference)):
                        continue
                    _, key = lookup[source, reference]
                    rows.append((language, key, source, result))
                if rows:
                    self.db.executemany('INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?)', rows)
                    self.db.commit()

    def needs_retry(self, source, result, language, context=''):
        """Recognize unchanged prose whose catalog value matches our cached output."""
        if not self.untranslated_prose(source, result, language):
            return False
        row = self.db.execute(
            'SELECT result FROM translations WHERE language=? AND context=? AND source=?',
            (language, context, source),
        ).fetchone()
        return row is not None and row[0] == result

    def protected_fragments(self, source, translate):
        """Translate text between protected tokens without modifying those tokens."""
        # If a model alters tokens, translate only the text between them.
        parts = []
        position = 0
        for token in protected_pattern(source).finditer(source):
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
        text = re.sub(r'\b(i18nd(?:cp|c|p)?|dgettext|dcgettext|dngettext|dcngettext)\s*\(\s*"([\w.-]+)"', domain_call, text)
        target = sanitized / source
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    native_keywords = ['_:1', 'N_:1', 'gettext:1', 'dgettext:2', 'dcgettext:2', 'ngettext:1,2',
                       'dngettext:2,3', 'dcngettext:2,3']
    # These wrappers translate Toma's notification arguments at runtime.
    if any(re.search(r'\b(?:dgettext|dngettext)\s*\(\s*"' + re.escape(domain) + r'"',
                     (sanitized / source).read_text()) for source in sources):
        native_keywords += ['translated:1', 'translatedFormat:1', 'translatedPlural:1,2',
                            'translatedPluralFormat:1,2']
    source_list = destination.parent / 'sources.txt'
    source_list.write_text('\n'.join(str(p) for p in sources) + '\n')
    run(
        [
            'xgettext',
            '--language=C++',
            '--from-code=UTF-8',
            '--keyword',
            *[f'--keyword={keyword}' for keyword in KEYWORDS + native_keywords],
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
    plans = []
    requests = []
    for entry in catalog:
        if entry.obsolete:
            continue
        base_context = entry.msgctxt or ''
        translations.add_hint(entry.msgid, base_context,
                              locations=entry.occurrences, comment=entry.comment)
        if entry.msgid_plural:
            translations.add_hint(entry.msgid_plural, base_context,
                                  locations=entry.occurrences, comment=entry.comment)
        machine = 'Machine translated by TolkTolk.' in entry.tcomment

        def needs_retry(source, result, context):
            if translations.contextual:
                return translations.needs_refresh(source, result, language, context, entry.tcomment)
            return (translations.untranslated_prose(source, result, language)
                    and (machine or translations.needs_retry(source, result, language, context)))

        if entry.msgid_plural:
            # Templates and merged catalogs can retain the source language's forms.
            entry.msgstr_plural = {
                index: entry.msgstr_plural.get(index, entry.msgstr_plural.get(str(index), ''))
                for index in range(plural.num_plurals)
            }
            values = []
            for index in range(plural.num_plurals):
                key = index if index in entry.msgstr_plural else str(index)
                source = entry.msgid if witnesses.get(index) == 1 else entry.msgid_plural
                context = translations.plural_context(base_context, language, index)
                values.append((key, source, context, entry.msgstr_plural.get(key, '')))
        else:
            values = [(None, entry.msgid, base_context, entry.msgstr)]
        if entry.translated() and not any(needs_retry(src, result, ctx)
                                         for _, src, ctx, result in values):
            continue
        selected = []
        preserved = []
        for key, source, context, existing in values:
            if (entry.msgid_plural and 'fuzzy' not in entry.flags and existing
                    and not needs_retry(source, existing, context)):
                preserved.append(existing)
                continue
            selected.append((key, source, context))
            requests.append((source, context))
        plans.append((entry, selected, preserved))
    translations.prefetch(requests, language)
    for entry, selected, preserved in plans:
        unresolved = False
        records = []
        for key, source, context in selected:
            try:
                result = translations.translate(source, language, context)
            except TranslationError as error:
                LOGGER.warning('%s: %s; entry remains fuzzy', language, error)
                result = source
                unresolved = True
            if key is None:
                entry.msgstr = result
            else:
                entry.msgstr_plural[key] = result
            records.append((source, language, context, result))
            unresolved |= translations.untranslated_prose(source, result, language)
        entry.flags = [flag for flag in entry.flags if flag != 'fuzzy']
        if unresolved:
            entry.flags.append('fuzzy')
        entry.tcomment = translations.machine_comment(entry.tcomment, records, preserved)
        changed += int(not unresolved)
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
    plans = []
    requests = []
    for context in root.findall('context'):
        name = context.findtext('name', '')
        for message in context.findall('message'):
            translation = message.find('translation')
            if translation is not None and translation.get('type') in {'obsolete', 'vanished'}:
                continue
            if translation is None:
                translation = ET.SubElement(message, 'translation', {'type': 'unfinished'})
            if (translations is None and translation.get('type') != 'unfinished'
                    and (translation.text or list(translation))):
                continue
            source = message.findtext('source', '')
            cache_context = name + '\x04' + message.findtext('comment', '')
            original_comment = message.findtext('translatorcomment', '')
            machine = 'Machine translated by TolkTolk.' in original_comment
            translations.add_hint(source, cache_context,
                                  comment=message.findtext('extracomment', ''))

            def needs_retry(result, context):
                if translations.contextual:
                    return translations.needs_refresh(source, result, language, context, original_comment)
                return (translations.untranslated_prose(source, result, language)
                        and (machine or translations.needs_retry(source, result, language, context)))

            finished = translation.get('type') != 'unfinished' and bool(
                translation.text or list(translation)
            )
            numerus = message.get('numerus') == 'yes'
            forms = translation.findall('numerusform') if numerus else [translation]
            contexts = [translations.plural_context(cache_context, language, index)
                        if numerus else cache_context for index in range(len(forms))]
            if finished and not any(needs_retry(form.text or '', context)
                                    for form, context in zip(forms, contexts)):
                continue
            if not forms:
                raise ValueError(f'{path}: Qt did not supply plural forms for {source!r}')
            selected = []
            preserved = []
            for form, context in zip(forms, contexts):
                if finished and not needs_retry(form.text or '', context):
                    preserved.append(form.text or '')
                    continue
                selected.append((form, context))
                requests.append((source, context))
            plans.append((message, translation, source, original_comment, selected, preserved))
    if translations is not None:
        translations.prefetch(requests, language)
    for message, translation, source, original_comment, selected, preserved in plans:
        unresolved = False
        records = []
        for form, context in selected:
            try:
                form.text = translations.translate(source, language, context)
            except TranslationError as error:
                LOGGER.warning('%s: %s; entry remains unfinished', language, error)
                form.text = source
                unresolved = True
            records.append((source, language, context, form.text))
            unresolved |= translations.untranslated_prose(source, form.text, language)
        if unresolved:
            translation.set('type', 'unfinished')
        else:
            translation.attrib.pop('type', None)
        comment = message.find('translatorcomment')
        if comment is None:
            comment = ET.Element('translatorcomment')
            message.insert(list(message).index(translation), comment)
        comment.text = translations.machine_comment(original_comment, records, preserved)
        changed += int(not unresolved)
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
            # Preserve an existing native gettext install layout (for example Toma).
            native_mo = repo / 'po' / language / 'LC_MESSAGES' / (domain + '.mo')
            relative_mo = (native_mo if native_mo.is_file() else
                           repo / 'translations/locale' / language / 'LC_MESSAGES' / (domain + '.mo'))
            outputs[relative_mo] = mo
            LOGGER.info('%s/%s: %s updated gettext entries', domain, language, count)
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
        LOGGER.info('Qt/%s: %s updated entries', language, count)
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
    translations.set_repository(repo, sources)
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


def configuration(path, *, with_inference=False, with_terminology=False):
    """Validate a user configuration and resolve its languages and repository paths."""
    config = json.loads(path.read_text())
    if (not isinstance(config, dict) or not {'languages', 'repositories'} <= set(config)
            or set(config) - {'languages', 'repositories', 'inference', 'terminology'}):
        raise ValueError('Configuration must contain languages and repositories, with optional inference and terminology')
    inference = inference_options(config.get('inference', {}), path.parent)
    terminology = config.get('terminology', {})
    terminology_options(terminology)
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
    result = (languages, repositories)
    if with_inference:
        result += (inference,)
    if with_terminology:
        result += (terminology,)
    return result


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
    parser.add_argument(
        'config_path', nargs='?', type=Path, metavar='CONFIG',
        help=f'Configuration file (default: {DEFAULT_CONFIG})',
    )
    parser.add_argument('--config', type=Path, help='Configuration file (alternative to CONFIG)')
    parser.add_argument(
        '--check',
        action='store_true',
        help='Inspect selected repositories without downloading models or editing repositories',
    )
    args = parser.parse_args()
    if args.config_path is not None and args.config is not None:
        parser.error('Specify the configuration file either as CONFIG or with --config, not both')
    config_path = (args.config_path or args.config or DEFAULT_CONFIG).resolve()
    if not config_path.is_file():
        parser.error(
            f'Configuration file not found: {config_path}. '
            'Create it or select an existing file with CONFIG or --config CONFIG.'
        )
    languages, repositories, inference, terminology = configuration(
        config_path, with_inference=True, with_terminology=True,
    )
    for tool in ['git', 'xgettext', 'msgmerge', 'msgfmt']:
        if not shutil.which(tool):
            raise RuntimeError(f'Required executable is unavailable: {tool}')
    inspected = {repo: inspect_repo(repo) for repo in repositories}
    if args.check:
        _report_inspections(inspected)
        return
    with lock(), ContextualModels(CACHE, **inference) as models:
        for language in languages:
            models.validate_language(language)
        # Load the shared model before changing any selected repository.
        for language in languages:
            models.ensure(language)
        translations = Translations(models, terminology)
        try:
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
        finally:
            translations.db.close()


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
    except KeyboardInterrupt:
        LOGGER.info('Translation interrupted.')
        return 130
    except (OSError, ValueError, RuntimeError) as error:
        LOGGER.error('%s', error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(entrypoint())
