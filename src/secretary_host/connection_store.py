"""Small owner-local configuration, excluded from the portable private backup."""

import base64
import json
import os
from pathlib import Path
import tempfile

from _runtime.auth.credential_store import windows_crypt


class PrivateProcessLock:
    def __init__(self, path):
        self.path, self.stream = Path(path), None

    def acquire(self):
        if self.path.is_symlink():
            raise OSError("Invalid private lock")
        stream = open(self.path, "a+b")
        try:
            os.chmod(self.path, 0o600)
            if self.path.stat().st_size == 0:
                stream.write(b"0"); stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.stream = stream
        except Exception:
            stream.close()
            raise

    def release(self):
        if self.stream is None: return
        try:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None


def decode_private(payload):
    envelope = json.loads(payload)
    if not isinstance(envelope, dict):
        raise ValueError("Invalid private configuration format")
    if isinstance(envelope, dict) and envelope.get("format") == "windows-dpapi-v1":
        if os.name != "nt":
            raise ValueError("This private configuration belongs to a Windows account")
        return json.loads(windows_crypt(base64.b64decode(envelope["value"]), decrypt=True))
    return envelope


def encode_private(value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if os.name == "nt":
        payload = json.dumps({"format": "windows-dpapi-v1", "value": base64.b64encode(windows_crypt(payload)).decode("ascii")}).encode("utf-8")
    return payload


def read_private(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    if path.is_symlink() or path.stat().st_size > 1_000_000:
        raise ValueError("Invalid private configuration file")
    return decode_private(path.read_bytes())


def write_private(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("Private configuration must not be a symlink")
    payload = encode_private(value)
    descriptor, temporary = tempfile.mkstemp(prefix=".settings-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            os.chmod(temporary, 0o600)
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
