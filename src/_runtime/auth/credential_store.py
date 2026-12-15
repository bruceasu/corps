"""Provider credentials scoped to the current user's local store."""

import ctypes
import json
import os
import re
import tempfile
from contextlib import contextmanager

from resources import config_dir


def windows_crypt(data, *, decrypt=False):
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    backing = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, result = Blob(len(data), backing), Blob()
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError("Windows could not access the saved Corps credential")
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        kernel.LocalFree(result.data)


@contextmanager
def _auth_lock(provider):
    folder = config_dir() / "auth"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f".{provider}.lock").open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def credential(provider, *, value=None, delete=False):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider):
        raise ValueError("Invalid provider name")
    if delete or value is not None:
        with _auth_lock(provider):
            return _credential(provider, value=value, delete=delete)
    return _credential(provider)


def _credential(provider, *, value=None, delete=False):
    if os.name == "nt":
        path = config_dir() / "auth" / f"{provider}.dpapi"
        if delete:
            path.unlink(missing_ok=True)
        elif value is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            protected = windows_crypt(json.dumps(value).encode("utf-8"))
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                temporary = file.name
                file.write(protected)
            try:
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        elif path.is_file():
            return json.loads(windows_crypt(path.read_bytes(), decrypt=True))
        return None
    try:
        import keyring
    except ImportError:
        raise RuntimeError("A system keyring is required to save OAuth credentials on this platform") from None
    secure = ("keyring.backends.SecretService", "keyring.backends.libsecret", "keyring.backends.macOS", "keyring.backends.kwallet")
    if not type(keyring.get_keyring()).__module__.startswith(secure):
        raise RuntimeError("Configure a supported secure system keyring backend")
    service = "corps-oauth"
    if delete:
        if keyring.get_password(service, provider) is not None:
            keyring.delete_password(service, provider)
    elif value is not None:
        keyring.set_password(service, provider, json.dumps(value))
    else:
        stored = keyring.get_password(service, provider)
        return json.loads(stored) if stored else None
