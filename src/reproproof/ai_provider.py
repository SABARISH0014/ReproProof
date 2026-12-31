"""One contract for every AI provider: messages, strict replies, limits and errors.

A provider adapter only translates between this format and its own service. All the
rules live in `complete`, so that an adapter cannot skip them. Everything that a model
returns is untrusted text.
"""

import json
import math
import re
from base64 import b64encode
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import accumulate, batched, pairwise
from typing import ClassVar, Literal, Never, Protocol
from urllib.parse import unquote

from reproproof.ai_hiding import (
    AI_KEY_FORMATS,
    ALL_RULES,
    HIDDEN_TEXT,
    credential_spans,
    finds_more,
    has_key_format,
    has_marker,
    hide_spans,
    merge_spans,
    stepwise_spans,
)
from reproproof.credential_patterns import (
    SIGNATURES,
    contains_credentials,
)
from reproproof.output_safety import SECRETS, credential_content, redact_credentials
from reproproof.search_control import require_positive_count

MAX_TEXT = 262_144
MAX_REPLY_TEXT = 32_768
# The size of the arguments as compact JSON. The text itself may be longer, because of
# spaces and because one character can be written as twelve, such as \ud83d\ude00.
MAX_ARGUMENTS = 8_192
MAX_ARGUMENTS_TEXT = 16 * MAX_ARGUMENTS
MAX_OPAQUE = 262_144
MAX_REPLY_PARTS = 32
MAX_OUTPUT_TOKENS = 8_192
MAX_REPORTED_TOKENS = 10_000_000
# The hard limits for one job. A caller can only set lower ones.
MAX_REQUESTS = 8
MAX_TOKENS = 30_000
MAX_TOOL_CALLS = 10
# The search for the user's own keys looks only at letters and digits, so that quotes,
# line breaks or commas inside a key do not hide it. It finds every piece of a key with at
# least KEY_WINDOW + KEY_STEP letters and digits.
MIN_KEY_LETTERS = 20
MIN_KEY_VARIETY = 8
KEY_WINDOW = 12
KEY_STEP = 4
NOT_KEY_LETTERS = re.compile(r"[^A-Za-z0-9]+")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
CALL_ID = re.compile(r"[\x21-\x7e]{1,256}")
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
LIGHT = re.compile(rb"[A-Za-z ]")
ESCAPE = re.compile(r'\\(?:u([0-9A-Fa-f]{4})|(["\\/bfnrt]))')
DECODING_ROUNDS = 3
# "a://b@" is the shortest text that any pattern matches.
SHORTEST_CREDENTIAL = len("pwd=x")
# How far a split credential is followed, in characters.
SPLIT_WINDOW = 4_096
ESCAPED = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
WAIT = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9})?s?")


class _Hidden:
    """A value that never shows up when it is printed, copied to a dict or saved."""

    __slots__ = ("_value",)
    _value: object

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} cannot be changed")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<hidden>)"

    def __copy__(self) -> "_Hidden":
        return self

    def __deepcopy__(self, memo: object) -> "_Hidden":
        return self

    def __reduce_ex__(self, protocol: object) -> Never:
        raise TypeError(f"{type(self).__name__} cannot be saved")


class ApiKey(_Hidden):
    """A provider key. Only the adapter that sends it calls reveal()."""

    __slots__ = ()

    def __init__(self, value: str) -> None:
        # The message must not repeat the value.
        if (
            type(value) is not str
            or not value
            or not value.isascii()
            or not value.isprintable()
            or " " in value
        ):
            raise ValueError("Expected a non-empty key without spaces")
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        assert isinstance(self._value, str)
        return self._value


class Opaque(_Hidden):
    """Provider-only data. It goes back unchanged, and only to the same provider."""

    __slots__ = ("provider",)
    provider: str

    def __init__(self, provider: str, data: bytes | str) -> None:
        if type(data) not in (bytes, str) or not data or len(data) > MAX_OPAQUE:
            raise ValueError("Expected bounded provider data")
        if isinstance(data, str) and not _encodable(data):
            raise ValueError("Expected valid provider data")
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "_value", data)

    @property
    def data(self) -> bytes | str:
        assert isinstance(self._value, (bytes, str))
        return self._value

    def __eq__(self, other: object) -> bool:
        return (
            type(other) is Opaque
            and self.provider == other.provider
            and type(self._value) is type(other._value)
            and self._value == other._value
        )

    def __hash__(self) -> int:
        return hash((self.provider, self._value))


class Unchecked(_Hidden):
    """A value from a provider that nobody has checked yet."""

    __slots__ = ()

    def __init__(self, value: object) -> None:
        object.__setattr__(self, "_value", value)

    def open(self) -> object:
        return self._value


@dataclass(frozen=True)
class ModelId:
    provider: str
    name: str


# Being on this list does not prove that a key cannot be charged: see
# docs/ai-provider-contract.md.
FREE_MODELS = frozenset(
    {
        ModelId("gemini", "gemini-3.5-flash-lite"),
        # Only for the research comparison. See GEMINI_31 in ai_settings.py.
        ModelId("gemini", "gemini-3.1-flash-lite"),
        ModelId("groq", "openai/gpt-oss-120b"),
        ModelId("openrouter", "nvidia/nemotron-3.5-super-vl:free"),
    }
)


class ErrorKind(StrEnum):
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    AUTHENTICATION = "authentication"
    PAYMENT_REQUIRED = "payment_required"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID_REQUEST = "invalid_request"
    REFUSED = "refused"
    TRUNCATED = "truncated"
    INVALID_REPLY = "invalid_reply"
    MODEL_MISMATCH = "model_mismatch"
    # One of the user's own keys was in the request or in the reply.
    OWN_KEY = "own_key"
    UNKNOWN = "unknown"


class Refusal(StrEnum):
    """Why a reply was refused. These fixed words are all that the model is told."""

    CREDENTIAL = "It held something that looks like a password or key."
    HIDDEN = "It held the mark of hidden text, which must not be in a tool call."
    FORM = "It did not have the expected form, or its tool call was wrong."


RETRY_ONCE = frozenset(
    {
        ErrorKind.RATE_LIMITED,
        ErrorKind.TIMEOUT,
        ErrorKind.UNAVAILABLE,
        ErrorKind.INVALID_REPLY,
    }
)


class ProviderError(Exception):
    """A failed request. It never carries text from the provider."""

    def __init__(
        self,
        kind: ErrorKind,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        reply: "RawReply | None" = None,
        place: str | None = None,
        refusal: Refusal | None = None,
    ) -> None:
        self.kind = ErrorKind(kind)
        # Why a reply was refused, for one more try.
        self.refusal = refusal
        # Where one of the user's own keys was found, such as "request headers".
        self.place = place
        # What an adapter could still read, so that reported tokens are counted. `complete`
        # raises its errors without it.
        self.reply = reply
        self.status = status if type(status) is int and 100 <= status <= 599 else None
        self.retry_after = _seconds(retry_after)
        super().__init__(
            f"AI provider error: {self.kind.value}"
            + (f" (HTTP {self.status})" if self.status is not None else "")
            + (f" in the {place}" if place is not None else "")
        )

    @property
    def retry_once(self) -> bool:
        return self.kind in RETRY_ONCE


class HeldBack(Exception):
    """The guard of a request stopped it before it was sent. It is not counted."""

    def __init__(self) -> None:
        super().__init__("The request was held back before sending")


