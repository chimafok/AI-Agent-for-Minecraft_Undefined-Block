"""Load KEY=VALUE settings with optional DPAPI encryption for credentials."""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path

from .env_crypto import decrypt_value, encrypt_value, is_encrypted

DEFAULT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
PROTECTED_ENV_KEYS = ("LLM_API_KEY", "MC_AGENT_PASSWORD")
_PROTECTED_LINE = re.compile(
    r"([^\S\r\n]*(" + "|".join(PROTECTED_ENV_KEYS) + r")[^\S\r\n]*=[^\S\r\n]*)"
    r"(.*?)([^\S\r\n]*)(\r\n|\n|\r)?")


def _parse_env(data, filename):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError(f"{filename}: expected UTF-8 settings") from None
    settings = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{filename} line {number}: expected KEY=VALUE")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"{filename} line {number}: missing closing quote")
            value = value[1:-1]
        settings[key] = value
    return settings


def load_env_file(path=DEFAULT_ENV_FILE):
    path = Path(path)
    if not path.exists():
        return
    settings = _parse_env(path.read_bytes(), path.name)
    for key in PROTECTED_ENV_KEYS:
        value = settings.get(key)
        if value is not None and key not in os.environ and is_encrypted(value):
            settings[key] = decrypt_value(value)
    for key, value in settings.items():
        os.environ.setdefault(key, value)


def convert_env_file(path=DEFAULT_ENV_FILE, *, encrypt):
    """Convert credential values, preserving other lines and the file's formatting."""
    path = Path(path).resolve(strict=True)
    original = path.read_bytes()
    settings = _parse_env(original, path.name)
    if not any(key in settings for key in PROTECTED_ENV_KEYS):
        raise ValueError("LLM_API_KEY and MC_AGENT_PASSWORD not found in .env")
    lines = []
    changed = False
    for raw in original.decode("utf-8-sig").splitlines(keepends=True):
        match = _PROTECTED_LINE.fullmatch(raw)
        if match is None:
            lines.append(raw)
            continue
        prefix, key, value, suffix, newline = match.groups()
        quote = value[0] if value.startswith(("'", '"')) else ""
        value = value[1:-1] if quote else value
        if is_encrypted(value) == encrypt:
            lines.append(raw)
            continue
        if encrypt and not value:
            raise ValueError(f"{key} is empty; fill it in before encrypting")
        converted = encrypt_value(value) if encrypt else decrypt_value(value)
        if encrypt and decrypt_value(converted) != value:
            raise ValueError("Encryption verification failed; .env was not changed")
        if "\n" in converted or "\r" in converted:
            raise ValueError(f"Invalid multiline {key}; .env was not changed")
        lines.append(prefix + quote + converted + quote + suffix + (newline or ""))
        changed = True
    if not changed:
        raise ValueError("Sensitive settings are already encrypted" if encrypt else
                         "Sensitive settings are already plaintext")
    converted_file = "".join(lines).encode("utf-8")
    if original.startswith(b"\xef\xbb\xbf"):
        converted_file = b"\xef\xbb\xbf" + converted_file
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".env.", suffix=".tmp",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(converted_file)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Encrypt/decrypt LLM_API_KEY and MC_AGENT_PASSWORD in .env with Windows DPAPI")
    parser.add_argument("action", choices=("encrypt", "decrypt"))
    parser.add_argument("--file", type=Path, default=DEFAULT_ENV_FILE)
    opts = parser.parse_args(argv)
    try:
        convert_env_file(opts.file, encrypt=opts.action == "encrypt")
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print("Encrypted sensitive .env values for the current Windows account." if opts.action == "encrypt"
          else "Decrypted sensitive .env values to plaintext; encrypt them again after editing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
