"""Translate the AI provider contract to Groq's chat completions and back."""

import re

from reproproof.ai_http import (
    Answer,
    HttpProvider,
    Sender,
    Target,
    as_dict,
    as_list,
    error_object,
    https_post,
    only_item,
    or_empty,
)
from reproproof.ai_provider import (
    ErrorKind,
    Finish,
    InvalidJson,
    KeyRing,
    Message,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Request,
    ToolResults,
    Usage,
    UserMessage,
    kind_for_status,
    parse_wait,
    read_json,
)
from reproproof.ai_settings import GROQ

# Groq has no field for a failed tool, so the content of the result says it.
FAILED = "ERROR: "
DAILY = re.compile(r"per day|\b(?:RPD|TPD)\b", re.IGNORECASE)
FINISH = {
    "stop": Finish.COMPLETE,
    "tool_calls": Finish.COMPLETE,
    "length": Finish.TRUNCATED,
    "content_filter": Finish.REFUSED,
}


class GroqProvider(HttpProvider):
    def __init__(self, keys: KeyRing, sender: Sender = https_post) -> None:
        path = "/openai/v1/chat/completions"
        target = Target(GROQ.host, path, "Authorization", "Bearer ")
        super().__init__(GROQ, target, keys, sender)

    def send(self, request: Request) -> RawReply:
        answer = self._post(request, request_body(request))
        if answer.status != 200:
            raise _error(answer)
        return _reply(as_dict(read_json(answer.body)))


def request_body(request: Request) -> dict[str, object]:
    messages: list[object] = []
    if request.system:
        messages.append({"role": "system", "content": request.system})
    for message in request.messages:
        messages += _messages(message)
    body: dict[str, object] = {
        "model": request.model.name,
        "messages": messages,
        "max_completion_tokens": request.max_output_tokens,
    }
    if request.tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.schema(),
                },
            }
            for tool in request.tools
        ]
        body["tool_choice"] = request.tool_choice
    return body


def _messages(message: Message) -> list[object]:
    if isinstance(message, UserMessage):
        return [{"role": "user", "content": message.text}]
    if isinstance(message, ToolResults):
        return [
            {
                "role": "tool",
                "tool_call_id": result.call_id,
                "name": result.name,
                "content": (FAILED if result.is_error else "") + result.content,
            }
            for result in message.results
        ]
    entry: dict[str, object] = {"role": "assistant", "content": message.text or None}
    if message.calls:
        entry["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments_json},
            }
            for call in message.calls
        ]
    if message.opaque is not None:
        entry["reasoning"] = message.opaque.data
    return [entry]


def _reply(value: dict[str, object]) -> RawReply:
    try:
        finish, parts, reasoning = read_choice(only_item(value.get("choices")))
    except InvalidJson:
        # The tokens were used, so the ledger still needs the numbers.
        finish, parts, reasoning = Finish.MALFORMED, (), None
    return RawReply(
        value.get("model"), parts, finish, read_usage(value.get("usage")), reasoning
    )


def read_choice(
    choice: dict[str, object],
) -> tuple[Finish, tuple[RawText | RawCall, ...], object]:
    """Read one answer in the chat completions format, which OpenRouter uses too."""
    message = as_dict(choice.get("message"))
    reason = choice.get("finish_reason")
    finish = (
        FINISH.get(reason, Finish.MALFORMED)
        if type(reason) is str
        else (Finish.MALFORMED)
    )
    parts: list[RawText | RawCall] = []
    if message.get("content") not in (None, ""):
        parts.append(RawText(message["content"]))
    for item in as_list(or_empty(message.get("tool_calls"), [])):
        call = as_dict(item)
        function = as_dict(call.get("function"))
        if call.get("type", "function") != "function":
            finish = Finish.MALFORMED
        parts.append(
            RawCall(function.get("name"), function.get("arguments"), call.get("id"))
        )
    reasoning = message.get("reasoning")
    return finish, tuple(parts), None if reasoning == "" else reasoning


def read_usage(value: object) -> Usage | None:
    if not isinstance(value, dict):
        return None
    details = value.get("completion_tokens_details")
    return Usage(
        input=value.get("prompt_tokens"),
        output=value.get("completion_tokens"),
        reasoning=details.get("reasoning_tokens")
        if isinstance(details, dict)
        else None,
        total=value.get("total_tokens"),
    )


def _error(answer: Answer) -> ProviderError:
    error = error_object(answer)
    kind = kind_for_status(answer.status)
    message = error.get("message")
    if answer.status == 429 and (
        (isinstance(message, str) and DAILY.search(message))
        or answer.headers.get("x-ratelimit-remaining-requests") == "0"
    ):
        kind = ErrorKind.QUOTA_EXHAUSTED
    if answer.status == 400 and (
        error.get("code") == "tool_use_failed" or "failed_generation" in error
    ):
        # The model wrote a broken call. The request itself was fine.
        kind = ErrorKind.INVALID_REPLY
    return ProviderError(
        kind,
        status=answer.status,
        retry_after=parse_wait(answer.headers.get("retry-after")),
    )