def _seconds(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    assert isinstance(value, (int, float))
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def parse_wait(value: object) -> float | None:
    """Read a suggested waiting time such as "2" (Groq) or "37.5s" (Gemini)."""
    if type(value) is not str or not WAIT.fullmatch(value):
        return None
    return float(value.removesuffix("s"))


def kind_for_status(status: int) -> ErrorKind:
    """Map an HTTP status. An adapter may know more, such as a spent daily quota."""
    exact = {
        401: ErrorKind.AUTHENTICATION,
        402: ErrorKind.PAYMENT_REQUIRED,
        403: ErrorKind.AUTHENTICATION,
        404: ErrorKind.MODEL_UNAVAILABLE,
        408: ErrorKind.TIMEOUT,
        429: ErrorKind.RATE_LIMITED,
        498: ErrorKind.UNAVAILABLE,
        499: ErrorKind.UNKNOWN,
        501: ErrorKind.INVALID_REQUEST,
        504: ErrorKind.TIMEOUT,
    }
    if status in exact:
        return exact[status]
    if 400 <= status <= 499:
        return ErrorKind.INVALID_REQUEST
    return ErrorKind.UNAVAILABLE if 500 <= status <= 599 else ErrorKind.UNKNOWN


# Credentials


class PossibleKey(ValueError):
    """Something was refused because it looks like a credential.

    It says where, such as "call 1 arguments", and never holds the text.
    """

    def __init__(self, message: str, place: str) -> None:
        self.place = place
        super().__init__(message)


class HiddenMark(ValueError):
    """A tool call holds the mark that stands for hidden text, so it is not usable."""


def _unescape(match: re.Match[str]) -> str:
    if match[1]:
        return chr(int(match[1], 16))
    return ESCAPED.get(match[2], match[2])


def _forms(text: str) -> list[str]:
    """The text, and what it says after one, two and three rounds of decoding."""
    forms = [text]
    while len(forms) <= DECODING_ROUNDS and "\\" in forms[-1]:
        forms.append(ESCAPE.sub(_unescape, forms[-1]))
    return forms


def _secret(text: str) -> bool:
    """Look for a credential, also behind JSON escapes and in JSON inside JSON."""
    return len(text) >= SHORTEST_CREDENTIAL and any(map(_found, _forms(text)))


def _found(text: str) -> bool:
    return finds_more(text) or _shared_found(text)


def _shared_found(text: str) -> bool:
    try:
        return credential_content(text.encode(errors="replace"))
    except RecursionError:
        # The text is JSON that is nested too deeply to decode. Search it as plain text.
        return contains_credentials(text) or any(rule.search(text) for rule in SECRETS)


def _decode(text: str, starts: list[int]) -> tuple[str, list[int]]:
    """Decode the escapes once, and move the starts of the pieces along."""
    decoded: list[str] = []
    moved: list[int] = []
    size = position = 0
    waiting = iter(starts)
    start = next(waiting, None)
    for match in ESCAPE.finditer(text):
        while start is not None and start <= match.start():
            moved.append(size + start - position)
            start = next(waiting, None)
        size += match.start() - position
        # A piece can also start in the middle of an escape.
        while start is not None and start < match.end():
            moved.append(size)
            start = next(waiting, None)
        decoded += text[position : match.start()], _unescape(match)
        size += 1
        position = match.end()
    while start is not None:
        moved.append(size + start - position)
        start = next(waiting, None)
    decoded.append(text[position:])
    # Two starts in one escape stay two, so that a key over them still counts as split.
    return "".join(decoded), moved


def _starts_split(texts: list[str], patterns: tuple[re.Pattern[str], ...]) -> bool:
    """Look for a credential that starts with a piece and ends in a later one.

    A search of the joined text misses it if the piece before ends in a letter.
    """
    text = "".join(texts)
    if len(text) < SHORTEST_CREDENTIAL:
        return False
    starts = sorted(set(accumulate((len(piece) for piece in texts), initial=0)))
    for _ in range(DECODING_ROUNDS + 1):
        for start, end in pairwise(starts):
            window = text[start : start + SPLIT_WINDOW]
            for pattern in patterns:
                match = pattern.match(window)
                if match is not None and start + match.end() > end:
                    return True
        if "\\" not in text:
            return False
        text, starts = _decode(text, starts)
    return False


class OwnKeyFound(ValueError):
    """One of the user's own keys is in a request, so nothing was sent."""

    def __init__(self, places: Iterable[str]) -> None:
        self.places = tuple(places)
        super().__init__(
            f"One of your own keys is in the request: {', '.join(self.places)}. "
            "Nothing was sent."
        )


class KeyRing(_Hidden):
    """The loaded keys, by provider. It finds them in any text and never shows them."""

    __slots__ = ("_pieces",)
    _pieces: frozenset[str]

    def __init__(self, keys: Mapping[str, ApiKey]) -> None:
        pieces: set[str] = set()
        for key in keys.values():
            if type(key) is not ApiKey:
                raise ValueError("Expected provider keys")
            letters = _key_letters(key.reveal())
            if (
                len(letters) < MIN_KEY_LETTERS
                or len(set(letters)) < MIN_KEY_VARIETY
                # The version of a package could be such a key, as in 1.2.post3.
                or letters.lower().replace("post", "").isdigit()
            ):
                # It would match ordinary text.
                raise ValueError("A key is too short or too simple")
            pieces |= _windows(letters, KEY_STEP)
            for shift in range(3):
                # The same key in base64, wherever it starts. The ends depend on what
                # stands next to it.
                encoded = b64encode(b" " * shift + key.reveal().encode()).decode()
                pieces |= _windows(_key_letters(encoded[4:-4]), KEY_WINDOW)
        object.__setattr__(self, "_value", dict(keys))
        object.__setattr__(self, "_pieces", frozenset(pieces))

    @property
    def providers(self) -> tuple[str, ...]:
        """The providers that have a key here."""
        assert isinstance(self._value, dict)
        return tuple(self._value)

    def key(self, provider: str) -> ApiKey:
        assert isinstance(self._value, dict)
        key = self._value.get(provider)
        if type(key) is not ApiKey:
            raise ValueError("No key is loaded for this provider")
        return key

    def found_in(self, *texts: str | bytes) -> bool:
        """Look in all the texts together, also behind JSON or percent escapes."""
        joined = "".join(
            text if isinstance(text, str) else text.decode("latin-1") for text in texts
        )
        for start in {joined, unquote(joined)}:
            for form in _forms(start):
                for text in {form, unquote(form)}:
                    letters = _key_letters(text)
                    if any(piece in letters for piece in self._pieces):
                        return True
        return False


def _key_letters(text: str) -> str:
    return NOT_KEY_LETTERS.sub("", text)


def _windows(letters: str, step: int) -> set[str]:
    starts = range(0, len(letters) - KEY_WINDOW + 1, step)
    return {letters[i : i + KEY_WINDOW] for i in starts}


class LiveProvider:
    """The base of every adapter that sends real requests.

    `complete` uses the keys to search each request and reply, and refuses a request
    that is larger than the provider accepts in one minute.
    """

    name: str
    own_keys: KeyRing
    # None if there is no such limit.
    tokens_per_minute: int | None

    def send(self, request: "Request") -> "RawReply":
        """See Provider.send."""
        raise NotImplementedError


def _within(inner: list[tuple[int, int]], outer: Sequence[tuple[int, ...]]) -> bool:
    """Whether every inner span lies in an outer one. Both are in order."""
    waiting = iter(outer)
    around = next(waiting, None)
    for start, end in inner:
        while around is not None and around[1] < end:
            around = next(waiting, None)
        if around is None or start < around[0]:
            return False
    return True


def _shared_hide(text: str) -> str:
    """Hide what the shared rules find, or all if they find more behind the escapes."""
    if len(text) < SHORTEST_CREDENTIAL:
        return text
    hidden = redact_credentials(text)
    return HIDDEN_TEXT if any(map(_shared_found, _forms(hidden))) else hidden


def _hide(text: str) -> str:
    if len(text) < SHORTEST_CREDENTIAL:
        return text
    if _shared_hide(text) == HIDDEN_TEXT:
        return HIDDEN_TEXT
    spans = credential_spans(text)
    hidden = _hide_places(text, spans)
    steps = stepwise_spans(text)
    if hidden == HIDDEN_TEXT or _within(steps, spans):
        return hidden
    # Only added to the places above, so that this never shows more than they do.
    return _hide_places(text, merge_spans(spans + steps))


def _hide_places(text: str, spans: list[tuple[int, int]]) -> str:
    """Hide these places, or the whole text if a credential is still in it."""
    hidden = hide_spans(text, spans)
    # Behind escapes a credential can be longer than the part that was found.
    form, edges = text, [edge for span in spans for edge in span]
    for _ in range(DECODING_ROUNDS):
        if "\\" not in form:
            break
        form, edges = _decode(form, edges)
        covered = list(batched(edges, 2))
        if not _within(credential_spans(form), covered):
            return HIDDEN_TEXT
    return HIDDEN_TEXT if _secret(hidden) else hidden


def _clean(text: str) -> str:
    """Hide credentials. If one is left, or the text grew too long, hide all of it."""
    hidden = _hide(text)
    return HIDDEN_TEXT if len(hidden) > MAX_TEXT else hidden


def _clean_parts(texts: list[str]) -> list[str]:
    """Clean the texts of one message. A credential can also be split over them."""
    # If the whole text needs other changes than its parts do, something is split. The
    # shared rules are asked by themselves too, because the others can hide this from them.
    if any(
        hide("".join(texts)) != "".join(map(hide, texts))
        for hide in (_shared_hide, _hide)
    ) or _starts_split(texts, ALL_RULES):
        return [HIDDEN_TEXT if text else "" for text in texts]
    return [_clean(text) for text in texts]


# Tools. The small set of types is one that both providers accept.

ParameterType = Literal["string", "integer", "number", "boolean", "string_list"]


@dataclass(frozen=True)
class Parameter:
    name: str
    type: ParameterType
    description: str
    required: bool = True
    choices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_name(self.name)
        _require_description(self.description)
        if self.type not in ("string", "integer", "number", "boolean", "string_list"):
            raise ValueError("Unknown parameter type")
        if type(self.choices) is not tuple or (
            self.choices
            and (
                self.type != "string"
                or any(type(item) is not str for item in self.choices)
            )
        ):
            raise ValueError("Only a string parameter can have a tuple of choices")
        for choice in self.choices:
            _require_description(choice)

    def accepts(self, value: object) -> bool:
        match self.type:
            case "string":
                return type(value) is str and (
                    not self.choices or value in self.choices
                )
            case "integer":
                return type(value) is int
            case "number":
                return type(value) is int or (
                    type(value) is float and math.isfinite(value)
                )
            case "boolean":
                return type(value) is bool
            case "string_list":
                return isinstance(value, list) and all(
                    type(item) is str for item in value
                )


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: tuple[Parameter, ...] = ()
    # Only the first ones of a reply are used, and the rest is ignored. None means all.
    per_reply: int | None = None

    def __post_init__(self) -> None:
        _require_name(self.name)
        _require_description(self.description)
        if self.per_reply is not None:
            require_positive_count(self.per_reply)
        if type(self.parameters) is not tuple:
            raise ValueError("Expected a tuple of parameters")
        names = [parameter.name for parameter in self.parameters]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate parameter")

    def check(self, arguments: Mapping[str, object]) -> None:
        known = {parameter.name: parameter for parameter in self.parameters}
        if arguments.keys() - known.keys() or any(
            parameter.required and parameter.name not in arguments
            for parameter in self.parameters
        ):
            raise ValueError("Wrong set of arguments")
        if not all(known[name].accepts(value) for name, value in arguments.items()):
            raise ValueError("Wrong argument value")

    def schema(self) -> dict[str, object]:
        """Return the parameters as JSON Schema."""
        properties: dict[str, object] = {}
        for parameter in self.parameters:
            entry: dict[str, object] = {"description": parameter.description}
            if parameter.type == "string_list":
                entry |= {"type": "array", "items": {"type": "string"}}
            else:
                entry["type"] = parameter.type
            if parameter.choices:
                entry["enum"] = list(parameter.choices)
            properties[parameter.name] = entry
        return {
            "type": "object",
            "properties": properties,
            "required": [item.name for item in self.parameters if item.required],
        }


def _require_name(name: object) -> None:
    if type(name) is not str or not NAME.fullmatch(name):
        raise ValueError("Expected a short name of letters, digits and underscores")
    if _secret(name):
        raise PossibleKey("A name contains a credential", "name")


def _require_text(text: object, limit: int = MAX_TEXT) -> None:
    if type(text) is not str or len(text) > limit or not _encodable(text):
        raise ValueError("Expected bounded valid text")


def _require_call_id(call_id: object) -> None:
    if type(call_id) is not str or not CALL_ID.fullmatch(call_id):
        raise ValueError("Expected a printable tool call ID")
    if _secret(call_id):
        raise PossibleKey("A tool call ID contains a credential", "ID")
    if any(map(has_marker, _forms(call_id))):
        raise HiddenMark("A tool call ID contains the mark of hidden text")


def _require_description(text: str) -> None:
    _require_text(text)
    if _secret(text):
        raise PossibleKey("A tool definition contains a credential", "description")


def _require_opaque(opaque: object) -> None:
    if opaque is not None and type(opaque) is not Opaque:
        raise ValueError("Expected provider data in an Opaque")


def _encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# Messages. Parts keep the order in which the provider sent them.


@dataclass(frozen=True)
class TextPart:
    text: str
    opaque: Opaque | None = None

    def __repr__(self) -> str:
        """Leave out the text, so that no error report or debug output shows it."""
        return f"{type(self).__name__}(<{len(self.text)} characters>)"

    def __post_init__(self) -> None:
        _require_text(self.text)
        _require_opaque(self.opaque)


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments_json: str
    # True when the provider gave no ID and `complete` made this one.
    id_created: bool = False
    opaque: Opaque | None = None

    def __repr__(self) -> str:
        """Leave out the text, so that no error report or debug output shows it."""
        return f"{type(self).__name__}(<{len(self.arguments_json)} characters>)"

    def __post_init__(self) -> None:
        _require_call_id(self.id)
        if type(self.id_created) is not bool:
            raise ValueError("Expected true or false")
        _require_name(self.name)
        _require_opaque(self.opaque)
        try:
            _check_arguments(_parse_arguments(self.arguments_json))
        except RecursionError:
            raise ValueError("Arguments are nested too deeply") from None

    @property
    def arguments(self) -> dict[str, object]:
        """Return a fresh copy, so that a caller cannot change the history."""
        return _parse_arguments(self.arguments_json)


@dataclass(frozen=True)
class UserMessage:
    text: str

    def __repr__(self) -> str:
        """Leave out the text, so that no error report or debug output shows it."""
        return f"{type(self).__name__}(<{len(self.text)} characters>)"

    def __post_init__(self) -> None:
        _require_text(self.text)


@dataclass(frozen=True)
class AssistantMessage:
    parts: tuple[TextPart | ToolCall, ...]
    opaque: Opaque | None = None

    def __repr__(self) -> str:
        """Leave out the text, so that no error report or debug output shows it."""
        return f"{type(self).__name__}(<{len(self.parts)} parts>)"

    def __post_init__(self) -> None:
        if type(self.parts) is not tuple or not all(
            isinstance(part, (TextPart, ToolCall)) for part in self.parts
        ):
            raise ValueError("Expected a tuple of text and tool calls")
        if not (self.calls or self.text):
            raise ValueError("Expected text or a tool call")
        _require_opaque(self.opaque)
        if len({call.id for call in self.calls}) != len(self.calls):
            raise ValueError("Duplicate tool call ID")
        if _split_arguments([call.arguments for call in self.calls]):
            raise PossibleKey(
                "The tool calls contain a credential", "arguments of all calls together"
            )

    @property
    def calls(self) -> tuple[ToolCall, ...]:
        return tuple(part for part in self.parts if isinstance(part, ToolCall))

    @property
    def text(self) -> str:
        return "".join(part.text for part in self.parts if isinstance(part, TextPart))


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False

    def __repr__(self) -> str:
        """Leave out the text, so that no error report or debug output shows a log."""
        return f"{type(self).__name__}(<{len(self.content)} characters>)"

    def __post_init__(self) -> None:
        _require_call_id(self.call_id)
        _require_name(self.name)
        _require_text(self.content)
        if type(self.is_error) is not bool:
            raise ValueError("Expected true or false")


@dataclass(frozen=True)
class ToolResults:
    """All results of one assistant message, in the order of its calls."""

    results: tuple[ToolResult, ...]

    def __post_init__(self) -> None:
        if type(self.results) is not tuple or not all(
            type(result) is ToolResult for result in self.results
        ):
            raise ValueError("Expected a tuple of tool results")


Message = UserMessage | AssistantMessage | ToolResults
ToolChoice = Literal["auto", "required", "none"]


@dataclass(frozen=True)
class Request:
    model: ModelId
    system: str
    messages: tuple[Message, ...]
    max_output_tokens: int
    timeout_seconds: float
    tools: tuple[Tool, ...] = ()
    tool_choice: ToolChoice = "auto"
    # Called directly before the HTTP request. It returns the longest timeout that is still
    # allowed, or raises HeldBack.
    guard: "Callable[[], float] | None" = field(default=None, repr=False, compare=False)
    # Why the last reply was refused. `prepare` adds it to the system text.
    refusal: Refusal | None = None

    def __repr__(self) -> str:
        """Leave out the text, so that no error report or debug output shows it."""
        return f"{type(self).__name__}(<{len(self.messages)} messages>)"

    def __post_init__(self) -> None:
        _require_text(self.system)
        require_positive_count(self.max_output_tokens)
        if self.max_output_tokens > MAX_OUTPUT_TOKENS:
            raise ValueError("Too many output tokens requested")
        if not _seconds(self.timeout_seconds):
            raise ValueError("Expected a positive finite timeout")
        if type(self.tools) is not tuple or type(self.messages) is not tuple:
            raise ValueError("Expected tuples of tools and messages")
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("Duplicate tool")
        if self.tool_choice not in ("auto", "required", "none"):
            raise ValueError("Unknown tool choice")
        if self.refusal is not None and type(self.refusal) is not Refusal:
            raise ValueError("Expected one of the fixed reasons")
        if self.tool_choice == "required" and not self.tools:
            raise ValueError("A required tool call needs a tool")
        _require_history(self.messages)
        tools = {tool.name: tool for tool in self.tools}
        for call in _calls(self.messages):
            # An older call may belong to a tool that is no longer offered.
            if call.name in tools:
                tools[call.name].check(call.arguments)


def _calls(messages: tuple[Message, ...]) -> list[ToolCall]:
    return [
        call
        for message in messages
        if isinstance(message, AssistantMessage)
        for call in message.calls
    ]


def _require_history(messages: tuple[Message, ...]) -> None:
    """Every tool call needs its result at once, in order: Gemini refuses the rest."""
    waiting: tuple[ToolCall, ...] = ()
    previous: Message | None = None
    for message in messages:
        if isinstance(message, ToolResults):
            found = [(result.call_id, result.name) for result in message.results]
            if not waiting or found != [(call.id, call.name) for call in waiting]:
                raise ValueError("Tool results do not match the tool calls")
            waiting = ()
        elif isinstance(message, AssistantMessage):
            if previous is None or isinstance(previous, AssistantMessage):
                raise ValueError("An assistant message must answer something")
            waiting = message.calls
        elif isinstance(message, UserMessage):
            if waiting:
                raise ValueError("A tool call has no result")
        else:
            raise ValueError("Unknown message")  # noqa: TRY004
        previous = message
    if previous is None or isinstance(previous, AssistantMessage):
        raise ValueError("Expected a user message or tool results at the end")
    calls = _calls(messages)
    if len({call.id for call in calls}) != len(calls):
        raise ValueError("Two tool calls have the same ID")


# What an adapter returns. Nothing in it has been checked yet.


class _Raw:
    """Hide every value when a reply is printed or copied to a dict."""

    _values: ClassVar[tuple[str, ...]]

    def __post_init__(self) -> None:
        for name in self._values:
            value = getattr(self, name)
            if type(value) is not Unchecked:
                object.__setattr__(self, name, Unchecked(value))

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<unchecked>)"

    def read(self, name: str) -> object:
        value = getattr(self, name)
        return value.open() if type(value) is Unchecked else value


