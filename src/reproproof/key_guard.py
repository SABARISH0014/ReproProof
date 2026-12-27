"""Refuse a project that holds an API key, before any of its files reach a container.

The same search runs again when a repaired project is packed.
"""

import re
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

from reproproof.acquisition import AcquiredProject, AcquisitionError
from reproproof.ai_hiding import KEY_FORMATS
from reproproof.ai_provider import KeyRing
from reproproof.classifier import ANSI, redact
from reproproof.source_tree import SourceMismatch, read_regular_file

ADVICE = (
    "Remove the key and run again. If this project was ever shared, also replace the "
    "key with the provider. No container was started."
)
KEY_IN_NAME = f"An API key is in the name of a file or folder of the project. {ADVICE}"
HIDDEN_LINE = "[line hidden: it held an API key]"
HIDDEN_TEXT = "[text hidden: it held an API key]"
# The message is cut after 300 characters, and the advice must stay in it.
MAX_PATH = 90
MAX_NAMED = 3

# The formats that are already known, and the newer Google keys, which start with "AQ.".
# There, no letter may stand before a key. In a file it can: after a color code, or in the
# row of a database, where one column follows another directly. The end is limited, so
# that a long row of letters is not read again and again.
NOTHING_BEFORE = re.compile(r"\A\(\?<![^)]*\)")
REST = r"[\w-]*+"
FORMATS = tuple(
    re.compile(pattern.encode())
    for pattern in (
        *(
            NOTHING_BEFORE.sub("", rule.pattern).removesuffix(REST) + r"[\w-]{0,60}+"
            for rule in KEY_FORMATS
        ),
        r"AQ\.[\w-]{40,90}+",
        # The rule for AI text misses these with a "-" near the start.
        r"sk-(?:svcacct|admin)-[\w-]{40,90}+",
    )
)
ANY_FORMAT = re.compile(b"|".join(b"(?:%s)" % rule.pattern for rule in FORMATS))
# "flask-ant-design-..." and "FAQ...." are ordinary names. So after a letter, a key also
# has to look like chance, or be a long row of hex signs.
SHORT_STARTS = (b"AQ.", b"sk-")
OPENAI_STARTS = (b"sk-svcacct-", b"sk-admin-")
HEX_KEY = re.compile(rb"sk-or-v1-[0-9a-f]{32}")
# What names are made of. Chance leaves many letters outside of these.
WORDS = re.compile(rb"[A-Z]?[a-z]{3,}|[A-Z]{4,}|[0-9]{4,}|[^0-9A-Za-z]")
# Pictures in notebooks are long rows of letters, which hold "AIza" now and then.
PICTURE = re.compile(rb"[A-Za-z0-9+/]{41}")
# The number of an AWS key after "AKIA"
AWS_BODY = 16
# Every format begins with one of these.
STARTS = (
    b"AIza",
    b"AQ.",
    b"AKIA",
    b"ASIA",
    b"gsk_",
    b"sk-",
    b"ghp_",
    b"gho_",
    b"ghu_",
    b"ghs_",
    b"ghr_",
    b"github_pat_",
    b"xoxb-",
    b"xoxp-",
    b"pypi-AgE",
    b"npm_",
    b"hf_",
    b"glpat-",
)
START = re.compile(
    b"(?:sk-(?:or-v1|ant|proj|svcacct|admin)-|"
    + b"|".join(map(re.escape, STARTS))
    + b")"
)
# A key without a known format, next to the name of an AI provider's setting.
NAME = (
    rb"(?<![a-z0-9])(?:google|gemini|groq|openrouter|openai|anthropic|claude|mistral"
    rb"|cohere|deepseek|xai|together|perplexity|fireworks|nvidia|replicate)"
    rb"(?:_?(?:ai_?)?api_?|(?<!google)_)key"
)
# Only the letters directly before "key" are looked at, which is fast on large files.
NAME_END = re.compile(NAME + rb"\Z")
NAME_BEFORE = 24
SETTING = re.compile(
    NAME + rb"(?:_[0-9]{1,2})?"
    rb"(?:"
    # name="NAME" value="x", and `name: NAME` with `value: x` on the next line
    rb"""[\s,"']{1,40}+value["']?[ \t]{0,20}+[:=][ \t]{0,20}+"""
    # NAME=x, NAME: x, NAME := x, "NAME": "x", settings["NAME"] = "x", get("NAME", "x"),
    # NAME: str | None = "x" and the command `setx NAME x`
    rb"""|["'\]]{0,3}(?:[ \t]{0,20}+:[ \t]{0,20}+[\w.|\[\] ]{1,30}+(?==))?"""
    rb"""(?:[ \t]{0,20}+(?:[:?+]?=|[:,])[ \t]{0,20}+|[ \t]{1,20}+)"""
    # SecretStr("x")
    rb"(?:(?:secret)?str\((?=[\"']))?"
    rb")"
    rb"""["']{0,3}(?P<value>[\w.-]{20,512})(?![\w.(\[/-])""",
    re.IGNORECASE,
)


