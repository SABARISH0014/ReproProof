"""Find the files a requirements file includes."""

import codecs
import os
import re
import shlex
from collections.abc import Iterator
from itertools import chain
from pathlib import Path, PureWindowsPath

from reproproof.output_safety import decode_log

INCLUDE_DEPTH = 8
REQUIREMENTS_COMMENT = re.compile(r"(?:^|(?<=\s))#.*$")
ENCODING = re.compile(rb"coding[:=]\s*([-\w.]+)")
# In pip's order: the UTF-16 mark is also the start of a UTF-32 one.
BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
)
# Slow for long text, or present on Windows only.
REFUSED_CODECS = ("punycode", "idna", "mbcs", "oem")
# Where pip ends a line, apart from LF and CRLF.
OTHER_LINE_ENDS = re.compile("\r(?!\n)|[\v\f\x1c-\x1e\x85\u2028\u2029]")
VARIABLE_REFERENCE = "$" + "{"


def names_encoding(data: bytes) -> str | None:
    """Return the codec that a `# coding:` comment in the first two lines names."""
    for line in data.split(b"\n")[:2]:
        match = ENCODING.search(line) if line.startswith(b"#") else None
        if match is not None:
            return match[1].decode("ascii")
    return None


def decode_as_pip(data: bytes) -> str | None:
    """Decode a requirements file by pip's rules. None means that it cannot be."""
    encoding = "utf-8"
    for mark, codec in BYTE_ORDER_MARKS:
        if data.startswith(mark):
            data, encoding = data[len(mark) :], codec
            break
    else:
        encoding = names_encoding(data) or encoding
    try:
        if codecs.lookup(encoding).name in REFUSED_CODECS:
            return None
        return data.decode(encoding)
    except (LookupError, ValueError):
        return None


def pip_decodes_differently(text: str) -> bool:
    """Tell whether an encoding named in the file changes how pip reads it.

    With some codecs an address can be written so that nobody sees it in the
    UTF-8 text.
    """
    return decode_as_pip(text.encode()) != text.removeprefix("\ufeff")


def joined_lines(text: str) -> Iterator[str]:
    """Split, join and strip lines in the way pip reads the file."""
    parts: list[str] = []
    for line in chain(text.lstrip("\ufeff").splitlines(), ("",)):
        comment = line.lstrip().startswith("#")
        if line.endswith("\\") and not comment:
            parts.append(line.strip("\\"))
            continue
        # pip adds a space, so that a comment never joins the line before it.
        parts.append(" " + line if comment else line)
        yield REQUIREMENTS_COMMENT.sub("", "".join(parts)).strip()
        parts.clear()


def requirements_includes(content: bytes) -> Iterator[str]:
    for option_line in joined_lines(decode_log(content)):
        if not option_line.startswith("-"):
            continue
        try:
            tokens = iter(shlex.split(option_line))
        except ValueError:
            continue
        for token in tokens:
            if token == "--":
                break
            if token.startswith(("-r", "-c")):
                value = token[2:] or next(tokens, "")
            else:
                option, sep, value = token.partition("=")
                if len(option) < 3 or not (
                    "--requirement".startswith(option)
                    or "--constraint".startswith(option)
                ):
                    continue
                if not sep:
                    value = next(tokens, "")
            if value:
                yield value


def unsafe_include(value: str) -> bool:
    """Tell whether the path is not a plain relative one."""
    return (
        "\0" in value
        or ":" in value
        or VARIABLE_REFERENCE in value
        or bool(PureWindowsPath(value).anchor)
        or Path(value).is_absolute()
    )


def included_path(project: Path, file: Path, value: str) -> Path | None:
    """Return the included file's path, or None if it leaves the project."""
    included = Path(os.path.abspath(file.parent / value))
    return included if included.is_relative_to(project) else None