@dataclass(frozen=True, repr=False)
class RawText(_Raw):
    _values = ("text", "opaque")

    text: object
    opaque: object = None


@dataclass(frozen=True, repr=False)
class RawCall(_Raw):
    _values = ("name", "arguments", "id", "opaque")

    name: object
    # JSON text, or an object that `read_json` decoded. Other decoders silently drop a
    # repeated name.
    arguments: object
    id: object = None
    opaque: object = None


@dataclass(frozen=True, repr=False)
class Usage(_Raw):
    """Tokens as reported. `output` includes reasoning tokens.

    Gemini reports reasoning apart from its output, so its adapter adds the two.
    Groq already includes it.
    """

    _values = ("input", "output", "reasoning", "total")

    input: object
    output: object
    reasoning: object = None
    total: object = None


class Finish(StrEnum):
    COMPLETE = "complete"
    TRUNCATED = "truncated"
    REFUSED = "refused"
    MALFORMED = "malformed"
    # The provider says that our request was wrong, so it would fail again.
    INVALID_REQUEST = "invalid_request"


@dataclass(frozen=True, repr=False)
class RawReply(_Raw):
    _values = ("model", "opaque")

    model: object
    parts: tuple[RawText | RawCall, ...]
    finish: Finish
    usage: Usage | None
    opaque: object = None

    def __post_init__(self) -> None:
        super().__post_init__()
        # An adapter could put raw values here too. These are refused later.
        if type(self.finish) is not Finish:
            object.__setattr__(self, "finish", Unchecked(self.finish))
        if self.usage is not None and type(self.usage) is not Usage:
            object.__setattr__(self, "usage", Unchecked(self.usage))
        if type(self.parts) is not tuple:
            object.__setattr__(self, "parts", Unchecked(self.parts))
        elif not all(type(part) in (RawText, RawCall) for part in self.parts):
            object.__setattr__(self, "parts", (Unchecked(self.parts),))


