# TolkTolk | [![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](https://opensource.org/licenses/BSD-3-Clause)

<p align="center">
  <img width="128" height="128" src="https://raw.githubusercontent.com/Nitrux/luv-icon-theme/refs/heads/master/Luv/apps/64/cala-qml-language.svg" alt="TolkTolk icon">
</p>

## Introduction

TolkTolk is a command-line tool for generating and maintaining application translations in Nitrux. Most localization workflows split this work across disconnected tools: build systems handle extraction and compilation, while separate editors, scripts, or cloud APIs translate pre-extracted catalogs one format at a time.

TolkTolk unifies the entire pipeline in a single local pass across multiple repositories:

- **One pipeline for gettext and Qt:** Extracts translatable strings from C++ and QML source files, updates `.po` and `.ts` catalogs, and validates and compiles `.mo` and `.qm` binaries in one run.
- **Self-contained local inference:** Uses [HY-MT1.5-7B](https://github.com/Tencent-Hunyuan/HY-MT) with application and source context to translate offline without API credentials or external daemons. The first run downloads the 4.62 GB model and, on Linux x86-64 or ARM64, `llama.cpp` if needed.
- **Safe incremental updates:** Preserves manual edits while refreshing recorded machine translations when source strings or context change.
- **Build-ready repository integration:** Generates the required CMake support and `.gitignore` exceptions so applications build and load translations immediately.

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

Run TolkTolk whenever application strings change. Successful runs add or update translation catalogs, CMake build and loading support, and `.gitignore` exceptions, allowing you to build and install applications normally afterward. Pass `--check` to inspect repositories without modifying files or loading the model.

TolkTolk caches models and recorded translations in `$XDG_CACHE_HOME/tolktolk` (defaulting to `~/.cache/tolktolk`). When the model or source context changes, it refreshes machine translations while preserving manual edits. Use the optional `inference` section in `config.json` to select local models and runtimes or tune hardware performance. TolkTolk exits with a nonzero status if any repository fails.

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

Create `~/.config/tolktolk/config.json` (or `$XDG_CONFIG_HOME/tolktolk/config.json` when set) to configure target languages, inference behavior, and repositories:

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
    "batch_size": 1,
    "parallel_requests": 4
  },
  "repositories": [
    "~/GitHub/Nitrux/maui-index",
    "~/GitHub/Nitrux/nuts-cpp",
    "~/GitHub/Nitrux/qmlogout"
  ]
}
```

### Terminology

Add optional per-language rules to keep loanwords and UI terms consistent:

```json
"terminology": {
  "es": {
    "Dock": {"preferred": "Dock", "context": "Desktop application dock; distinct from a toolbar."},
    "Toolbar": {"preferred": "Barra de herramientas"}
  }
}
```

Exact source matches, including full phrases, use the preferred text directly; other strings receive matching terms as contextual guidance. Regional locales inherit base-language rules and can override them. Rule changes refresh affected recorded machine translations while preserving manual edits.

### Inference Settings

All `inference` settings are optional. TolkTolk resolves relative `model` and `server` paths against the directory containing `config.json`. Set `gpu-server` to `true` on Linux x86-64 or ARM64 to download the verified Vulkan GPU build automatically (requires compatible Vulkan drivers; `gpu_layers` controls layer offloading).

| Setting | Description | Default |
| :--- | :--- | :--- |
| `model` | Path to a local GGUF translation model. | `HY-MT1.5-7B` (auto-downloaded) |
| `server` | Path or executable name for `llama-server`. | Installed runtime, or auto-downloaded `llama.cpp` |
| `gpu-server` | Download and use the Vulkan GPU runtime instead of an installed or cached CPU runtime (omit `server` when enabled). | `false` |
| `devices` | Array of device names from `llama-server --list-devices`, such as `["Vulkan1"]`. | Automatic selection |
| `split_mode` | `"none"` for one GPU, `"layer"`, `"row"`, or `"tensor"` (experimental). | Runtime default |
| `tensor_split` | Nonnegative GPU proportions in device order, such as `[3, 1]`. | Runtime default |
| `threads` | Positive CPU thread count (benchmark for your processor). | Up to `8` |
| `gpu_layers` | `"auto"`, `"all"`, or an integer layer count (`0` forces CPU inference). | `"auto"` |
| `parallel_requests` | Independent inference requests in parallel (`1` to `8`); requires `batch_size: 1`. Each request has its own model context slot. | `1` |
| `batch_size` | Maximum related strings per request (`1` to `32`; `1` disables batching). | `1` |

Individual translation requests are the default; increase `parallel_requests` to use concurrent GPU inference without combining strings into one model response. Batching is optional; after a failed batch response, TolkTolk uses individual requests for the rest of the run. Changing inference performance or device settings does not invalidate cached translations.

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
