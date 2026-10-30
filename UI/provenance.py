"""Authenticate job provenance before it can grant publishing rights."""
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path


def sign(base: Path, payload: dict, *, create_key: bool = False) -> str:
    path = base / 'Config' / '.provenance-key'
    if path.is_symlink():
        raise ValueError('Provenance key must not be a symlink.')
    if create_key:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(secrets.token_bytes(32))
                handle.flush()
                os.fsync(handle.fileno())
    key = path.read_bytes()
    if len(key) != 32:
        raise ValueError('Invalid provenance signing key.')
    message = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf8')
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify(base: Path, payload: dict) -> bool:
    try:
        content = dict(payload)
        signature = content.pop('signature')
        return isinstance(signature, str) and hmac.compare_digest(signature, sign(base, content))
    except (OSError, ValueError, KeyError, TypeError):
        return False
