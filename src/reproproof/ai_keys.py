"""Load the user's own provider keys from a file that they name.

The place of the file is a setting that the user gives with a command. It is never
stored. No message here holds a value from the file, or its path.
"""

import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from reproproof.ai_provider import ApiKey, KeyRing
from reproproof.ai_settings import GEMINI, GROQ, OPENROUTER, PROVIDERS

MAX_KEY_FILE = 65_536
# A key on the wrong line would go to the wrong provider. Google does not promise how its
# keys start, so for Google only the starts of other providers are refused.
STARTS = {GROQ.key_name: "gsk_", OPENROUTER.key_name: "sk-or-v1-"}
NOT_GOOGLE = ("gsk_", "sk-")
# A key in a comment or on another line. It may still work, but would not be searched for.
LOOSE_KEY = re.compile(r"(?:gsk_|sk-or-v1-|AIza)[0-9A-Za-z_-]{16}")
# What can stand in a header as one key. Without this, a forgotten space could join two keys,
# and one of them would go to the wrong provider.
KEY_SIGNS = re.compile(r"[0-9A-Za-z._~+/=-]+")
# Other keys have fewer signs than the newer Google keys, which start with "AQ.".
PLAIN_SIGNS = re.compile(r"[0-9A-Za-z_-]+")
OLD_GOOGLE = "AIza"
# Neither start can stand inside a Google key, except by an unlikely chance.
SECOND_GOOGLE = re.compile(r"AIza|AQ\.")
# The key of any other provider is needed only if that provider is used.
ALWAYS_NEEDED = (GEMINI.model.provider, GROQ.model.provider)
IN_COMMENT = "has a key in a comment. Remove it, because it is not searched for"
# A name that is this close to a known one is taken for a spelling mistake.
CLOSE_NAME = 0.8
ENCODINGS = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


class KeyFileError(ValueError):
    """The key file cannot be used. The message names a setting, never a value."""


@dataclass(frozen=True)
class KeyFile:
    keys: KeyRing
    # The numbers of the lines with something else. Their text is never shown.
    unread: tuple[int, ...]


def load_keys(
    path: Path, needed: Collection[str] = (), *, project: Path | None = None
) -> KeyRing:
    """Read every known key, so that all of them can be searched for."""
    return read_key_file(path, needed, project=project).keys


def read_key_file(
    path: Path, needed: Collection[str] = (), *, project: Path | None = None
) -> KeyFile:
    """Read lines such as GROQ_API_KEY=... and refuse if a needed key is missing.

    `project` is the folder that will be repaired. Its files go into a container.
    """
    data, problem = _read(path, project)
    if problem is None:
        keys, unread, problem = _parse(data, needed)
        if problem is None:
            return KeyFile(KeyRing(keys), unread)
    # Raised here, so that no error or frame above holds a line of the file.
    del data
    raise KeyFileError(problem)


def _read(path: Path, project: Path | None) -> tuple[bytes, str | None]:
    try:
        # As written, but without `..`, and also behind links.
        places = (Path(os.path.abspath(path)), path.resolve())
        if any(_is_repository(parent) for p in places for parent in p.parents):
            return b"", "The key file is inside a repository. Move it out first"
        if project is not None:
            if not project.is_dir():
                return b"", "The project folder does not exist, or is not a folder"
            if any(
                _same_folder(parent, project) for p in places for parent in p.parents
            ):
                return b"", "The key file is inside the project. Move it out first"
        if not path.is_file():
            return b"", "The key file does not exist, or is not a file"
        with path.open("rb") as file:
            data = file.read(MAX_KEY_FILE + 1)
    except (OSError, ValueError):
        return b"", "The key file cannot be read"
    if len(data) > MAX_KEY_FILE:
        return b"", "The key file is too large"
    return data, None


def _same_folder(first: Path, second: Path) -> bool:
    """Ask the system, because one folder can be written in many ways on Windows."""
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


def _is_repository(folder: Path) -> bool:
    """Also a bare one, which has no folder named .git."""
    return (folder / ".git").exists() or (
        (folder / "HEAD").is_file()
        and (folder / "objects").is_dir()
        and (folder / "refs").is_dir()
    )


def _parse(
    data: bytes, needed: Collection[str]
) -> tuple[dict[str, ApiKey], tuple[int, ...], str | None]:
    encoding = next(
        (name for mark, name in ENCODINGS if data.startswith(mark)), "utf-8"
    )
    try:
        text = data.decode(encoding)
    except UnicodeError:
        return {}, (), "The key file is not a text file"
    known = {settings.key_name: name for name, settings in PROVIDERS.items()}
    keys: dict[str, ApiKey] = {}
    unread: list[int] = []
    for number, line in enumerate(text.splitlines(), 1):
        name, equals, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if not equals or name not in known:
            comment = line.strip().startswith("#")
            if comment and LOOSE_KEY.search(line):
                return {}, (), f"Line {number} of the key file {IN_COMMENT}"
            if comment or not line.strip():
                continue
            # Its key would not be searched for. The text of a line is never shown.
            meant = _meant(name, line, known)
            if meant is not None:
                return {}, (), f"Line {number} of the key file is not read. {meant}"
            unread.append(number)
            continue
        if known[name] in keys:
            return {}, (), f"{name} is in the key file twice"
        key = _key(value.strip())
        if key is None:
            return {}, (), f"{name} is empty, too short or not a key"
        if LOOSE_KEY.search(line.replace(key.reveal(), "")):
            return {}, (), f"Line {number} of the key file {IN_COMMENT}"
        start = key.reveal().startswith
        wrong = (
            start(NOT_GOOGLE) if name == GEMINI.key_name else not start(STARTS[name])
        )
        if wrong:
            return {}, (), f"{name} holds the key of another provider"
        google = name == GEMINI.key_name
        plain = not google or start(OLD_GOOGLE)
        if (plain and not PLAIN_SIGNS.fullmatch(key.reveal())) or (
            google and SECOND_GOOGLE.search(key.reveal(), 1)
        ):
            return {}, (), f"{name} is empty, too short or not a key"
        keys[known[name]] = key
    missing = [
        name
        for name, provider in known.items()
        if provider not in keys and provider in {*ALWAYS_NEEDED, *needed}
    ]
    if missing:
        return {}, (), f"{', '.join(missing)} is missing in the key file"
    return keys, tuple(unread), None


def _meant(name: str, line: str, known: Collection[str]) -> str | None:
    """Say which key a line was probably meant to hold."""
    # A longer name is not a spelling mistake, and comparing it would be slow.
    written = name[:64].upper()
    for other in known:
        close = SequenceMatcher(None, other, written, autojunk=False).ratio()
        if other in line.upper() or close >= CLOSE_NAME:
            return f"Write {other}=... if it holds that key, or remove the line"
    if LOOSE_KEY.search(line) or any(start in line for start in STARTS.values()):
        return "It holds a provider key under another name"
    return None


def _key(value: str) -> ApiKey | None:
    if value[:1] in ("'", '"'):
        # Only a comment may follow the closing quote.
        value, quote, rest = value[1:].partition(value[0])
        if not quote or (rest.strip() and not rest.strip().startswith("#")):
            return None
    else:
        value = value.partition(" #")[0]
    value = value.strip()
    if not KEY_SIGNS.fullmatch(value) or LOOSE_KEY.search(value, 1):
        return None
    try:
        key = ApiKey(value)
        KeyRing({"any": key})
    except ValueError:
        return None
    return key