class Provider(Protocol):
    @property
    def name(self) -> str: ...

    def send(self, request: Request) -> RawReply:
        """Send exactly one HTTP request, with no retry, or raise ProviderError."""
        ...


# Limits


class Limit(StrEnum):
    REQUESTS = "max_requests"
    TOKENS = "max_tokens"
    TOOL_CALLS = "max_tool_calls"
    # A limit of the provider, not of the job. Waiting does not help.
    MINUTE_TOKENS = "provider_tokens_per_minute"


class LimitReached(Exception):
    def __init__(self, limit: Limit) -> None:
        self.limit = limit
        super().__init__(f"AI limit reached: {limit.value}")


@dataclass(frozen=True)
class AiLimits:
    """Limits for one job, the same for AI and hybrid search. They can only go down."""

    max_requests: int = MAX_REQUESTS
    max_tokens: int = MAX_TOKENS
    max_tool_calls: int = MAX_TOOL_CALLS

    def __post_init__(self) -> None:
        for value, most in (
            (self.max_requests, MAX_REQUESTS),
            (self.max_tokens, MAX_TOKENS),
            (self.max_tool_calls, MAX_TOOL_CALLS),
        ):
            require_positive_count(value)
            if value > most:
                raise ValueError("Above the hard limit for one job")


