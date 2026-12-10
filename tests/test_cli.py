#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check CLI configuration selection and usage errors without generating translations."""

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.config = Path(self.temporary.name) / 'config.json'
        self.config.write_text('{}')
        default = patch.object(tool, 'DEFAULT_CONFIG', self.config)
        default.start()
        self.addCleanup(default.stop)

    def test_check_configuration_selection(self):
        cases = [
            ['--check'],
            ['--check', str(self.config)],
            [str(self.config), '--check'],
            ['--check', '--config', str(self.config)],
            ['--config', str(self.config), '--check'],
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments), \
                    patch.object(sys, 'argv', ['tolktolk', *arguments]), \
                    patch.object(tool, 'configuration', return_value=(['es'], [], {}, {})) as config, \
                    patch.object(tool.shutil, 'which', return_value='/tool'), \
                    patch.object(tool, '_report_inspections') as report, \
                    patch.object(tool, 'ContextualModels') as models:
                tool.main()
                config.assert_called_once_with(self.config.resolve(), with_inference=True, with_terminology=True)
                report.assert_called_once_with({})
                models.assert_not_called()

    def test_missing_configuration_has_usage_guidance(self):
        self.config.unlink()
        for arguments in ([], ['--check'], ['--check', str(self.config)],
                          ['--config', str(self.config)]):
            output = io.StringIO()
            with self.subTest(arguments=arguments), \
                    patch.object(sys, 'argv', ['tolktolk', *arguments]), \
                    redirect_stderr(output), self.assertRaises(SystemExit) as error:
                tool.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn('usage:', output.getvalue())
            self.assertIn(f'Configuration file not found: {self.config}', output.getvalue())
            self.assertIn('--config CONFIG', output.getvalue())

    def test_configuration_cannot_be_specified_twice(self):
        output = io.StringIO()
        with patch.object(sys, 'argv', [
            'tolktolk', '--check', str(self.config), '--config', str(self.config),
        ]), redirect_stderr(output), self.assertRaises(SystemExit) as error:
            tool.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn('not both', output.getvalue())

    def test_help_describes_default_configuration(self):
        output = io.StringIO()
        with patch.object(sys, 'argv', ['tolktolk', '--help']), \
                redirect_stdout(output), self.assertRaises(SystemExit) as error:
            tool.main()
        self.assertEqual(error.exception.code, 0)
        self.assertIn(str(self.config), output.getvalue())
        self.assertIn('--check', output.getvalue())


if __name__ == '__main__':
    unittest.main()
