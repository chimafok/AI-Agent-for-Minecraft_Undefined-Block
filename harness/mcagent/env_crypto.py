"""Windows account-scoped DPAPI protection, using only the standard library."""
from __future__ import annotations

import base64
import binascii
import ctypes
import os
from ctypes import wintypes

ENCRYPTED_VALUE_PREFIX = "dpapi:v1:"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data, *, encrypt):
    if os.name != "nt":
        raise ValueError("Encrypted values require Windows and the account that encrypted them")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    operation = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p,
                          ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    operation.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = _DataBlob()
    try:
        # UI_FORBIDDEN only: omitting LOCAL_MACHINE keeps protection account-scoped.
        if not operation(ctypes.byref(source), None, None, None, None, 0x1,
                         ctypes.byref(result)):
            if encrypt:
                raise ValueError("Windows DPAPI could not encrypt the value; the file was not changed")
            raise ValueError("Cannot decrypt the value; use the original Windows account and computer "
                             "and check that the file is intact")
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.memset(buffer, 0, ctypes.sizeof(buffer))
        if result.pbData:
            ctypes.memset(result.pbData, 0, result.cbData)
            kernel32.LocalFree(result.pbData)


def is_encrypted(value):
    return value.startswith(ENCRYPTED_VALUE_PREFIX)


def encrypt_value(value):
    encrypted = _dpapi(value.encode("utf-8"), encrypt=True)
    return ENCRYPTED_VALUE_PREFIX + base64.b64encode(encrypted).decode("ascii")


def decrypt_value(value):
    if not is_encrypted(value):
        raise ValueError("Not a supported encrypted setting value")
    try:
        encrypted = base64.b64decode(value[len(ENCRYPTED_VALUE_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Invalid encrypted setting data") from None
    if not encrypted:
        raise ValueError("Invalid encrypted setting data")
    try:
        return _dpapi(encrypted, encrypt=False).decode("utf-8")
    except UnicodeError:
        raise ValueError("Invalid decrypted setting data") from None
