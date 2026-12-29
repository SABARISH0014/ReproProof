"""More credential forms for text to and from an AI provider, and only for that.

The shared rules in output_safety.py and the frozen patterns stay as they are, because
they also decide which projects and reports are refused. Every rule here must finish
quickly on any text, so each repeated part is possessive or has a limit.
"""

import re
from bisect import bisect_right
from operator import itemgetter

from reproproof.credential_patterns import SIGNATURES
from reproproof.output_safety import SECRETS, URL_CREDENTIALS

HIDDEN_TEXT = "[redacted]"

_KEY = r"(?:api|access|secret|private|auth|account|encryption|signing)[_-]?key"
_WORD = r"(?:password|passwd|pwd|passphrase|token|secret)"
# A quote can stand behind backslashes, as in JSON that is kept as a text.
_QUOTE = r"""(?:\\{0,7}["'])"""
_SEPARATOR = rf"{_QUOTE}?\s*+(?:=(?!=)|:)\s*+"
# A quoted text goes as a whole, with whatever is joined to it. `_value_end` finds the end of a
# list or an object, because that can hold others.
_VALUE = (
    r"""(?P<value>(?=[^\s,;}])(?:"(?:[^"\\\r\n]|\\.)*+"?|'(?:[^'\\\r\n]|\\.)*+'?"""
    r"""|\\++"[^"\r\n]*+"?|\\++'[^'\r\n]*+'?)?+"""
    r"[^\s,;}]*+)"
)
# The end of a value. Quotes and brackets may follow that belong to the text around it, but
# then nothing else.
_END = rf"(?=(?:{_QUOTE}|[)\]}}]){{0,20}}+(?:[\s,;]|\Z))"
# How a text can be quoted: plain, and as JSON that is kept as a text up to three times.
_QUOTES = ('"', "'", r"\\\"", r"\\{3}\"", r"\\{7}\"")
_GAP = r"\s{0,9}+"
# The whole value must be a version, so that `7.3` stays and `7.3xK9bQ` does not.
_VERSION = (
    r"(?:[\^~]|[<>~!=]=?)?[ ]?v?(?:[0-9]{1,3}|[0-9]{1,9}(?:\.(?:[0-9]{1,9}|[x*])){1,5}"
    r"(?:[-.]?(?:a|b|rc|alpha|beta|dev|post|preview)[-.]?[0-9]{0,9})?)"
)


def _any_quotes(pattern: str) -> str:
    """The pattern without quotes, or with the same quotes on both sides."""
    return "|".join([pattern, *(quote + pattern + quote for quote in _QUOTES)])


def _cargo(quote: str) -> str:
    """Match `{ version = "7", features = ["std"] }`. No other field is allowed."""

    def field(name: str, value: str) -> str:
        return rf"(?:{quote}{name}{quote}|{name}){_GAP}[=:]{_GAP}{value}"

    word = rf"{quote}[a-z][a-z_-]{{0,30}}+{quote}"
    words = rf"\[{_GAP}(?:{word}(?:{_GAP},{_GAP}{word}){{0,9}}+{_GAP})?\]"
    more = f"{field('features', words)}|{field('(?:optional|default-features)', '(?:true|false)')}"
    return (
        rf"\{{{_GAP}{field('version', quote + _VERSION + quote)}"
        rf"(?:{_GAP},{_GAP}(?:{more})){{0,3}}+{_GAP}\}}"
    )


_NO_VERSION = f"(?!(?:{_any_quotes(_VERSION)}|{'|'.join(map(_cargo, _QUOTES))}){_END})"
# Help texts write `--password PASSWORD`. Other words in capitals can be passwords.
_PLACEHOLDER = r"(?-i:PASSWORD|PASSWD|PASSPHRASE|TOKEN|SECRET|KEY|API_KEY)"
_NO_PLACEHOLDER = f"(?!(?:{_any_quotes(f'(?:{_PLACEHOLDER}|<{_PLACEHOLDER}>)')}){_END})"