@dataclass(frozen=True)
class RequestRecord:
    requested: ModelId
    reserved_tokens: int
    counted_tokens: int
    # True when the provider did not report usable numbers.
    estimated: bool = True
    outcome: str = "pending"
    answered: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    retry_after: float | None = None
    # Where something was hidden or refused because it looks like a credential. A harmless
    # text can be hit by mistake, so this must be visible. It never holds the text.
    possible_keys: tuple[str, ...] = ()
    # The offered tools that the reply called, also if the reply was then refused. Not in
    # `record`: the agent counts lost suggestions with it. Without the ignored calls.
    called: tuple[str, ...] = ()
    # Calls that were more than a tool allows in one reply, also if the reply was then
    # refused. Not in `record` either.
    ignored: int = 0

    def record(self) -> dict[str, object]:
        return {
            "provider": self.requested.provider,
            "requested_model": self.requested.name,
            "answered_model": self.answered,
            "outcome": self.outcome,
            "reserved_tokens": self.reserved_tokens,
            "counted_tokens": self.counted_tokens,
            "estimated": self.estimated,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "retry_after_seconds": self.retry_after,
            "possible_keys": list(self.possible_keys),
        }


class AiUsage:
    """Count every request before it is sent. Nothing is ever given back but tokens
    that the provider reports as unused."""

    def __init__(self, limits: AiLimits | None = None) -> None:
        self.limits = limits or AiLimits()
        self._records: list[RequestRecord] = []
        self._call_ids: set[str] = set()

    @property
    def records(self) -> tuple[RequestRecord, ...]:
        return tuple(self._records)

    @property
    def requests(self) -> int:
        return len(self._records)

    @property
    def tokens(self) -> int:
        return sum(record.counted_tokens for record in self._records)

    @property
    def tool_calls(self) -> int:
        return len(self._call_ids)

    @property
    def call_ids(self) -> frozenset[str]:
        """Every tool call ID of this job. None may come back for another call."""
        return frozenset(self._call_ids)

    def reserve(self, model: ModelId, tokens: int) -> int:
        """Count one request and all the tokens it could use. Return its index."""
        require_positive_count(tokens)
        if self.requests >= self.limits.max_requests:
            raise LimitReached(Limit.REQUESTS)
        if self.tokens + tokens > self.limits.max_tokens:
            raise LimitReached(Limit.TOKENS)
        self._records.append(RequestRecord(model, tokens, tokens))
        return len(self._records) - 1

    def report(self, index: int, answered: object, usage: Usage | None) -> None:
        """Note the reply. Unusable numbers leave the full reservation counted."""
        record = replace(self._records[index], answered=_model_label(answered))
        numbers = _reported(usage)
        if numbers is not None:
            sent, output, reasoning, total = numbers
            record = replace(
                record,
                counted_tokens=max(sent + output, sent + (reasoning or 0), total or 0),
                estimated=False,
                input_tokens=sent,
                output_tokens=output,
                reasoning_tokens=reasoning,
            )
        self._records[index] = record

    def finish(
        self, index: int, outcome: str, retry_after: float | None = None
    ) -> None:
        self._records[index] = replace(
            self._records[index], outcome=outcome, retry_after=retry_after
        )

    def note_possible_keys(self, index: int, places: Iterable[str]) -> None:
        record = self._records[index]
        self._records[index] = replace(
            record, possible_keys=(*record.possible_keys, *places)
        )

    def note_called(self, index: int, names: tuple[str, ...]) -> None:
        self._records[index] = replace(self._records[index], called=names)

    def note_ignored(self, index: int, calls: int) -> None:
        self._records[index] = replace(self._records[index], ignored=calls)

    def withdraw(self, index: int) -> None:
        """Forget the last request, because it was held back before sending."""
        if index != len(self._records) - 1:
            raise ValueError("Only the last request can be withdrawn")
        del self._records[index]

    def close(self, index: int) -> None:
        """Mark a request that never finished, such as one that the user stopped."""
        if index < len(self._records) and self._records[index].outcome == "pending":
            self.finish(index, "interrupted")

    def add_tool_calls(self, calls: tuple[ToolCall, ...]) -> None:
        if len(self._call_ids) + len(calls) > self.limits.max_tool_calls:
            raise LimitReached(Limit.TOOL_CALLS)
        self._call_ids |= {call.id for call in calls}

    def record(self) -> dict[str, object]:
        return {
            "requests": self.requests,
            "tokens": self.tokens,
            "tokens_estimated": any(record.estimated for record in self._records),
            "tool_calls": self.tool_calls,
            "limits": {
                "max_requests": self.limits.max_requests,
                "max_tokens": self.limits.max_tokens,
                "max_tool_calls": self.limits.max_tool_calls,
            },
            "calls": [record.record() for record in self._records],
        }


def _model_label(name: object) -> str | None:
    if name is None:
        return None
    if type(name) is str and MODEL_NAME.fullmatch(name) and not _secret(name):
        return name
    return "[unreadable]"


def _reported(usage: Usage | None) -> tuple[int, int, int | None, int | None] | None:
    if type(usage) is not Usage:
        return None
    sent, output = _count(usage.read("input")), _count(usage.read("output"))
    reasoning, total = _count(usage.read("reasoning")), _count(usage.read("total"))
    if (usage.read("reasoning") is not None and reasoning is None) or (
        usage.read("total") is not None and total is None
    ):
        return None
    # No request has an empty input, so zero means that nothing was measured.
    return None if not sent or output is None else (sent, output, reasoning, total)


def _count(value: object) -> int | None:
    if type(value) is int and 0 <= value <= MAX_REPORTED_TOKENS:
        return value
    return None


# The live run of 26 December 2026 needed 306 tokens where 238 were estimated.
# The larger of a fixed number and one part in ten is added.
EXTRA_INPUT_TOKENS = {"openrouter": 200}