def _runs(letters: str, shortest: int = 5) -> list[str]:
    """Patterns for "abcde", "abcdef" and so on, from every start."""
    patterns = []
    for start in range(len(letters) - shortest + 1):
        rest = ""
        for letter in reversed(letters[start + shortest :]):
            rest = f"(?:{letter}{rest})?"
        patterns.append(letters[start : start + shortest] + rest)
    return patterns


# What people write where a key belongs. A real key is still long without these.
FILLER = re.compile(
    "|".join(
        (
            r"(.)\1{2,}",
            *_runs("abcdefghijklmnopqrstuvwxyz"),
            *_runs("01234567890"),
            "placeholder|openrouter|anthropic|changeme|redacted|provider|replace",
            "example|openai|google|gemini|insert|sample|secret|actual|change|dummy",
            "token|paste|groq|your|fake|test|demo|here|goes|real|with|none|null|todo",
            "key|api|not|put|add|my",
        )
    ).encode(),
    re.DOTALL,
)
MIN_LEFT = 12

# Text in these is not readable without unpacking them.
PACKED = (
    b"PK\x03\x04",  # zip, wheel, Word and Excel
    b"\x1f\x8b",  # gzip
    b"BZh",
    b"\xfd7zXZ\x00",
    b"\x28\xb5\x2f\xfd",  # zstandard
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!",
    b"\x04\x22\x4d\x18",  # LZ4
    b"MSCF",
    b"PAR1",  # Parquet
    b"%PDF-",
    # Old commits, in a copy of a repository that is not named .git
    b"PACK\x00",
    b"# v2 git bundle",
    b"# v3 git bundle",
    b"x\x01",
    b"x\x9c",
    b"x\xda",
)
# A ZIP can also follow other content, as in a Python program packed into one file.
# This mark stands at most 65,557 bytes before the end.
ZIP_END = b"PK\x05\x06"
ZIP_END_PLACE = 65_557


class KeyInProject(AcquisitionError):
    """A file of the project holds an API key. The message never holds the key."""


def _looks_real(value: bytes) -> bool:
    """False for text that only stands where a key belongs, such as your-key-here."""
    start = START.match(value)
    body = value[start.end() :] if start else value
    if not re.search(rb"[0-9A-Z]", body):
        return False
    left = re.sub(rb"[^a-z0-9]", b"", FILLER.sub(b"", body.lower()))
    return len(left) >= MIN_LEFT


def _setting_value(value: bytes) -> bool:
    """A setting can also name a function, a file or another setting."""
    return _looks_real(value) and any(
        len(part) >= MIN_LEFT and re.search(rb"[0-9]", part)
        for part in re.split(rb"[._-]", value)
    )


CODED_SIGN = re.compile(rb"\\u00[0-7][0-9A-Fa-f]")