ASSIGNMENTS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # As in the shared rules, but a value may hold an escaped quote.
        rf"(?<![^\W_]|/)(?:password|passwd|secret|token){_SEPARATOR}{_VALUE}",
        # api_key=, OPENAI_API_KEY=, "apiKey": and MYSQL_PWD=
        (
            rf"(?<![^\W_]|/)(?:passphrase|pwd|passwords|{_KEY})"
            rf"{_SEPARATOR}{_NO_VERSION}{_VALUE}"
        ),
        # dbpassword= and PGPASSWORD=
        rf"(?<=[^\W_])(?:password|passwd|pwd){_SEPARATOR}{_NO_VERSION}{_VALUE}",
        # Only known words, because `tiktoken` and `jsonwebtoken` are packages.
        (
            r"(?<![^\W_]|/)(?:auth|access|refresh|session|bearer|api|bot|client|id)"
            rf"(?:token|secret){_SEPARATOR}{_NO_VERSION}{_VALUE}"
        ),
        # --password x, and "--password", "x" in a printed list
        (
            rf"(?<![\w-])--(?:[\w-]{{0,60}}-)?(?:{_WORD}|{_KEY})"
            r"""(?:[ \t]++|["']\s{0,9},\s{0,9}(?=["']))"""
            rf"(?!-){_NO_PLACEHOLDER}{_VALUE}"
        ),
        # The frozen pattern ends at a sign such as `%` and leaves the rest visible.
        # The value of `bearer bearer x` is the last word. This form stays quick on many.
        (
            r"""\bbearer[ \t]++(?=[\w.~+/-])[^\s"',;}\\]++"""
            r"""(?:(?<=bearer)[ \t]++[^\s"',;}\\]++)*+"""
        ),
        # The shared rules know only `authorization: basic` and `authorization: bearer`.
        (
            rf"\bauthorization{_QUOTE}?\s*+[=:]\s*+{_QUOTE}?"
            r"(?:(?:digest|oauth|hawk|aws4-hmac-sha256)[ \t][^\r\n]++"
            r"|(?:basic|bearer|token|key|api-?key|negotiate)[ \t]++"
            r"""[^\s"',;}\\]++"""
            # Any other word, and then a value that is long or has a digit in it.
            r"""|[A-Za-z][\w-]{0,40}[ \t]++(?=[^\s"',;}\\]{6}|[^\s"',;}\\]{0,5}[0-9])"""
            r"""[^\s"',;}\\]++"""
            r"""|[^\s"',;}\\]{6,}+)"""
        ),
    )
)
# The shared rules know the other kinds of private keys.
KEY_BLOCK = re.compile(
    r"-----BEGIN PGP PRIVATE KEY BLOCK-----"
    r"(?:[\s\S]*?-----END PGP PRIVATE KEY BLOCK-----|[\s\S]*)",
    re.IGNORECASE,
)
# After the length that makes it a key, the rest belongs to it, however long it is.
KEY_FORMATS = tuple(
    re.compile(pattern + r"[\w-]*+")
    for pattern in (
        # The frozen formats, which miss a key or its end if more letters follow.
        (
            r"(?<!\w)(?:AIza[\w-]{30}|gsk_[A-Za-z0-9]{20}|sk-or-v1-[\w-]{20}"
            r"|sk-(?:ant|proj)-[\w-]{20}|ghp_[A-Za-z0-9]{20}"
            r"|github_pat_[A-Za-z0-9_]{20}|AKIA[A-Z0-9]{16}|xox[bp]-[A-Za-z0-9-]{10})"
        ),
        r"(?<![A-Za-z0-9])sk-(?:svcacct-|admin-)?(?=[A-Za-z0-9_]{0,31}[0-9])[A-Za-z0-9_]{32}",
        r"(?<![A-Za-z0-9])gh[ousr]_[A-Za-z0-9]{20}",
        r"(?<![A-Za-z0-9])ASIA[A-Z0-9]{16}",
        r"(?<![A-Za-z0-9])pypi-AgE[\w-]{40}",
        r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}",
        r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30}",
        r"(?<![A-Za-z0-9])glpat-[\w-]{20}",
    )
)
# These keys can have a `-` near their start. The rule is not in KEY_FORMATS, because
# `key_guard.py` takes that list to refuse projects and has its own rule for them. A name
# such as `sk-admin-texts-for-the-page` has no capital letter and digit.
OPENAI_KEY = re.compile(
    r"(?<![A-Za-z0-9])sk-(?:svcacct|admin)-(?=[\w-]{0,80}[A-Z])(?=[\w-]{0,80}[0-9])"
    r"[\w-]{40}[\w-]*+"
)
AI_KEY_FORMATS = (*KEY_FORMATS, OPENAI_KEY)
# The shared rule stops at the first `@`, but a password can hold one, and a user name can
# be a mail address. This one goes on to the last `@` before the host. After the first
# one, a sign that can end an address belongs to it only before a letter, a digit, `_` or `@`.
AI_URL_CREDENTIALS = re.compile(
    URL_CREDENTIALS.pattern
    + r"""(?:(?:[^@\s/"'<>,;()\[\]{}|\\`]|["'<>,;()\[\]{}|`](?=[\w@]))*+@)*+""",
    re.IGNORECASE,
)
ONLY_FOR_AI = (KEY_BLOCK, *ASSIGNMENTS, *AI_KEY_FORMATS, AI_URL_CREDENTIALS)
# Everything that text for an AI provider is searched for.
ALL_RULES = (*SECRETS, *SIGNATURES, *ONLY_FOR_AI)


