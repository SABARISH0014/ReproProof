"""Translate the AI provider contract to OpenRouter's chat completions and back.

OpenRouter passes requests on to other companies, and most of its models cost money. So
each request names one free model and one company, a highest price of zero, and no extras.
"""

import json
import re
from collections.abc import Collection, Iterator
from time import time

from reproproof.ai_groq import read_choice, read_usage
from reproproof.ai_groq import request_body as chat_body
from reproproof.ai_http import (
    Answer,
    HttpProvider,
    Sender,
    Target,
    as_dict,
    error_object,
    https_post,
    only_item,
)
from reproproof.ai_provider import (
    ErrorKind,
    Finish,
    InvalidJson,
    KeyRing,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Request,
    kind_for_status,
    parse_wait,
    read_json,
)
from reproproof.ai_settings import OPENROUTER

# Another company could join later, with other rules for the text that it receives.
COMPANY = "nvidia"
# An account can switch these on for every request. The first one costs money, and the
# others change the request or the reply.
PLUGINS = ("web", "context-compression", "response-healing")
WITHDRAWN = re.compile(r"not a valid model", re.IGNORECASE)
DAILY = re.compile(r"per[- ]day", re.IGNORECASE)
RESET = re.compile(r"[0-9]{1,15}")
STATUS = re.compile(r"[0-9]{3}")
# The limit of one minute never needs a longer wait than this.
LONG_WAIT = 120
# Field names, compared in small letters and without `_` and `-`.
ERROR_FIELDS = ("error", "errors")
CODE_FIELDS = ("code", "status", "statuscode", "httpstatus", "httpcode", "errorcode")
COMPANY_FIELDS = ("provider", "providername")
# JSON can be kept as a text inside JSON, and that again. A reply beyond one of these limits
# is refused. No good reply comes near them.
MAX_TEXT_ROUNDS = 5
MAX_JSON_TEXTS = 1_000
MAX_JSON_LETTERS = 262_144
# Asking again cannot help after these. The most serious one comes first.
LASTING = (
    ErrorKind.PAYMENT_REQUIRED,
    ErrorKind.MODEL_MISMATCH,
    ErrorKind.MODEL_UNAVAILABLE,
    ErrorKind.AUTHENTICATION,
    ErrorKind.QUOTA_EXHAUSTED,
    ErrorKind.INVALID_REQUEST,
    ErrorKind.UNKNOWN,
)


class OpenRouterProvider(HttpProvider):
    def __init__(self, keys: KeyRing, sender: Sender = https_post) -> None:
        path = "/api/v1/chat/completions"
        target = Target(OPENROUTER.host, path, "Authorization", "Bearer ")
        super().__init__(OPENROUTER, target, keys, sender)

    def send(self, request: Request) -> RawReply:
        answer = self._post(request, request_body(request))
        try:
            value = as_dict(read_json(answer.body))
        except InvalidJson:
            if answer.status == 200:
                raise
            value = {}
        places = _places(value)
        kinds = _problems(value, places, answer)
        if kinds:
            raise _error(value, places, answer, kinds)
        return _reply(value)


def request_body(request: Request) -> dict[str, object]:
    body = chat_body(request)
    # The free model supports only the older name, and the routing requires support.
    body["max_tokens"] = body.pop("max_completion_tokens")
    messages = body["messages"]
    assert isinstance(messages, list)
    for message in messages:
        if "reasoning" in message:
            # Both fields must go back exactly as they came.
            message |= as_dict(read_json(message.pop("reasoning")))
    # Built anew each time, so that a change to one body cannot reach the next request.
    body["provider"] = {
        "only": [COMPANY],
        "allow_fallbacks": False,
        "require_parameters": True,
        "max_price": {"prompt": 0, "completion": 0, "request": 0},
    }
    body["plugins"] = [{"id": name, "enabled": False} for name in PLUGINS]
    return body