def _unescape(data: bytes) -> bytes:
    """Read "\\ngsk_..." in a notebook or in a program as a new line and a key."""
    for escape in (b"\\n", b"\\r", b"\\t"):
        data = data.replace(escape, b" ")
    if b"\\u00" in data:
        # Some programs write quotes this way, and color codes.
        data = CODED_SIGN.sub(b" ", data)
    return data.replace(b"\\", b"")


def _readings(data: bytes) -> Iterator[bytes]:
    """The bytes as they are, and as text with two or four bytes for each letter."""
    lanes = [(0, 1)]
    if b"\0" in data:
        lanes += [(start, step) for step in (2, 4) for start in range(step)]
    for start, step in lanes:
        text = data[start::step]
        yield text
        if b"\\" in text:
            yield _unescape(text)


def _by_chance(text: bytes) -> bool:
    """True for a row that no person wrote, such as a key or a picture in base64."""
    left = WORDS.sub(b"", text)
    return len(left) >= max(MIN_LEFT, len(text) * 2 // 5) and all(
        re.search(kind, left) for kind in (rb"[a-z]", rb"[A-Z]", rb"[0-9]")
    )


def _can_start(text: bytes, place: int, key: bytes) -> bool:
    before = text[max(0, place - 41) : place]
    # "sk" is also the code of a language, as in "sk-admin-texts-for-...".
    if not key.startswith(OPENAI_STARTS) and not re.search(rb"\w\Z", before):
        return True
    if key.startswith(b"AIza"):
        return PICTURE.fullmatch(before) is None or not _by_chance(before)
    if key.startswith((b"AKIA", b"ASIA")):
        # Tables of words in capitals hold these letters too, but without a digit.
        body = key[4 : 4 + AWS_BODY]
        return not before[-1:].isupper() or re.search(rb"[0-9]", body) is not None
    return (
        not key.startswith(SHORT_STARTS)
        or _by_chance(key[key.rfind(b"-", 0, 12) + 1 :])
        or HEX_KEY.match(key) is not None
    )


def _has_format(text: bytes) -> bool:
    """Try the formats only where a key can start. That is fast on large files."""
    for start in STARTS:
        place = text.find(start)
        while place >= 0:
            match = ANY_FORMAT.match(text, place)
            if match and _can_start(text, place, match[0]) and _looks_real(match[0]):
                return True
            # Another key can stand inside text that only looked like one, and its start
            # can share letters with this one, as in "AKIAKIA...".
            place = text.find(start, place + 1)
    return False


def _has_setting(text: bytes) -> bool:
    small = text.lower()
    place = small.find(b"key")
    while place >= 0:
        end = place + 3
        name = NAME_END.search(small, max(0, end - NAME_BEFORE), end)
        match = name and SETTING.match(text, name.start())
        if match and _setting_value(match["value"]):
            return True
        place = small.find(b"key", end)
    return False


def holds_api_key(data: bytes) -> bool:
    """Look for an API key in a file with any content."""
    return any(_has_format(text) or _has_setting(text) for text in _readings(data))


def holds_key(data: bytes, own_keys: KeyRing | None = None) -> bool:
    """Look for any API key, and for the loaded keys if there are some."""
    if holds_api_key(data):
        return True
    # Percent signs and backslashes do not belong to a key. Without them the search
    # does not decode large binary files again and again.
    return own_keys is not None and any(
        own_keys.found_in(text.translate(None, b"%\\")) for text in _readings(data)
    )


def visible(text: str) -> str:
    """The text without color codes and invisible characters, as it is shown later."""
    plain = ANSI.sub("", text)
    return "".join(char for char in plain if char in "\n\r\t" or char.isprintable())


def _shows_key(text: str, own_keys: KeyRing | None) -> bool:
    """An invisible character inside a key hides it here, but not from a reader."""
    return any(
        holds_key(form.encode(errors="replace"), own_keys)
        for form in {text, visible(text)}
    )


def without_key(message: str, own_keys: KeyRing | None = None) -> str:
    """Hide a message that holds a key, for example as the name of a file."""
    return KEY_IN_NAME if _shows_key(message, own_keys) else message


