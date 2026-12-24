"""Opaque connection credentials kept in the user's OS store, never in argv or JSON.

Callers supply an identity scoped to a workspace, account and provider. A missing
entry returns the empty string. Denied access, a locked store or an unsupported
platform raises OSError, so clients cannot silently downgrade to plaintext.
"""

from __future__ import annotations

import ctypes as c
import hashlib
import sys
from contextlib import ExitStack
from pathlib import Path

_SERVICE = "DANDORI.connections.v1"
_LIMIT = 2560
_NATIVE = None


def _library(path: Path):
    """Bind a trusted native library without consulting PATH or the working directory."""
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise OSError("Missing native credential service")
    try:
        # On Windows load dependencies only from the application library
        # directory and System32. The sealed macOS bundle uses library validation.
        library = c.CDLL(str(path), **({"winmode": 0x900} if sys.platform == "win32" else {}))
        version = library.dandori_vault_abi
        version.argtypes, version.restype = [], c.c_uint32
        if version() != 1:
            raise OSError("Unsupported credential service")
        request = library.dandori_vault_request
        request.argtypes = [c.c_uint32, c.c_char_p, c.c_size_t, c.c_void_p, c.c_size_t]
        request.restype = c.c_int32
        return request
    except (AttributeError, OSError):
        raise OSError("The native credential service could not start") from None


def activate_bundled() -> None:
    """Only the installed native service loads its bundled vault."""
    global _NATIVE
    if not getattr(sys, "frozen", False) or not getattr(sys, "_dandori_store", None):
        raise OSError("Expected a native desktop service")
    exe = Path(sys.executable).resolve(strict=True)
    if sys.platform == "darwin":
        path = exe.parents[1] / "Frameworks" / "libdandori_vault.dylib"
    elif sys.platform == "win32":
        path = exe.with_name("dandori_vault.dll")
    else:
        raise OSError("This device has no supported credential store")
    if path.resolve(strict=True) != path:
        raise OSError("Unexpected credential service path")
    _NATIVE = _library(path)


def _native(account: str, op: str, value: bytes) -> bytes:
    # Source-only installs retain their platform adapter. A native install
    # must never silently continue with another adapter after a failed load.
    if _NATIVE is None:
        raise OSError("The native credential service is unavailable")
    action = {"read": 1, "write": 2, "delete": 3}[op]
    if not isinstance(value, bytes) or bool(value) != (op == "write"):
        raise ValueError("Invalid credential operation")
    if len(value) > _LIMIT:
        raise ValueError("Credential exceeds the OS store limit")
    length = _LIMIT if op == "read" else len(value)
    buf = (c.c_ubyte * length)() if length else None
    try:
        if value:
            c.memmove(buf, value, len(value))
        status = _NATIVE(action, account.encode("ascii"), len(account), buf, length)
        if status < 0 or status > length or (op != "read" and status != 0):
            raise OSError("The OS credential store is unavailable")
        return c.string_at(buf, status) if status else b""
    finally:
        if buf is not None:
            c.memset(buf, 0, length)