def _reply(value: dict[str, object]) -> RawReply:
    finish: Finish
    parts: tuple[RawText | RawCall, ...]
    try:
        choice = only_item(value.get("choices"))
        finish, parts, _ = read_choice(choice)
        opaque = _reasoning(as_dict(choice.get("message")))
    except InvalidJson:
        # The tokens were used, so the ledger still needs the numbers.
        finish, parts, opaque = Finish.MALFORMED, (), None
    return RawReply(
        value.get("model"), parts, finish, read_usage(value.get("usage")), opaque
    )


def _reasoning(message: dict[str, object]) -> str | None:
    text, details = message.get("reasoning"), message.get("reasoning_details")
    if not (text is None or isinstance(text, str)) or not (
        details is None or isinstance(details, list)
    ):
        raise InvalidJson
    found = {"reasoning": text, "reasoning_details": details}
    kept = {name: value for name, value in found.items() if value}
    return json.dumps(kept) if kept else None


def _problems(
    value: dict[str, object], places: list[dict[str, object]], answer: Answer
) -> list[ErrorKind]:
    """List every failure that the reply reports, at any depth. A good reply has none."""
    all_read = _open_texts(places)
    found = [item for place in _objects(places) for item in _read(place, ERROR_FIELDS)]
    errors = [error for error in found if error is not None and error != []]
    kinds = [] if all_read else [ErrorKind.UNKNOWN]
    if _has_cost(places):
        kinds.append(ErrorKind.PAYMENT_REQUIRED)
    names = [_read(item, COMPANY_FIELDS) for item in _objects(places)]
    if any(_other_company(name) for found in names for name in found):
        kinds.append(ErrorKind.MODEL_MISMATCH)
    if answer.status != 200:
        message = error_object(answer).get("message")
        kinds.append(_kind(answer.status, message, answer))
        errors = list(places)
    elif not value.get("choices"):
        # Without any answer, a status anywhere can be the reason.
        errors += [place for place in places if _codes(place)]
    if errors and value.get("model") not in (None, OPENROUTER.model.name):
        kinds.append(ErrorKind.MODEL_MISMATCH)
    for item in _objects(errors):
        message = next(iter(_read(item, ("message",))), None)
        kinds += [_kind(code, message, answer) for code in _codes(item)]
    if errors and not kinds:
        # An error without a reason, and with the status of a success.
        kinds.append(ErrorKind.INVALID_REPLY)
    return kinds


def _error(
    value: dict[str, object],
    places: list[dict[str, object]],
    answer: Answer,
    kinds: list[ErrorKind],
) -> ProviderError:
    """Report the most serious failure, so that no other one can hide it."""
    kind = min(kinds, key=lambda kind: LASTING.index(kind) if kind in LASTING else 99)
    wait = parse_wait(answer.headers.get("retry-after"))
    status = None if answer.status == 200 else answer.status
    usage = read_usage(_usage(value, places))
    reply = RawReply(value.get("model"), (), Finish.MALFORMED, usage)
    if wait is None:
        wait = _reset(answer)
    return ProviderError(kind, status=status, retry_after=wait, reply=reply)


def _places(value: dict[str, object]) -> list[dict[str, object]]:
    """Return the whole reply and each of its answers, without the text of the model."""
    choices = value.get("choices")
    found = [{name: item for name, item in value.items() if name != "choices"}]
    for choice in choices if isinstance(choices, list) else []:
        if isinstance(choice, dict):
            found.append({n: item for n, item in choice.items() if n != "message"})
            message = choice.get("message")
            if isinstance(message, dict):
                found.append({"error": message.get("error")})
    return found


class _Opened(list[object]):
    """A text, and the JSON that it holds. A text as a cost is never clearly zero."""