def hide_keys(value: Any, own_keys: KeyRing | None = None) -> Any:
    """Hide keys in all texts of a report, such as what a program printed."""
    if isinstance(value, dict):
        return {
            hide_keys(key, own_keys): hide_keys(item, own_keys)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [hide_keys(item, own_keys) for item in value]
    if not isinstance(value, str) or not _shows_key(value, own_keys):
        return value
    lines = "\n".join(
        HIDDEN_LINE if _shows_key(line, own_keys) else line
        for line in value.split("\n")
    )
    # A key can also go on in the next line.
    return HIDDEN_TEXT if _shows_key(lines, own_keys) else lines


def _linked(error: BaseException) -> list[BaseException]:
    """An error with every error that Python would print together with it."""
    found, waiting = [], [error]
    while waiting:
        item = waiting.pop()
        if item not in found:
            found.append(item)
            waiting += [x for x in (item.__cause__, item.__context__) if x is not None]
    return found


def copy_safely(
    copy: Callable[[], AcquiredProject], own_keys: KeyRing | None = None
) -> AcquiredProject:
    """Copying a project names files in its errors before their names are searched."""
    try:
        return copy()
    except AcquisitionError as error:
        # The system's own error, which is the cause, holds the path of a locked file.
        texts = "\n".join(map(str, _linked(error)))
        if without_key(texts, own_keys) != KEY_IN_NAME:
            raise
    # Raised here, so that the first error is not kept in this one.
    raise KeyInProject(KEY_IN_NAME)


def refuse_keys_in_validation(
    files: Iterable[tuple[str, bytes]],
    commands: Iterable[Iterable[str]],
    own_keys: KeyRing | None = None,
) -> None:
    """Search the files and commands of a supplied check, which also enter a container."""
    parts = [(name.encode(errors="replace"), data) for name, data in files]
    parts += [(b"", arg.encode(errors="replace")) for argv in commands for arg in argv]
    has_key = any(holds_key(part, own_keys) for pair in parts for part in pair)
    del parts, files, commands
    if has_key:
        raise KeyInProject(f"An API key is in the supplied validation. {ADVICE}")


def refuse_api_keys(
    project: Path,
    own_keys: KeyRing | None = None,
    checkpoint: Callable[[], None] | None = None,
    *,
    names_only: bool = False,
) -> tuple[str, ...]:
    """Search every file of an acquired project copy.

    Raises KeyInProject at the first key. Returns the files that are packed, because
    a key inside them would not be found. `names_only` is for files that were already
    searched for the same keys.
    """

    packed: list[str] = []
    for path in sorted(project.rglob("*")):
        if checkpoint is not None:
            checkpoint()
        name = path.relative_to(project).as_posix()
        if _shows_key(name, own_keys):
            raise KeyInProject(KEY_IN_NAME)
        if names_only or path.is_dir():
            continue
        try:
            data = read_regular_file(path, path.lstat().st_size)
        except (OSError, SourceMismatch) as error:
            raise AcquisitionError(
                f"Could not search a file for API keys: {_shown(name)}"
            ) from error
        is_packed = data.startswith(PACKED) or ZIP_END in data[-ZIP_END_PLACE:]
        has_key = holds_key(data, own_keys)
        # So that an error report with local values cannot hold the key.
        del data
        if has_key:
            raise KeyInProject(f"An API key is in the file {_shown(name)}. {ADVICE}")
        if is_packed:
            packed.append(name)
    return tuple(packed)


def packed_note(packed: tuple[str, ...]) -> str:
    """Say which files could not be searched completely."""
    if not packed:
        return ""
    names = ", ".join(map(_shown, packed[:MAX_NAMED]))
    more = len(packed) - MAX_NAMED
    return (
        f"Not searched for API keys inside, because packed: {names}"
        f"{f' and {more} more' if more > 0 else ''}."
    )


def _shown(name: str) -> str:
    name = redact(name)
    return name if len(name) <= MAX_PATH else f"...{name[-MAX_PATH:]}"
