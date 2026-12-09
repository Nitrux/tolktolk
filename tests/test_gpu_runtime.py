#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Check JSON selection and automatic download of the Vulkan runtime."""
import hashlib
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tolktolk import main as tool
from tolktolk.contextual import ContextualModels, RUNTIME_VERSION, inference_options


class GpuRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def archive(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for name, data in [('llama-server', b'GPU runtime'), ('libggml-vulkan.so', b'GPU backend')]:
                entry = tarfile.TarInfo(f'llama-{RUNTIME_VERSION}/{name}')
                entry.mode = 0o755
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        return buffer.getvalue()

    def test_json_boolean_enables_managed_gpu_runtime(self):
        settings = inference_options({'gpu-server': True, 'gpu_layers': 'auto'}, self.root)
        self.assertTrue(settings['gpu_server'])
        self.assertIsNone(settings['server'])
        self.assertTrue(ContextualModels(self.root, **settings).gpu_server)
        self.assertFalse(inference_options({}, self.root)['gpu_server'])

    def test_strings_and_numbers_are_not_accepted_as_boolean(self):
        for value in ['enabled', 'true', 1, 0, None, []]:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'true or false'):
                    inference_options({'gpu-server': value}, self.root)
                with self.assertRaisesRegex(ValueError, 'true or false'):
                    ContextualModels(self.root, gpu_server=value)

    def test_manual_server_and_managed_gpu_selector_are_mutually_exclusive(self):
        with self.assertRaisesRegex(ValueError, 'not both'):
            inference_options({'gpu-server': True, 'server': 'llama-server'}, self.root)
        with self.assertRaisesRegex(ValueError, 'not both'):
            ContextualModels(self.root, gpu_server=True, server='llama-server')
        self.assertEqual(inference_options({'gpu-server': False, 'server': 'llama-server'}, self.root)['server'], 'llama-server')

    def test_gpu_download_ignores_installed_cpu_and_preserves_cpu_cache(self):
        cpu = self.root / 'runtime' / RUNTIME_VERSION / 'x86_64' / f'llama-{RUNTIME_VERSION}' / 'llama-server'
        cpu.parent.mkdir(parents=True)
        cpu.write_bytes(b'Existing CPU runtime')
        bundle = self.archive()
        manifest = {'x86_64': ('runtime-vulkan-x64.tar.gz', hashlib.sha256(bundle).hexdigest())}
        models = ContextualModels(self.root, gpu_server=True)
        with patch('tolktolk.contextual.GPU_RUNTIME_FILES', manifest), \
                patch('tolktolk.contextual.platform.machine', return_value='x86_64'), \
                patch('tolktolk.contextual.platform.system', return_value='Linux'), \
                patch('tolktolk.contextual.shutil.which', return_value='/installed/cpu-server') as installed, \
                patch.object(tool.security, 'open_https', return_value=io.BytesIO(bundle)) as download:
            gpu = Path(models._runtime())
            self.assertIn('x86_64-vulkan', str(gpu))
            self.assertEqual(gpu.read_bytes(), b'GPU runtime')
            self.assertEqual((gpu.parent / 'libggml-vulkan.so').read_bytes(), b'GPU backend')
            self.assertIn('runtime-vulkan-x64.tar.gz', download.call_args.args[0])
            self.assertEqual(models._runtime(), str(gpu))
            download.assert_called_once()
            installed.assert_not_called()
        self.assertEqual(cpu.read_bytes(), b'Existing CPU runtime')

    def test_arm64_uses_arm64_gpu_asset(self):
        bundle = self.archive()
        manifest = {'aarch64': ('runtime-vulkan-arm64.tar.gz', hashlib.sha256(bundle).hexdigest())}
        models = ContextualModels(self.root, gpu_server=True)
        with patch('tolktolk.contextual.GPU_RUNTIME_FILES', manifest), \
                patch('tolktolk.contextual.platform.machine', return_value='arm64'), \
                patch('tolktolk.contextual.platform.system', return_value='Linux'), \
                patch.object(tool.security, 'open_https', return_value=io.BytesIO(bundle)) as download:
            path = models._runtime()
        self.assertIn('aarch64-vulkan', path)
        self.assertIn('runtime-vulkan-arm64.tar.gz', download.call_args.args[0])

    def test_bad_gpu_checksum_cannot_publish_runtime(self):
        manifest = {'x86_64': ('runtime-vulkan.tar.gz', '0' * 64)}
        models = ContextualModels(self.root, gpu_server=True)
        with patch('tolktolk.contextual.GPU_RUNTIME_FILES', manifest), \
                patch('tolktolk.contextual.platform.machine', return_value='x86_64'), \
                patch('tolktolk.contextual.platform.system', return_value='Linux'), \
                patch.object(tool.security, 'open_https', return_value=io.BytesIO(self.archive())):
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                models._runtime()
        self.assertFalse(any(self.root.rglob('llama-server')))

    def test_unsupported_gpu_platform_does_not_fall_back_to_cpu(self):
        models = ContextualModels(self.root, gpu_server=True)
        with patch('tolktolk.contextual.platform.system', return_value='Darwin'), \
                patch.object(tool.security, 'open_https') as network:
            with self.assertRaisesRegex(RuntimeError, 'Vulkan GPU runtime download is unavailable'):
                models._runtime()
            network.assert_not_called()

    def test_default_still_uses_installed_runtime(self):
        models = ContextualModels(self.root)
        with patch('tolktolk.contextual.shutil.which', return_value='/installed/server'), \
                patch.object(tool.security, 'open_https') as network:
            self.assertEqual(models._runtime(), '/installed/server')
            network.assert_not_called()

    def test_gpu_runtime_choice_keeps_existing_model_cache_identity(self):
        cpu = ContextualModels(self.root)
        gpu = ContextualModels(self.root, gpu_server=True)
        self.assertEqual(cpu.identity, gpu.identity)


