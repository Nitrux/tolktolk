# TolkTolk | [![License](https://img.shields.io/badge/License-BSD_3--Clause-blue.svg)](https://opensource.org/licenses/BSD-3-Clause)

<p align="center">
  <img width="128" height="128" src="https://raw.githubusercontent.com/Nitrux/luv-icon-theme/refs/heads/master/Luv/apps/64/cala-qml-language.svg">
</p>

# Introduction

TolkTolk is a command-line tool for generating application translations in Nitrux.

The utility extracts C++ and QML messages, translates new or changed messages locally, and preserves existing translations.

It validates and compiles the catalogs, generating gettext (`.po`/`.mo`) and Qt (`.ts`/`.qm`) files together with the CMake support needed by each application.

## Requirements

- Python 3.10 and newer.
- [pipx](https://pipx.pypa.io/).

### Runtime Requirements

```
gettext
git
libgssapi-krb5-2
libk5crypto3
libkeyutils1
libkrb5-3
libkrb5support0
```

GNU gettext must provide `xgettext`, `msgmerge`, and `msgfmt`. pipx installs the Python dependencies and Qt Linguist tools automatically.

# Installation

To install TolkTolk, we recommend using `pipx`.

## Single-user

```sh
pipx install git+https://github.com/Nitrux/tolktolk.git
```

> [!NOTE]
> pipx installs `tolktolk` to `$HOME/.local/bin`. Run `pipx ensurepath` to add this directory to `$PATH`.

## System-wide

```sh
sudo pipx install --global git+https://github.com/Nitrux/tolktolk.git
```

# Uninstallation

To uninstall TolkTolk, do the following.

## Single-user

```sh
pipx uninstall tolktolk
```

## System-wide

```sh
sudo pipx uninstall --global tolktolk
```

# Usage

To use TolkTolk, check the commands below.

- `tolktolk` → Generate translations for the configured repositories and languages.
  - `--config` → Specify the configuration file.
  - `--check` → Inspect repositories without modifying them.

## Configuration

Create `~/.config/tolktolk/config.json` to choose the languages and repositories:

```json
{
  "languages": ["es", "de", "fr", "pt_BR"],
  "repositories": ["~/GitHub/Nitrux/maui-index", "~/GitHub/Nitrux/nuts-cpp", "~/GitHub/Nitrux/qmlogout"]
}
```

The default location is `$XDG_CONFIG_HOME/tolktolk/config.json` when set. 

Use `--config` to specify another file.

## Examples

```sh
tolktolk

tolktolk --check

tolktolk --config /path/to/config.json

tolktolk --config /path/to/config.json --check
```

Run TolkTolk whenever application strings change. Successful runs add the translation catalogs, build/loading support, and necessary Git ignore exceptions. Build and install the applications normally afterward.

The first run downloads the required local models from the [Argos model index](https://github.com/argosopentech/argospm-index). 

Subsequent runs reuse the models and cached translations from `~/.cache/tolktolk`, or `$XDG_CACHE_HOME/tolktolk`. 

Translation runs locally without API credentials.

> [!NOTE]
> Language availability depends on the models, and machine translation can require linguistic review.

Removing a configured language retains its existing catalogs, and unchanged inputs produce no changes.

Failed repositories are reported with a nonzero exit status.

# Licensing

The license for this repository and its contents is **BSD-3-Clause**.

# Issues

If you find problems with the contents of this repository, please create an issue and use the **🐞 Bug report** template.

## Submitting a bug report

Before submitting a bug, you should look at the [existing bug reports]([url](https://github.com/Nitrux/nx-apphub/issues)) to verify that no one has reported the bug already.

©2026 Nitrux Latinoamericana S.C.