# A long run of backslashes is looked at only once, from its start.
_TOKEN = re.compile(r"""(?<!\\)\\*+["']|[()\[\]{}\r\n]""")
_OPENING = re.compile(r"[(\[{]")
_QUOTED = re.compile(r"""\\*+["']""")
_REST = re.compile(r"[^\s,;}]*+")
_LINE = re.compile(r"[^\r\n]*+")


def _level(token: str) -> int:
    """Return how often JSON was kept as a text here, from the signs before a quote.

    Each time doubles the backslashes and adds one, so the level is the number of ones at
    the end of their count in binary. Any other backslashes belong to the text.
    """
    count, level = len(token) - 1, 0
    while count & 1:
        count >>= 1
        level += 1
    return level


_CLOSES = {"(": ")", "[": "]", "{": "}"}
# A list that is longer than this counts as one that never closes.
LONGEST_LIST = 20_000
# The most work for all lists of one text. It is enough for several hundred open ones.
MOST_WORK = 2_000_000


def _closing(tokens: list[tuple[int, str]], start: int) -> tuple[int | None, int]:
    """Return the end of the list or object that opens at `start`, and the work it took."""
    waiting: list[str] = []
    quote = ""
    work = 0
    first = bisect_right(tokens, start, key=itemgetter(0))
    for position in range(first, len(tokens)):
        end, token = tokens[position]
        if end > start + LONGEST_LIST:
            break
        work += 1
        if token in "\r\n" or (
            quote and token[-1] == quote[-1] and _level(token) == _level(quote)
        ):
            # A quote that never closes ends with its line.
            quote = ""
        elif quote:
            continue
        elif token in _CLOSES:
            waiting.append(_CLOSES[token])
        elif token == waiting[-1]:
            waiting.pop()
            if not waiting:
                return end, work + (end - start) // 50
        elif token not in ")]}":
            # A closing bracket of another kind can be a part of a password.
            quote = token
    return None, work + LONGEST_LIST // 50