def estimate_input_tokens(request: Request) -> int:
    """Guess high: one token for two letters or spaces, and one for any other byte.

    Providers count about one token for three or four letters of English, but can split
    a list of version numbers at every digit and dot.
    """
    tokens = 0

    def add(*texts: str | bytes) -> None:
        nonlocal tokens
        # A few tokens for the marks around each item.
        tokens += 16
        for text in texts:
            # Bytes travel as base64.
            data = text.encode() if isinstance(text, str) else b64encode(text)
            light = len(LIGHT.findall(data))
            tokens += (light + 1) // 2 + len(data) - light

    tokens += 16
    add(request.system)
    for tool in request.tools:
        add(tool.name, tool.description, json.dumps(tool.schema()))
    for message in request.messages:
        if isinstance(message, UserMessage):
            add(message.text)
        elif isinstance(message, ToolResults):
            for result in message.results:
                add(result.call_id, result.name, result.content)
        else:
            if message.opaque is not None:
                add(message.opaque.data)
            for part in message.parts:
                if isinstance(part, TextPart):
                    add(part.text)
                else:
                    add(part.id, part.name, part.arguments_json)
                if part.opaque is not None:
                    add(part.opaque.data)
    extra = EXTRA_INPUT_TOKENS.get(request.model.provider)
    return tokens if extra is None else tokens + max(extra, (tokens + 9) // 10)


def tokens_needed(provider: "LiveProvider", request: Request) -> int:
    """Return what `complete` would reserve. Nothing is sent or counted.

    OwnKeyFound and LimitReached have the same meaning as there.
    """
    own = _own_key_places(provider.own_keys, _request_texts(request))
    if own:
        # As in `complete`, this frame must not hold the text.
        del request
        raise OwnKeyFound(own)
    return _reservation(provider, prepare(request))


def has_own_key(provider: "LiveProvider", request: Request) -> bool:
    return bool(_own_key_places(provider.own_keys, _request_texts(request)))


def _reservation(provider: object, request: Request) -> int:
    tokens = estimate_input_tokens(request) + request.max_output_tokens
    if isinstance(provider, LiveProvider):
        accepted = provider.tokens_per_minute
        if accepted is not None and tokens > accepted:
            raise LimitReached(Limit.MINUTE_TOKENS)
    return tokens


# Requests


def prepare(request: Request) -> Request:
    """Hide credentials, and drop data that belongs to another provider."""
    return _prepare(request)[0]


def _changed(place: str, before: list[str], after: list[str]) -> list[str]:
    pairs = zip(before, after, strict=True)
    return [f"{place} {i}" for i, (old, new) in enumerate(pairs, 1) if old != new]


def _prepare(request: Request) -> tuple[Request, list[str]]:
    """Return the request to send, and the places where something was hidden."""
    provider = request.model.provider
    system = _clean(request.system)
    places = ["system"] if system != request.system else []
    if request.refusal is not None:
        # Only now, so that hiding cannot take the reason away.
        explained = _explain(system, request.refusal)
        system = explained if len(explained) <= MAX_TEXT else system

    def own(opaque: Opaque | None) -> Opaque | None:
        return opaque if opaque is not None and opaque.provider == provider else None

    messages: list[Message] = []
    for number, message in enumerate(request.messages, 1):
        if isinstance(message, UserMessage):
            text = _clean(message.text)
            places += [f"message {number}"] if text != message.text else []
            messages.append(UserMessage(text))
        elif isinstance(message, ToolResults):
            given = [result.content for result in message.results]
            contents = _clean_parts(given)
            places += _changed(f"message {number} result", given, contents)
            messages.append(
                ToolResults(
                    tuple(
                        replace(result, content=content)
                        for result, content in zip(
                            message.results, contents, strict=True
                        )
                    )
                )
            )
        else:
            parts: list[TextPart | ToolCall] = []
            given = [part.text for part in message.parts if isinstance(part, TextPart)]
            cleaned = _clean_parts(given)
            places += _changed(f"message {number} text", given, cleaned)
            texts = iter(cleaned)
            for part in message.parts:
                if isinstance(part, ToolCall):
                    parts.append(replace(part, opaque=own(part.opaque)))
                    continue
                kept = TextPart(next(texts), own(part.opaque))
                # Without its data, an empty part means nothing to a new provider.
                if kept.text or kept.opaque is not None:
                    parts.append(kept)
            messages.append(AssistantMessage(tuple(parts), own(message.opaque)))
    done = replace(request, system=system, messages=tuple(messages), refusal=None)
    return done, places


def _own_key_places(
    keys: KeyRing, texts: Iterable[tuple[str, str | bytes]]
) -> list[str]:
    known = list(texts)
    places = [place for place, text in known if keys.found_in(text)]
    if not places and keys.found_in(*(text for _, text in known)):
        return ["several texts together"]
    return list(dict.fromkeys(places))


def _explain(system: str, refusal: Refusal) -> str:
    return f"{system}\n\nYour last reply was refused. {refusal.value}"


def _request_texts(request: Request) -> Iterator[tuple[str, str | bytes]]:
    """Every text of a request, with the texts that can hold a split key together."""
    names: list[tuple[str, str | bytes]] = [("model name", request.model.name)]
    data: list[tuple[str, str | bytes]] = []
    arguments: list[tuple[str, str | bytes]] = []
    yield "system", request.system
    if request.refusal is not None:
        yield "system", _explain(request.system, request.refusal)
    for number, message in enumerate(request.messages, 1):
        place = f"message {number}"
        if isinstance(message, UserMessage):
            yield place, message.text
        elif isinstance(message, ToolResults):
            for result in message.results:
                yield f"{place} result", result.content
                names += [(f"{place} result", result.call_id), (place, result.name)]
        else:
            if message.opaque is not None:
                data.append((f"{place} provider data", message.opaque.data))
            for part in message.parts:
                if part.opaque is not None:
                    data.append((f"{place} provider data", part.opaque.data))
                if isinstance(part, TextPart):
                    yield f"{place} text", part.text
                    continue
                names += [(f"{place} call", part.id), (f"{place} call", part.name)]
                names.append((f"{place} call", part.arguments_json))
                arguments += [
                    (f"{place} call", text) for text in _values(part.arguments)
                ]
    yield from arguments
    for tool in request.tools:
        yield "tools", tool.name
        yield "tools", tool.description
        for text in _strings(tool.schema()):
            yield "tools", text
    yield from names
    yield from data


def _reply_texts(raw: RawReply) -> Iterator[tuple[str, str | bytes]]:
    values = [raw.read("model"), raw.read("opaque")]
    if type(raw.usage) is Usage:
        values += [raw.usage.read(name) for name in Usage._values]
    elif type(raw.usage) is Unchecked:
        values.append(raw.usage.open())
    arguments: list[object] = []
    for part in raw.parts if type(raw.parts) is tuple else ():
        if type(part) is RawText:
            values += [part.read("text"), part.read("opaque")]
        elif type(part) is RawCall:
            values += [part.read(name) for name in ("name", "id", "opaque")]
            found = part.read("arguments")
            values.append(found)
            if isinstance(found, str):
                with suppress(InvalidJson):
                    found = read_json(found)
            arguments.append(found)
    # The arguments also without field names, which can stand between pieces of a key.
    for value, read in (
        *((value, _strings) for value in values),
        *((value, _values) for value in arguments),
    ):
        try:
            texts = [value] if isinstance(value, bytes) else list(read(value))
        except RecursionError:
            continue
        for text in texts:
            yield "reply", text


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _names(value: object) -> Iterator[str]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield key
            yield from _names(item)
    elif isinstance(value, list):
        for item in value:
            yield from _names(item)


def _values(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (Mapping, list)):
        for item in value.values() if isinstance(value, Mapping) else value:
            yield from _values(item)


def _split_arguments(calls: list[dict[str, object]]) -> bool:
    """Look for a key split over the arguments of all the calls of one message.

    Only key shapes: the other patterns would match harmless neighbours here.
    """
    for pieces in (list(_values(calls)), list(_names(calls)), list(_strings(calls))):
        forms = _forms("".join(pieces))
        if any(contains_credentials(form) or has_key_format(form) for form in forms):
            return True
        if _starts_split(pieces, (*SIGNATURES, *AI_KEY_FORMATS)):
            return True
    return False


def _check_arguments(arguments: Mapping[str, object]) -> None:
    if not all(_encodable(text) for text in _strings(arguments)):
        raise ValueError("Expected valid text")
    if any(_secret(text) for text in _strings(arguments)) or _secret(
        json.dumps(arguments, ensure_ascii=False)
    ):
        raise PossibleKey("An argument contains a credential", "arguments")
    if any(has_marker(form) for text in _strings(arguments) for form in _forms(text)):
        raise HiddenMark("An argument contains the mark of hidden text")


# Replies


class InvalidJson(ValueError):
    """The text is not strict JSON. The message never repeats it."""


def _no_constant(name: str) -> Never:
    raise ValueError("Expected standard JSON")


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Expected a finite number")
    return value


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("Duplicate name")
    return found


def read_json(text: str | bytes) -> object:
    """Decode strict JSON. An adapter must read the body of a reply with this.

    Ordinary decoders keep the last of two equal names, so that a repeated argument
    could not be refused any more. Provider libraries decode in that way too.
    """
    value: object = None
    try:
        value = json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_no_constant,
            parse_float=_finite,
        )
        valid = True
    except (ValueError, TypeError, RecursionError):
        valid = False
    # Raised here, because the first error holds the whole text.
    if not valid:
        raise InvalidJson("Expected strict JSON")
    return value


