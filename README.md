# TolkTolk | [![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](https://opensource.org/licenses/BSD-3-Clause)

<p align="center">
  <img width="128" height="128" src="https://raw.githubusercontent.com/Nitrux/luv-icon-theme/refs/heads/master/Luv/apps/64/cala-qml-language.svg" alt="TolkTolk icon">
</p>

## Introduction

TolkTolk is a command-line tool for generating and maintaining application translations in Nitrux. It extracts translatable messages from C++ and QML source files, translates new or modified strings locally, and preserves existing translations. After validation and compilation, TolkTolk outputs gettext (`.po`/`.mo`) and Qt (`.ts`/`.qm`) catalogs together with the CMake support each application requires.

Translation runs locally without API credentials. TolkTolk uses [HY-MT1.5-7B](https://github.com/Tencent-Hunyuan/HY-MT) with application and source context to generate translations. The first run downloads the 4.62 GB model and, on Linux x86-64 or ARM64, `llama.cpp` if needed. 

> [!IMPORTANT]
> Language availability depends on the model, and machine translation can require linguistic review.

## Requirements

- Python 3.10 or newer
- [pipx](https://pipx.pypa.io/)

### Runtime Dependencies

Install the following system packages:

```text
gettext
git
libgssapi-krb5-2
libk5crypto3
libkeyutils1
libkrb5-3
libkrb5support0
```

GNU `gettext` must provide `xgettext`, `msgmerge`, and `msgfmt`. `pipx` installs the Python dependencies and Qt Linguist tools automatically.

## Installation

Install TolkTolk using `pipx`.

### Single-user

```sh
pipx install git+[https://github.com/Nitrux/tolktolk.git](https://github.com/Nitrux/tolktolk.git)
```

> [!NOTE]
> `pipx` installs `tolktolk` to `$HOME/.local/bin`. Run `pipx ensurepath` to add this directory to `$PATH`.

### System-wide

```sh
sudo pipx install --global git+[https://github.com/Nitrux/tolktolk.git](https://github.com/Nitrux/tolktolk.git)
```

## Uninstallation

### Single-user

```sh
pipx uninstall tolktolk
```

### System-wide

```sh
sudo pipx uninstall --global tolktolk
```

## Usage

TolkTolk stores models and translation caches in `$XDG_CACHE_HOME/tolktolk` (defaulting to `~/.cache/tolktolk`).

TolkTolk refreshes recorded machine translations when the model or context changes while preserving manual edits. Configure the optional `inference` section in `config.json` to select local models and runtimes or tune performance. 

Pass `--check` to inspect repositories without loading the model. TolkTolk reports failed repositories with a nonzero exit status.

Run TolkTolk whenever application strings change. Successful runs add or update the translation catalogs, build and loading support, and necessary `.gitignore` exceptions. 

Build and install the applications normally afterward.

### Options

| Argument / Flag | Description |
| :--- | :--- |
| `CONFIG` or `--config CONFIG` | Specify the path to a JSON configuration file. |
| `--check` | Inspect repositories without modifying files or loading the translation model. |

### Examples

```sh
# Run with the default configuration
tolktolk

# Inspect repositories without making changes
tolktolk --check
tolktolk --check /path/to/config.json

# Run with a custom configuration file
tolktolk --config /path/to/config.json
tolktolk --config /path/to/config.json --check
```

## Configuration

Create `~/.config/tolktolk/config.json` (or `$XDG_CONFIG_HOME/tolktolk/config.json` when set) to configure target languages, inference behavior, and repositories.

For example:

```json
{
  "languages": [
    "es",
    "de",
    "fr",
    "pt_BR"
  ],
  "inference": {
    "gpu-server": true,
    "threads": 8,
    "gpu_layers": "auto",
    "batch_size": 8
  },
  "repositories": [
    "~/GitHub/Nitrux/maui-index",
    "~/GitHub/Nitrux/nuts-cpp",
    "~/GitHub/Nitrux/qmlogout"
  ]
}
```

### Inference Settings

All `inference` settings are optional. TolkTolk resolves relative `model` and `server` paths against the directory containing `config.json`. Set `gpu-server` to `true` to download the verified Vulkan GPU build automatically on Linux x86-64 or ARM64. Compatible Vulkan drivers are required; `gpu_layers` controls GPU offloading.

| Setting | Description | Default |
| :--- | :--- | :--- |
| `model` | Path to a local GGUF translation model. | `HY-MT1.5-7B` (auto-downloaded) |
| `server` | Path or executable name for `llama-server`. | Installed runtime, or auto-downloaded `llama.cpp` |
| `gpu-server` | Download and use the Vulkan GPU runtime instead of an installed or cached CPU runtime; omit `server` when enabled. | `false` |
| `devices` | Array of device names from `llama-server --list-devices`, such as `["Vulkan1"]`. | Automatic selection |
| `split_mode` | `"none"` for one GPU, `"layer"`, `"row"`, or `"tensor"` (experimental). | Runtime default |
| `tensor_split` | Nonnegative GPU proportions in device order, such as `[3, 1]`. | Runtime default |
| `threads` | Positive CPU thread count (benchmark for your processor). | Up to `8` |
| `gpu_layers` | `"auto"`, `"all"`, or an integer layer count (`0` forces CPU inference). | `"auto"` |
| `batch_size` | Maximum related strings per request (`1` to `32`; `1` disables batching). | `8` |

Batched requests preserve individual context and formatting checks, falling back to single-string requests if a batch result fails validation. Changing inference performance or device settings does not invalidate cached translations.

### Environment Variables

| Variable | Description | Default |
| :--- | :--- | :--- |
| `XDG_CONFIG_HOME` | Base directory for user configuration files. | `~/.config` |
| `XDG_CACHE_HOME` | Base directory for cached models and translations. | `~/.cache` |

## Licensing

The license for this repository and its contents is **BSD-3-Clause**.

## Issues

If you find problems with the contents of this repository, create an issue using the **🐞 Bug report** template. Before submitting a report, check the [existing bug reports](https://github.com/Nitrux/tolktolk/issues) to verify that no one has reported the bug already.

©2026 Nitrux Latinoamericana S.C.
