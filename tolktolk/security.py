#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright <2026> <Uri Herrera <uri_herrera@nxos.org>>

"""Bound downloads and keep repository writes within their intended directories."""
from contextlib import contextmanager
import os
import secrets
import stat
import urllib.error
import urllib.parse
import urllib.request

MAX_INDEX_BYTES = 8 * 1024 * 1024
MAX_MODEL_BYTES = 2 * 1024 * 1024 * 1024
MAX_UNPACKED_BYTES = 4 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 10000


def _require_https(url):
    """Reject insecure schemes before making an initial or redirected request."""
    if urllib.parse.urlsplit(url).scheme.lower() != 'https':
        raise urllib.error.URLError('Model downloads require HTTPS')


class HTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent a secure model request from being redirected to another scheme."""

    # The callback signature is defined by urllib.
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Validate the redirect before urllib opens its destination."""
        _require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_https(request, timeout):
    """Open an HTTPS URL while enforcing HTTPS on every redirect."""
    url = request.full_url if isinstance(request, urllib.request.Request) else request
    _require_https(url)
    return urllib.request.build_opener(HTTPSRedirectHandler()).open(request, timeout=timeout)


def copy_limited(source, destination, limit):
    """Copy at most the allowed byte count, rejecting an oversized response."""
    total = 0
    while chunk := source.read(min(1024 * 1024, limit - total + 1)):
        total += len(chunk)
        if total > limit:
            raise ValueError('Download exceeds the permitted size')
        destination.write(chunk)


def repository_path(repo, path, *, writing=False):
    """Reject path escapes, ambiguous source names, and symlinked output paths."""
    relative = path.absolute().relative_to(repo.absolute())
    if any(part in {'..', '.git'} or '\n' in part or '\r' in part for part in relative.parts):
        raise ValueError(f'Unsafe repository path: {path}')
    root = repo.resolve()
    candidate = root / relative
    if not candidate.resolve().is_relative_to(root):
        raise ValueError(f'Repository path escapes its root: {path}')
    if writing:
        current = root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise ValueError(f'Refusing a symlinked output path: {path}')
    return candidate


def cache_directory(path):
    """Create a private cache and reject linked or externally writable cache roots."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError(f'Unsafe cache directory: {path}')
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
            raise ValueError(f'Unsafe cache directory: {path}')
        # Restrict caches created by earlier versions without adding owner permissions.
        private_mode = stat.S_IMODE(metadata.st_mode) & 0o700
        if stat.S_IMODE(metadata.st_mode) != private_mode:
            os.fchmod(descriptor, private_mode)
    finally:
        os.close(descriptor)


@contextmanager
def _parent_directory(root, relative):
    """Open output directories without following links, creating missing components."""
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts:
            try:
                os.mkdir(part, dir_fd=descriptor)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _existing_file(parent, name, data):
    """Read an existing regular file without following its final path component."""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return False, 0o644
    with os.fdopen(descriptor, 'rb') as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f'Output is not a regular file: {name}')
        return stream.read(len(data) + 1) == data, stat.S_IMODE(metadata.st_mode) & 0o777


def atomic_write(root, path, data):
    """Replace a repository file atomically using directory-relative, no-follow I/O."""
    candidate = repository_path(root, path, writing=True)
    relative = candidate.relative_to(root.resolve())
    with _parent_directory(root, relative.parent) as parent:
        unchanged, mode = _existing_file(parent, relative.name, data)
        if unchanged:
            return
        temporary = '.tolktolk-' + secrets.token_hex(16)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), mode)
            os.replace(temporary, relative.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
