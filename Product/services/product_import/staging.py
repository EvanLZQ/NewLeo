"""Uploaded files kept between "check" and "apply" (admin two-step flow).

Stored under PRIVATE_MEDIA_ROOT (never served by nginx), one folder per
upload named by a random token. Folders older than two days are removed on
each new upload.
"""
import json
import secrets
import shutil
import time
from pathlib import Path

from django.conf import settings

MAX_AGE = 2 * 24 * 3600


def root() -> Path:
    base = getattr(settings, 'PRIVATE_MEDIA_ROOT', None) or settings.MEDIA_ROOT
    return Path(base) / 'product_import_staging'


def _cleanup():
    r = root()
    if not r.is_dir():
        return
    now = time.time()
    for d in r.iterdir():
        try:
            if d.is_dir() and now - d.stat().st_mtime > MAX_AGE:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def save(excel, zip_file=None) -> str:
    _cleanup()
    token = secrets.token_hex(16)
    d = root() / token
    d.mkdir(parents=True)
    meta = {'excel_name': excel.name, 'zip_name': zip_file.name if zip_file else ''}
    with open(d / 'excel.xlsx', 'wb') as fh:
        for chunk in excel.chunks():
            fh.write(chunk)
    if zip_file is not None:
        with open(d / 'images.zip', 'wb') as fh:
            for chunk in zip_file.chunks():
                fh.write(chunk)
    (d / 'meta.json').write_text(json.dumps(meta))
    return token


def load(token):
    """Returns (dir, meta) or None for an unknown / malformed token."""
    if not token or not all(c in '0123456789abcdef' for c in token) or len(token) != 32:
        return None
    d = root() / token
    if not (d / 'meta.json').is_file():
        return None
    return d, json.loads((d / 'meta.json').read_text())


def delete(token):
    found = load(token)
    if found:
        shutil.rmtree(found[0], ignore_errors=True)
