import base64
import binascii
import ctypes
import os
import re
from ctypes import wintypes
from urllib.parse import urlsplit

GAME_KEYS = ("MC_AGENT_API_URL", "MC_AGENT_USERNAME", "MC_AGENT_PASSWORD")
MODEL_KEYS = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL")
PROTECTED_KEYS = {"MC_AGENT_PASSWORD", "LLM_API_KEY"}
DPAPI_PREFIX = "dpapi:v1:"


def read_env_file(path):
    settings = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeError:
        raise ValueError(".env 文件须使用 UTF-8 编码") from None
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f".env 第 {number} 行应使用 KEY=VALUE 格式")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f".env 第 {number} 行的引号未闭合")
            value = value[1:-1]
        settings[key] = value
    return settings


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def decrypt_dpapi(value):
    if os.name != "nt":
        raise ValueError("DPAPI 密文需要在原 Windows 电脑和账户中读取")
    try:
        data = base64.b64decode(value.removeprefix(DPAPI_PREFIX), validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("DPAPI 密文格式无效") from None
    if not data:
        raise ValueError("DPAPI 密文为空")

    unprotect = ctypes.WinDLL("crypt32", use_last_error=True).CryptUnprotectData
    unprotect.argtypes = (ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob))
    unprotect.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    encrypted = DataBlob(len(buffer), buffer)
    plaintext = DataBlob()
    try:
        if not unprotect(ctypes.byref(encrypted), None, None, None, None, 1, ctypes.byref(plaintext)):
            raise ValueError("DPAPI 解密失败，请使用原 Windows 电脑和账户，或在进程环境变量中提供凭据")
        return ctypes.string_at(plaintext.data, plaintext.size).decode("utf-8")
    except UnicodeError:
        raise ValueError("解密结果不是 UTF-8 文本") from None
    finally:
        if plaintext.data:
            ctypes.memset(plaintext.data, 0, plaintext.size)
            free(plaintext.data)


def load_settings(path, *, hybrid, lan=False):
    settings = read_env_file(path) if path is not None else {}
    result = {}
    keys = (("MC_AGENT_USERNAME",) if lan else GAME_KEYS) + (MODEL_KEYS if hybrid else ())
    for key in keys:
        value = os.environ.get(key)
        if value is None:
            value = settings.get(key, "")
            if key in PROTECTED_KEYS and value.startswith(DPAPI_PREFIX):
                value = decrypt_dpapi(value)
        result[key] = value
    return result


def game_credentials(settings):
    url, username, password = (settings[key] for key in GAME_KEYS)
    if not (url and username and password):
        raise ValueError("请在 .env 或环境变量中设置 MC_AGENT_API_URL、MC_AGENT_USERNAME 和 MC_AGENT_PASSWORD")
    endpoint = urlsplit(url)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username is not None
            or endpoint.query or endpoint.fragment):
        raise ValueError("请在独立字段中提供 API 地址和凭据")
    return url, username, password