def _structures(text: str, starts: list[int]) -> list[tuple[int, int]]:
    """Return the whole of every list or object in the value of a credential."""
    spans: list[tuple[int, int]] = []
    # A text with very many that never close is hidden from there on, so that the search
    # stays quick.
    budget = MOST_WORK
    covered = 0
    pending = sorted(starts, reverse=True)
    # The text is read once for all lists.
    tokens = [(m.end(), m[0]) for m in _TOKEN.finditer(text)] if starts else []
    while pending:
        start = pending.pop()
        joined = bool(spans) and start == spans[-1][1]
        if start < covered and not joined:
            continue
        if budget <= 0:
            return [*spans, (start, len(text))]
        end, work = _closing(tokens, start)
        budget -= work
        if end is None:
            line = _LINE.match(text, start)
            covered = len(text) if line is None else line.end()
        else:
            rest = _REST.match(text, end)
            covered = end if rest is None else rest.end()
            budget -= (covered - end) // 50
            opening = _OPENING.search(text, end, covered)
            if opening is not None:
                # Another list is joined to this one, as in `[a][b, c]`.
                spans.append((start, opening.start()))
                pending.append(opening.start())
                continue
        spans.append((start, covered))
    return spans


def stepwise_spans(text: str) -> list[tuple[int, int]]:
    """Return what `redact_credentials` hides, as places in the text as it came.

    It runs one rule after another, so a marker can bring a credential to light that no
    rule finds in the text itself.
    """
    spans: list[tuple[int, int]] = []
    starts, ends = list(range(len(text))), list(range(1, len(text) + 1))
    for rule in (*SECRETS, *SIGNATURES):
        group = "prefix" if rule is URL_CREDENTIALS else 0
        kept: list[str] = []
        kept_starts: list[int] = []
        kept_ends: list[int] = []
        position = 0
        for match in rule.finditer(text):
            first = match.end(group) if group else match.start()
            span = (starts[first], ends[match.end() - 1])
            spans.append(span)
            kept += text[position:first], HIDDEN_TEXT
            kept_starts += starts[position:first] + [span[0]] * len(HIDDEN_TEXT)
            kept_ends += ends[position:first] + [span[1]] * len(HIDDEN_TEXT)
            position = match.end()
        if kept:
            text = "".join([*kept, text[position:]])
            starts = kept_starts + starts[position:]
            ends = kept_ends + ends[position:]
    return merge_spans(spans)


def credential_spans(text: str) -> list[tuple[int, int]]:
    """Return the start and end of every credential, in order and without overlaps.

    Every rule searches the whole text as it came. One rule after another would let the
    first cut off the start of a match, and then the next one misses the rest.
    """
    found = []
    opened = []
    for rule in ALL_RULES:
        # A scheme may stand behind other signs, which stay.
        group = "prefix" if "prefix" in rule.groupindex else 0
        valued = "value" in rule.groupindex
        for match in rule.finditer(text):
            found.append((match.end(group) if group else match.start(), match.end()))
            if valued and not _QUOTED.match(text, match.start("value")):
                opening = _OPENING.search(text, match.start("value"), match.end())
                if opening is not None:
                    opened.append(opening.start())
    found += _structures(text, opened)
    return merge_spans(found)


def merge_spans(found: list[tuple[int, int]]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for start, end in sorted(found):
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
        else:
            spans.append((start, end))
    return spans


def hide_spans(text: str, spans: list[tuple[int, int]]) -> str:
    kept: list[str] = []
    position = 0
    for start, end in spans:
        kept += text[position:start], HIDDEN_TEXT
        position = end
    return "".join([*kept, text[position:]])


def finds_more(text: str) -> bool:
    return any(rule.search(text) for rule in ONLY_FOR_AI)


def has_key_format(text: str) -> bool:
    return any(rule.search(text) for rule in AI_KEY_FORMATS)


def has_marker(text: str) -> bool:
    """Whether a text was altered by hiding, or copies the marker from such a text."""
    return HIDDEN_TEXT in text.casefold()
