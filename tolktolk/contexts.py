#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Collect application and source context without changing repository sources."""
from __future__ import annotations

import json
from pathlib import Path
import re

from . import security


class RepositoryContext:
    """Snapshot relevant source files so translation context stays deterministic."""
    def __init__(self, repo, sources):
        self.repo = Path(repo)
        self.sources = {}
        for source in sorted(sources):
            path = security.repository_path(self.repo, self.repo / source)
            self.sources[str(source)] = path.read_text(errors='replace')
        self.project_names = set()
        name_patterns = (
            r'\bKAboutData\s+\w+\s*\([^;]{0,300}?,\s*(?:i18n|tr|QStringLiteral)\(\s*"([^"\n]+)"',
            r'\bsetApplicationDisplayName\s*\(\s*(?:(?:i18n|tr|QStringLiteral)\(\s*)?"([^"\n]+)"',
        )
        for text in self.sources.values():
            for pattern in name_patterns:
                self.project_names.update(name.casefold() for name in re.findall(pattern, text))
        self.description = ''
        readme = security.repository_path(self.repo, self.repo / 'README.md')
        if readme.is_file():
            prose = []
            for line in readme.read_text(errors='replace').splitlines():
                line = line.strip()
                if re.match(r'^#+\s+(?:Requirements|Installation|Uninstallation|Licens|Issues|Usage|Build|Tests)', line, re.I):
                    break
                if line.startswith('```'):
                    break
                if not line or line.startswith(('#', '<', '>', '!', '[')):
                    continue
                line = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', line)
                line = line.lstrip('-* ').strip('_')
                prose.append(line)
                if sum(map(len, prose)) >= 1200:
                    break
            self.description = '\n'.join(prose)[:1200]
        self.hints = {}
        self.descriptions = {}

    def add_hint(self, source, context, *, locations=(), comment=''):
        value = {'locations': list(locations), 'comment': comment}
        if self.hints.get((source, context)) != value:
            self.hints[source, context] = value
            for key in list(self.descriptions):
                if key[0] == source and key[1].split('\x1f', 1)[0] == context:
                    self.descriptions.pop(key)

    def describe(self, source, context):
        key = source, context
        if key in self.descriptions:
            return self.descriptions[key]
        hint = self.hints.get((source, context.split('\x1f', 1)[0]), {})
        locations = {location[0] for location in hint.get('locations', [])}
        line_hints = {name: int(line) for name, line in hint.get('locations', [])
                      if str(line).isdigit()}
        component = context.split('\x04', 1)[0].casefold()
        candidates = sorted(self.sources, key=lambda name: (
            name not in locations, Path(name).stem.casefold() != component, name,
        ))
        snippets = []
        literals = [json.dumps(source, ensure_ascii=False), json.dumps(source, ensure_ascii=True)]
        for name in candidates:
            text = self.sources[name]
            offsets = [match.start() for literal in set(literals) if literal
                       for match in re.finditer(re.escape(literal), text)]
            if not offsets:
                continue
            if name in line_hints:
                offset = min(offsets, key=lambda position: abs(
                    text.count('\n', 0, position) + 1 - line_hints[name]
                ))
            else:
                offset = min(offsets)
            lines = text.splitlines()
            line = text.count('\n', 0, offset)
            first_line = max(0, line - 4)
            snippet = '\n'.join(lines[first_line:line + 5])
            if len(snippet) > 1400:
                block_start = sum(len(value) + 1 for value in lines[:first_line])
                start = max(0, offset - block_start - 600)
                snippet = snippet[start:start + 1400]
            snippets.append({'file': name, 'line': line + 1, 'source': snippet})
            if len(snippets) == 2:
                break
        data = {
            'project': self.repo.name,
            'description': self.description,
            'domain': 'Nitrux Linux desktop and MauiKit software',
            'translation_context': context,
            'developer_comment': hint.get('comment', ''),
            'source_snippets': snippets,
        }
        result = json.dumps(data, ensure_ascii=False, sort_keys=True)
        self.descriptions[key] = result
        return result