class GpuSelectionTests(unittest.TestCase):
    def test_json_selection_reaches_server_arguments(self):
        settings = inference_options({'devices': ['Vulkan0', 'Vulkan1'],
                                      'split_mode': 'layer', 'tensor_split': [1, 3]}, '.')
        model = ContextualModels('/tmp/unused-selection-cache', **settings)
        self.addCleanup(model.close)
        process = Mock()
        process.poll.return_value = None
        with patch.object(model, '_runtime', return_value='/fake/server'), \
                patch.object(model, '_model', return_value=Path('/fake/model')), \
                patch.object(model, '_request', return_value={'status': 'ok'}), \
                patch('tolktolk.contextual.subprocess.Popen', return_value=process) as launch:
            model._start()
            args = launch.call_args.args[0]
            for flag, value in [('--device', 'Vulkan0,Vulkan1'), ('--split-mode', 'layer'),
                                ('--tensor-split', '1,3')]:
                self.assertEqual(args[args.index(flag) + 1], value)
            model.close()

    def test_default_selection_leaves_runtime_defaults_unchanged(self):
        model = ContextualModels('/tmp/unused-selection-cache')
        self.assertEqual((model.devices, model.split_mode, model.tensor_split), (None, None, None))
        explicit = ContextualModels('/tmp/unused-selection-cache', devices=['Vulkan1'], split_mode='none')
        self.assertEqual(explicit.devices, ['Vulkan1'])
        self.assertEqual(explicit.split_mode, 'none')
        self.assertEqual(model.identity, explicit.identity)

    def test_invalid_selection_rejected_by_json_and_constructor(self):
        for options in ({'devices': 'Vulkan1'}, {'devices': []}, {'devices': [1]},
                        {'devices': ['']}, {'devices': ['Vulkan0,Vulkan1']},
                        {'devices': ['Vulkan 1']}, {'devices': ['Vulkan1', 'Vulkan1']},
                        {'split_mode': 'invalid'}, {'split_mode': []},
                        {'tensor_split': '1,3'}, {'tensor_split': []},
                        {'tensor_split': [0, 0]}, {'tensor_split': [True]},
                        {'tensor_split': [-1, 2]}, {'tensor_split': [float('nan')]},
                        {'tensor_split': [float('inf')]}, {'tensor_split': ['1']},
                        {'devices': ['Vulkan1'], 'tensor_split': [1, 3]}):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):
                    inference_options(options, '.')
                with self.assertRaises(ValueError):
                    ContextualModels('/tmp/unused-selection-cache', **options)

    def test_proportions_accept_zero_and_fractional_weights(self):
        options = inference_options({'devices': ['Vulkan0', 'Vulkan1'],
                                     'tensor_split': [0, 1.5]}, '.')
        self.assertEqual(options['tensor_split'], [0, 1.5])


if __name__ == '__main__':
    unittest.main()