def _account(key: str) -> str:
    if not isinstance(key, str) or not key.strip():
        raise ValueError("A scoped credential identifier is required")
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _mac(account: str, op: str, value: bytes) -> bytes:
    """Use Security.framework directly. CF dictionaries retain the supplied values."""
    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    sec = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
    ref, size = c.c_void_p, c.c_long

    def function(lib, name, result, *args):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, result
        return fn

    release = function(cf, "CFRelease", None, ref)
    string = function(cf, "CFStringCreateWithCString", ref, ref, c.c_char_p, c.c_uint32)
    data = function(cf, "CFDataCreate", ref, ref, c.c_char_p, size)
    dictionary = function(cf, "CFDictionaryCreate", ref, ref, c.POINTER(ref), c.POINTER(ref),
                          size, ref, ref)
    read = function(sec, "SecItemCopyMatching", c.c_int32, ref, c.POINTER(ref))
    update = function(sec, "SecItemUpdate", c.c_int32, ref, ref)
    add = function(sec, "SecItemAdd", c.c_int32, ref, ref)
    delete = function(sec, "SecItemDelete", c.c_int32, ref)
    missing, duplicate = -25300, -25299
    with ExitStack() as stack:
        def own(obj):
            if not obj:
                raise OSError("Could not allocate a keychain value")
            stack.callback(release, obj)
            return obj

        def attrs(fields):
            arr = ref * len(fields)
            keys = arr(*(ref.in_dll(sec, "kSec" + k).value for k in fields))
            return own(dictionary(
                None, keys, arr(*fields.values()), len(fields),
                c.byref(ref.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
                c.byref(ref.in_dll(cf, "kCFTypeDictionaryValueCallBacks")),
            ))

        fields = {
            "Class": ref.in_dll(sec, "kSecClassGenericPassword").value,
            "AttrService": own(string(None, _SERVICE.encode(), 0x08000100)),
            "AttrAccount": own(string(None, account.encode(), 0x08000100)),
        }
        if op == "read":
            result = ref()
            status = read(attrs(dict(fields, ReturnData=ref.in_dll(cf, "kCFBooleanTrue").value)),
                          c.byref(result))
            if status == 0:
                raw = own(result.value)
                length = function(cf, "CFDataGetLength", size, ref)(raw)
                address = function(cf, "CFDataGetBytePtr", ref, ref)(raw)
                return c.string_at(address, length)
        elif op == "write":
            change = {"ValueData": own(data(None, value, len(value)))}
            status = update(attrs(fields), attrs(change))
            if status == missing:
                status = add(attrs({**fields, **change}), None)
                if status == duplicate:  # concurrent first sign-in
                    status = update(attrs(fields), attrs(change))
        else:
            status = delete(attrs(fields))
        if status != 0 and (status != missing or op == "write"):
            raise OSError(status, "Keychain operation failed")
    return b""


def _windows(account: str, op: str, value: bytes) -> bytes:
    from ctypes import wintypes as w

    class Credential(c.Structure):
        _fields_ = [("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR),
                    ("Comment", w.LPWSTR), ("LastWritten", w.FILETIME),
                    ("CredentialBlobSize", w.DWORD), ("CredentialBlob", c.c_void_p),
                    ("Persist", w.DWORD), ("AttributeCount", w.DWORD),
                    ("Attributes", c.c_void_p), ("TargetAlias", w.LPWSTR),
                    ("UserName", w.LPWSTR)]

    api = c.WinDLL("advapi32.dll", use_last_error=True)
    ptr = c.POINTER(Credential)
    api.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(ptr)]
    api.CredWriteW.argtypes = [ptr, w.DWORD]
    api.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
    api.CredFree.argtypes, api.CredFree.restype = [c.c_void_p], None
    target = _SERVICE + "/" + account
    generic, local_machine = 1, 2
    if op == "read":
        result = ptr()
        if api.CredReadW(target, generic, 0, c.byref(result)):
            try:
                entry = result.contents
                return c.string_at(entry.CredentialBlob, entry.CredentialBlobSize)
            finally:
                api.CredFree(result)
    elif op == "write":
        if len(value) > 2560:
            raise ValueError("Credential exceeds the Windows Credential Manager limit")
        blob = c.create_string_buffer(value)
        entry = Credential(Type=generic, TargetName=target, Persist=local_machine,
                           CredentialBlobSize=len(value), CredentialBlob=c.addressof(blob),
                           UserName="DANDORI")
        if api.CredWriteW(c.byref(entry), 0):
            return b""
    elif api.CredDeleteW(target, generic, 0):
        return b""
    code = c.get_last_error()
    if code == 1168 and op != "write":  # ERROR_NOT_FOUND
        return b""
    raise c.WinError(code)


def _request(key: str, op: str, value: bytes = b"") -> bytes:
    account = _account(key)
    if _NATIVE is not None or getattr(sys, "_dandori_store", None):
        return _native(account, op, value)
    if sys.platform == "darwin":
        return _mac(account, op, value)
    if sys.platform == "win32":
        return _windows(account, op, value)
    raise OSError("This device has no supported credential store")


def get(key: str) -> str:
    try:
        return _request(key, "read").decode("utf-8")
    except UnicodeDecodeError:
        raise OSError("Invalid OS credential format") from None


def set_secret(key: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError("A non-empty credential is required")
    _request(key, "write", value.encode("utf-8"))


def remove(key: str) -> None:
    _request(key, "delete")
