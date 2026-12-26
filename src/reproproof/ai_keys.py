"""Load the user's own provider keys from a file that they name.

The place of the file is a setting that the user gives with a command. It is never
stored. No message here holds a value from the file, or its path.
"""

import os
from collections.abc import Collection
from pathlib import Path

from reproproof.ai_provider import ApiKey, KeyRing
from reproproof.ai_settings import GROQ, PROVIDERS

MAX_KEY_FILE = 65_536
# A key on the wrong line would go to the wrong provider. Google does not promise how its
# keys start, so for Google only the starts of other providers are refused.
GROQ_START = "gsk_"
NOT_GOOGLE = (GROQ_START, "sk-")
ENCODINGS = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


class KeyFileError(ValueError):
    """The key file cannot be used. The message names a setting, never a value."""


def load_keys(path: Path, providers: Collection[str]) -> KeyRing:
    """Read the keys of these providers from lines such as GROQ_API_KEY=..."""
    data, problem = _read(path)
    if problem is None:
        keys, problem = _parse(data, providers)
        if problem is None:
            return KeyRing(keys)
    # Raised here, so that no error or frame above holds a line of the file.
    del data
    raise KeyFileError(problem)


def _read(path: Path) -> tuple[bytes, str | None]:
    try:
        # As written, but without `..`, and also behind links.
        places = (Path(os.path.abspath(path)), path.resolve())
        if any(_is_repository(parent) for p in places for parent in p.parents):
            return b"", "The key file is inside a repository. Move it out first"
        if not path.is_file():
            return b"", "The key file does not exist, or is not a file"
        with path.open("rb") as file:
            data = file.read(MAX_KEY_FILE + 1)
    except (OSError, ValueError):
        return b"", "The key file cannot be read"
    if len(data) > MAX_KEY_FILE:
        return b"", "The key file is too large"
    return data, None


def _is_repository(folder: Path) -> bool:
    """Also a bare one, which has no folder named .git."""
    return (folder / ".git").exists() or (
        (folder / "HEAD").is_file()
        and (folder / "objects").is_dir()
        and (folder / "refs").is_dir()
    )


def _parse(
    data: bytes, providers: Collection[str]
) -> tuple[dict[str, ApiKey], str | None]:
    encoding = next(
        (name for mark, name in ENCODINGS if data.startswith(mark)), "utf-8"
    )
    try:
        text = data.decode(encoding)
    except UnicodeError:
        return {}, "The key file is not a text file"
    wanted = {PROVIDERS[name].key_name: name for name in providers}
    keys: dict[str, ApiKey] = {}
    for line in text.splitlines():
        name, equals, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        # Other lines are left alone: their names or values must not be shown.
        if not equals or name not in wanted:
            continue
        if wanted[name] in keys:
            return {}, f"{name} is in the key file twice"
        key = _key(value.strip())
        if key is None:
            return {}, f"{name} is empty, too short or not a key"
        start = key.reveal().startswith
        if not start(GROQ_START) if name == GROQ.key_name else start(NOT_GOOGLE):
            return {}, f"{name} holds the key of another provider"
        keys[wanted[name]] = key
    missing = [name for name, provider in wanted.items() if provider not in keys]
    if missing:
        return {}, f"{', '.join(missing)} is missing in the key file"
    return keys, None


def _key(value: str) -> ApiKey | None:
    if value[:1] in ("'", '"'):
        # Only a comment may follow the closing quote.
        value, quote, rest = value[1:].partition(value[0])
        if not quote or (rest.strip() and not rest.strip().startswith("#")):
            return None
    else:
        value = value.partition(" #")[0]
    try:
        key = ApiKey(value.strip())
        KeyRing({"any": key})
    except ValueError:
        return None
    return key