def _open_texts(places: list[dict[str, object]]) -> bool:
    """Read JSON that is kept as a text, such as the error of the company.

    Return False if a limit was reached, so that something could be left unread.
    """
    texts = letters = 0
    left: list[tuple[object, int]] = [(place, 0) for place in places]
    while left:
        inside, rounds = left.pop()
        items = list(inside.items() if isinstance(inside, dict) else ())
        if isinstance(inside, list):
            items = list(enumerate(inside))
        for key, item in items:
            found, depth = item, rounds
            while isinstance(found, str) and found.lstrip()[:1] in ("{", "[", '"'):
                texts, letters = texts + 1, letters + len(found)
                if texts > MAX_JSON_TEXTS or letters > MAX_JSON_LETTERS:
                    return False
                try:
                    found = read_json(found)
                except InvalidJson:
                    break
                depth += 1
                if depth > MAX_TEXT_ROUNDS:
                    return False
            if found is not item:
                inside[key] = _Opened([item, found])  # type: ignore[index]
            left.append((found, depth))
    return True


def _read(item: dict[str, object], names: Collection[str]) -> list[object]:
    values = [inner for name, inner in item.items() if _plain(name) in names]
    return [
        inner
        for value in values
        for inner in (value if type(value) is _Opened else [value])
    ]


def _plain(name: str) -> str:
    return name.casefold().replace("_", "").replace("-", "")


def _objects(value: object) -> Iterator[dict[str, object]]:
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, dict):
            yield item
            left += item.values()
        elif isinstance(item, list):
            left += item


def _has_cost(value: object) -> bool:
    """Say if there is a cost at any depth, or anything that is not clearly zero."""
    left = [(value, False)]
    while left:
        item, is_cost = left.pop()
        if isinstance(item, list):
            left += [(inner, is_cost) for inner in item]
        elif isinstance(item, dict):
            for name, inner in item.items():
                unclear = {"usage": not isinstance(inner, dict)}
                unclear["cost"] = isinstance(inner, dict | list)
                # With a key of the user's own at the other company, that company sends
                # the bill.
                unclear["isbyok"] = inner is not False
                if inner is not None and unclear.get(_plain(name)):
                    return True
                left.append((inner, is_cost or "cost" in name.casefold()))
        elif is_cost and not (
            item is None or (type(item) in (int, float) and item == 0)
        ):
            return True
    return False


def _usage(value: dict[str, object], places: list[dict[str, object]]) -> object:
    """Find the token numbers of a failed request, which can stand inside the error."""
    if value.get("usage") is not None:
        return value["usage"]
    found = [item["usage"] for item in _objects(places) if item.get("usage")]
    # Several different ones cannot be told apart, so the reservation stays counted.
    return found[0] if found and all(item == found[0] for item in found) else None


def _codes(item: dict[str, object]) -> list[int]:
    """Return the HTTP statuses of failures in one object."""
    found = [
        int(code) if isinstance(code, str) and STATUS.fullmatch(code.strip()) else code
        for code in _read(item, CODE_FIELDS)
    ]
    return [code for code in found if type(code) is int and 400 <= code <= 599]


def _other_company(name: object) -> bool:
    """The docs do not promise the name, so a reply without one is accepted."""
    return name is not None and not (
        isinstance(name, str) and name.casefold() == COMPANY
    )


def _kind(status: int, message: object, answer: Answer) -> ErrorKind:
    text = message if isinstance(message, str) else ""
    if status == 400 and WITHDRAWN.search(text):
        return ErrorKind.MODEL_UNAVAILABLE
    if status == 429:
        # Without a wait from the service, a distant reset means the limit of a day.
        given = parse_wait(answer.headers.get("retry-after"))
        long = given is None and (_reset(answer) or 0) > LONG_WAIT
        if long or DAILY.search(text):
            return ErrorKind.QUOTA_EXHAUSTED
    return kind_for_status(status)


def _reset(answer: Answer) -> float | None:
    """Return the seconds until the moment of the reset, which is in milliseconds."""
    reset = answer.headers.get("x-ratelimit-reset", "")
    return max(0.0, int(reset) / 1_000 - time()) if RESET.fullmatch(reset) else None