def _parse_arguments(text: object) -> dict[str, object]:
    if type(text) is not str or len(text) > MAX_ARGUMENTS_TEXT:
        raise ValueError("Expected bounded JSON arguments")
    value = read_json(text)
    if not isinstance(value, dict):
        raise ValueError("Expected an object of arguments")  # noqa: TRY004
    if len(_compact(value)) > MAX_ARGUMENTS:
        raise ValueError("Expected bounded JSON arguments")
    return value


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _plain(value: object) -> bool:
    """Accept only what JSON itself can hold. Subclasses could lie about their value."""
    if type(value) is dict:
        return all(type(key) is str and _plain(item) for key, item in value.items())
    if type(value) is list:
        return all(_plain(item) for item in value)
    if type(value) is float:
        return math.isfinite(value)
    return value is None or type(value) in (str, int, bool)


def _read_call(raw: RawCall, tools: Mapping[str, Tool]) -> tuple[str, str]:
    """Return the tool name and the checked arguments, or raise ValueError."""
    name, given = raw.read("name"), raw.read("arguments")
    tool = tools.get(name) if type(name) is str else None
    if tool is None:
        raise ValueError("Unknown tool")
    if type(given) is not str:
        if not _plain(given):
            raise ValueError("Expected JSON arguments")
        given = _compact(given)
    arguments = _parse_arguments(given)
    tool.check(arguments)
    return tool.name, _compact(arguments)


def _surplus(raw: RawReply, request: Request) -> frozenset[int]:
    """Return the places of the calls that are more than their tool allows in a reply."""
    tools = {tool.name: tool for tool in request.tools}
    seen: Counter[str] = Counter()
    found = set()
    for place, part in enumerate(raw.parts if type(raw.parts) is tuple else ()):
        name = part.read("name") if type(part) is RawCall else None
        tool = tools.get(name) if type(name) is str else None
        if tool is None or tool.per_reply is None:
            continue
        seen[tool.name] += 1
        if seen[tool.name] > tool.per_reply:
            found.add(place)
    return frozenset(found)


def _refuse_credentials(calls: list[RawCall]) -> None:
    """Search all calls of a reply, because nobody reads the ignored ones later.

    A credential in one of them still refuses the whole reply. Other mistakes do not.
    """
    arguments = []
    for call in calls:
        found, values = _look_at_arguments(call.read("arguments"))
        if found:
            raise PossibleKey("An argument contains a credential", "arguments")
        call_id = call.read("id")
        if type(call_id) is str and _secret(call_id[:MAX_ARGUMENTS]):
            raise PossibleKey("A tool call ID contains a credential", "ID")
        arguments.append(values)
    if _split_arguments(arguments):
        raise PossibleKey(
            "The tool calls contain a credential", "arguments of all calls together"
        )


def _read_message(
    raw: RawReply, request: Request, used: frozenset[str]
) -> AssistantMessage:
    """Check an untrusted reply. Anything unclear raises ValueError.

    Calls that are more than a tool allows in one reply are left out.
    """
    surplus = _surplus(raw, request)
    # Calls that are ignored anyway must not make the reply too long.
    if type(raw.parts) is not tuple or len(raw.parts) - len(surplus) > MAX_REPLY_PARTS:
        raise ValueError("Expected a bounded reply")
    provider = request.model.provider

    def keep(data: object) -> Opaque | None:
        if data is None:
            return None
        if not isinstance(data, (bytes, str)):
            raise ValueError("Expected provider data as bytes or text")  # noqa: TRY004
        return Opaque(provider, data)

    tools = {tool.name: tool for tool in request.tools}
    if request.tool_choice == "none":
        tools = {}
    # An ID may not repeat one from this reply, from the history or from this job.
    taken = used | {call.id for call in _calls(request.messages)}
    if surplus:
        _refuse_credentials([part for part in raw.parts if type(part) is RawCall])
    kept = [part for place, part in enumerate(raw.parts) if place not in surplus]
    given = [part.read("id") for part in kept if type(part) is RawCall]
    if any(type(call_id) is str and call_id in taken for call_id in given):
        raise ValueError("A tool call ID came back for another call")
    texts = [part.read("text") for part in raw.parts if type(part) is RawText]
    for text in texts:
        _require_text(text, MAX_REPLY_TEXT)
    known = [text for text in texts if isinstance(text, str)]
    if sum(len(text) for text in known) > MAX_REPLY_TEXT:
        raise ValueError("Too much text")
    cleaned = iter(_clean_parts(known))
    parts: list[TextPart | ToolCall] = []
    for part in kept:
        if type(part) is RawCall:
            name, arguments = _read_call(part, tools)
            call_id = part.read("id")
            created = call_id is None or (type(call_id) is str and not call_id)
            if created:
                number = len(parts)
                while (call_id := f"call_{len(request.messages)}_{number}") in (
                    taken | {item for item in given if type(item) is str}
                ):
                    number += MAX_REPLY_PARTS
            if type(call_id) is not str:
                raise ValueError("Expected a text ID")
            parts.append(
                ToolCall(call_id, name, arguments, created, keep(part.read("opaque")))
            )
        elif type(part) is RawText:
            parts.append(TextPart(next(cleaned), keep(part.read("opaque"))))
        else:
            raise ValueError("Unknown reply part")
    message = AssistantMessage(tuple(parts), keep(raw.read("opaque")))
    if request.tool_choice == "required" and not message.calls:
        raise ValueError("Expected a tool call")
    return message


@dataclass(frozen=True)
class Reply:
    message: AssistantMessage
    requested: ModelId
    answered: str
    # Position of this request in AiUsage.records.
    index: int


def complete(
    provider: Provider,
    request: Request,
    usage: AiUsage,
    *,
    allowed: frozenset[ModelId] = FREE_MODELS,
) -> Reply:
    """Send one request under all the rules, and return a checked reply.

    ValueError means that nothing was sent. So does LimitReached for requests or tokens,
    also when the request is larger than the provider accepts in one minute.
    LimitReached for tool calls comes after a counted request whose reply is not used.
    ProviderError means that a request was counted, and nearly always also sent.
    HeldBack means that the guard of the request stopped it. It was not sent or counted.
    """
    # First, and before anything is hidden: an own key here means that there is a bug.
    if isinstance(provider, LiveProvider):
        own = _own_key_places(provider.own_keys, _request_texts(request))
        if own:
            # A traceback can print local values, so this frame must not hold the text.
            del request
            raise OwnKeyFound(own)
    # Then this, so that no error below can show a credential from the request.
    request, places = _prepare(request)
    if request.model not in allowed:
        raise ValueError("This model is not on the list of free models")
    if provider.name != request.model.provider:
        raise ValueError("This model belongs to another provider")
    tokens = _reservation(provider, request)
    index = usage.reserve(request.model, tokens)
    usage.note_possible_keys(index, places)
    try:
        return _exchange(provider, request, usage, index)
    finally:
        usage.close(index)


def _exchange(
    provider: Provider, request: Request, usage: AiUsage, index: int
) -> Reply:
    raw, error = _send(provider.send, request)
    message = None
    if (
        raw is not None
        and isinstance(provider, LiveProvider)
        and _own_key_places(provider.own_keys, _reply_texts(raw))
    ):
        # Nothing of this reply is kept, not even the model name.
        usage.note_possible_keys(index, ["reply"])
        raw, error = None, ProviderError(ErrorKind.OWN_KEY)
    if raw is not None:
        # Usage counts even when the reply is refused below.
        usage.report(index, raw.read("model"), raw.usage)
        usage.note_possible_keys(index, _reply_places(raw))
        usage.note_called(index, _called(raw, request))
        # Also for a reply that is refused below, so that they never count as lost.
        usage.note_ignored(index, len(_surplus(raw, request)))
        if error is None:
            message, error = _judge(raw, request, usage.call_ids)
            refused = error is not None and error.refusal is Refusal.CREDENTIAL
            if refused and not usage.records[index].possible_keys:
                # In an ignored call behind the part of a long reply that is listed.
                usage.note_possible_keys(index, ["reply calls"])
    # A traceback keeps local values, so the reply must go before anything is raised.
    raw = None
    if message is not None:
        try:
            usage.add_tool_calls(message.calls)
        except LimitReached as reached:
            # Not raised again, because its own traceback holds the calls.
            usage.finish(index, reached.limit.value)
            error = LimitReached(reached.limit)
        else:
            usage.finish(index, "accepted")
            return Reply(message, request.model, request.model.name, index)
    message = None
    assert error is not None
    if isinstance(error, HeldBack):
        usage.withdraw(index)
    if isinstance(error, ProviderError):
        if error.place is not None:
            usage.note_possible_keys(index, [error.place])
        usage.finish(index, error.kind.value, error.retry_after)
    raise error


def _called(raw: RawReply, request: Request) -> tuple[str, ...]:
    """Return only names of tools that we offered, never other text of a reply.

    Calls that are more than their tool allows are left out.
    """
    offered = {tool.name for tool in request.tools}
    surplus = _surplus(raw, request)
    given = raw.parts if type(raw.parts) is tuple else ()
    parts = [part for place, part in enumerate(given) if place not in surplus]
    parts = parts[:MAX_REPLY_PARTS]
    names = [part.read("name") for part in parts if type(part) is RawCall]
    return tuple(name for name in names if type(name) is str and name in offered)


def _send(
    send: Callable[[Request], RawReply], request: Request
) -> tuple[RawReply | None, BaseException | None]:
    """Return errors instead of raising them. An error can come with a reply to count.

    An error raised here would keep the original one, whose text can hold a key.
    """
    try:
        raw = send(request)
    except ProviderError as error:
        reply = error.reply if type(error.reply) is RawReply else None
        return reply, ProviderError(
            error.kind,
            status=error.status,
            retry_after=error.retry_after,
            place=error.place,
        )
    except HeldBack:
        return None, HeldBack()
    except TimeoutError:
        return None, ProviderError(ErrorKind.TIMEOUT)
    except InvalidJson:
        return None, ProviderError(ErrorKind.INVALID_REPLY)
    except Exception:  # noqa: BLE001 - its text can hold a key
        return None, ProviderError(ErrorKind.UNKNOWN)
    except BaseException as error:  # noqa: BLE001 - raised again by the caller
        return None, _bare(error)
    if type(raw) is not RawReply:
        return None, ProviderError(ErrorKind.INVALID_REPLY)
    return raw, None


class Interrupted(BaseException):
    """An adapter was stopped by something other than an ordinary error."""


def _bare(error: BaseException) -> BaseException:
    """Return the same kind of interruption without its text."""
    if isinstance(error, KeyboardInterrupt):
        return KeyboardInterrupt()
    if isinstance(error, SystemExit):
        return SystemExit(error.code if type(error.code) is int else 1)
    return GeneratorExit() if isinstance(error, GeneratorExit) else Interrupted()


def _judge(
    raw: RawReply, request: Request, used: frozenset[str]
) -> tuple[AssistantMessage | None, ProviderError | None]:
    model = raw.read("model")
    if type(model) is not str or model != request.model.name:
        return None, ProviderError(ErrorKind.MODEL_MISMATCH)
    if type(raw.finish) is not Finish or raw.finish is Finish.MALFORMED:
        return None, ProviderError(ErrorKind.INVALID_REPLY)
    if raw.finish is not Finish.COMPLETE:
        # The other endings have the same name as their error.
        return None, ProviderError(ErrorKind(raw.finish.value))
    try:
        return _read_message(raw, request, used), None
    except PossibleKey:
        why = Refusal.CREDENTIAL
    except HiddenMark:
        why = Refusal.HIDDEN
    except (ValueError, RecursionError):
        why = Refusal.FORM
    return None, ProviderError(ErrorKind.INVALID_REPLY, refusal=why)


def _reply_places(raw: RawReply) -> list[str]:
    """List every place in a reply that looks like it holds a credential.

    This decides nothing, so it also covers a reply that is refused for another reason.
    The order is fixed: the model name, the texts, then each call.
    """

    def looks_bad(value: object, limit: int) -> bool:
        return type(value) is str and _secret(value[:limit])

    places = ["reply model name"] if looks_bad(raw.read("model"), MAX_TEXT) else []
    parts = raw.parts if type(raw.parts) is tuple else ()
    parts = parts[:MAX_REPLY_PARTS]
    texts = [part.read("text") for part in parts if type(part) is RawText]
    known = [t[:MAX_REPLY_TEXT] if type(t) is str else "" for t in texts]
    places += _changed("reply text", known, _clean_parts(known))
    arguments: list[dict[str, object]] = []
    together = True
    calls = [part for part in parts if type(part) is RawCall]
    for number, call in enumerate(calls, 1):
        if looks_bad(call.read("name"), MAX_ARGUMENTS):
            places.append(f"reply call {number} name")
        if looks_bad(call.read("id"), MAX_ARGUMENTS):
            places.append(f"reply call {number} ID")
        found, values = _look_at_arguments(call.read("arguments"))
        if found:
            places.append(f"reply call {number} arguments")
            together = False
        arguments.append(values)
    if together and _split_arguments(arguments):
        places.append("reply arguments of all calls together")
    return places


def _look_at_arguments(given: object) -> tuple[bool, dict[str, object]]:
    """Say if there is a possible credential, and return the arguments if readable."""
    text = given
    try:
        if type(given) is not str:
            if not _plain(given):
                return False, {}
            text = _compact(given)
        values = _parse_arguments(text)
        _check_arguments(values)
    except PossibleKey:
        return True, {}
    except (ValueError, RecursionError):
        return type(text) is str and _secret(text[:MAX_ARGUMENTS_TEXT]), {}
    return False, values
