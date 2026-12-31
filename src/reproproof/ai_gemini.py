"""Translate the AI provider contract to Gemini's generateContent and back."""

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
    AssistantMessage,
    ErrorKind,
    Finish,
    InvalidJson,
    KeyRing,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Request,
    TextPart,
    ToolResults,
    Usage,
    UserMessage,
    kind_for_status,
    parse_wait,
    read_json,
)
from reproproof.ai_settings import GEMINI, ProviderSettings

MODES = {"auto": "AUTO", "required": "ANY", "none": "NONE"}
FINISH = {
    "STOP": Finish.COMPLETE,
    "MAX_TOKENS": Finish.TRUNCATED,
    "SAFETY": Finish.REFUSED,
    "RECITATION": Finish.REFUSED,
    "LANGUAGE": Finish.REFUSED,
    "BLOCKLIST": Finish.REFUSED,
    "PROHIBITED_CONTENT": Finish.REFUSED,
    "SPII": Finish.REFUSED,
    # The filters and the state of the account stay the same, so a retry cannot help.
    "ESCALATION": Finish.REFUSED,
    "MODEL_ARMOR": Finish.REFUSED,
    "PUP_LIMITED_DISABLED": Finish.REFUSED,
    "CONTINUATION": Finish.TRUNCATED,
}


class GeminiProvider(HttpProvider):
    def __init__(
        self,
        keys: KeyRing,
        sender: Sender = https_post,
        settings: ProviderSettings = GEMINI,
    ) -> None:
        if settings.model.provider != GEMINI.model.provider:
            raise ValueError("These settings belong to another provider")
        path = f"/v1beta/models/{settings.model.name}:generateContent"
        target = Target(settings.host, path, "x-goog-api-key")
        super().__init__(settings, target, keys, sender)

    def send(self, request: Request) -> RawReply:
        answer = self._post(request, request_body(request))
        if answer.status != 200:
            raise _error(answer)
        return _reply(as_dict(read_json(answer.body)))


def request_body(request: Request) -> dict[str, object]:
    # Gemini matches a call without an ID by its name and order.
    created = {
        call.id
        for message in request.messages
        if isinstance(message, AssistantMessage)
        for call in message.calls
        if call.id_created
    }
    body: dict[str, object] = {
        "contents": [_content(message, created) for message in request.messages],
        "generationConfig": {"maxOutputTokens": request.max_output_tokens},
    }
    if request.system:
        body["systemInstruction"] = {"parts": [{"text": request.system}]}
    if request.tools:
        declarations = [
            {
                "name": tool.name,
                "description": tool.description,
                "parametersJsonSchema": tool.schema(),
            }
            for tool in request.tools
        ]
        body["tools"] = [{"functionDeclarations": declarations}]
        body["toolConfig"] = {
            "functionCallingConfig": {"mode": MODES[request.tool_choice]}
        }
    return body


def _content(
    message: UserMessage | AssistantMessage | ToolResults, created: set[str]
) -> dict[str, object]:
    if isinstance(message, UserMessage):
        return {"role": "user", "parts": [{"text": message.text}]}
    parts: list[object] = []
    if isinstance(message, ToolResults):
        for result in message.results:
            response: dict[str, object] = {
                "name": result.name,
                "response": {"error" if result.is_error else "output": result.content},
            }
            if result.call_id not in created:
                response["id"] = result.call_id
            parts.append({"functionResponse": response})
        return {"role": "user", "parts": parts}
    for part in message.parts:
        entry: dict[str, object]
        if isinstance(part, TextPart):
            entry = {"text": part.text}
        else:
            call: dict[str, object] = {"name": part.name, "args": part.arguments}
            if not part.id_created:
                call["id"] = part.id
            entry = {"functionCall": call}
        if part.opaque is not None:
            entry["thoughtSignature"] = part.opaque.data
        parts.append(entry)
    return {"role": "model", "parts": parts}


def _reply(value: dict[str, object]) -> RawReply:
    model, usage = value.get("modelVersion"), _usage(value.get("usageMetadata"))
    feedback = value.get("promptFeedback")
    if value.get("candidates") in (None, []):
        blocked = isinstance(feedback, dict) and feedback.get("blockReason")
        finish = Finish.REFUSED if blocked else Finish.MALFORMED
        return RawReply(model, (), finish, usage)
    try:
        finish, parts = _candidate(only_item(value["candidates"]))
    except InvalidJson:
        # The tokens were used, so the ledger still needs the numbers.
        finish, parts = Finish.MALFORMED, ()
    return RawReply(model, parts, finish, usage)


def _candidate(
    candidate: dict[str, object],
) -> tuple[Finish, tuple[RawText | RawCall, ...]]:
    reason = candidate.get("finishReason")
    if reason == "MISSING_THOUGHT_SIGNATURE":
        # The same request would fail again, whatever the rest of the reply holds.
        return Finish.INVALID_REQUEST, ()
    finish = (
        FINISH.get(reason, Finish.MALFORMED)
        if type(reason) is str
        else (Finish.MALFORMED)
    )
    content = as_dict(or_empty(candidate.get("content"), {}))
    parts: list[RawText | RawCall] = []
    for item in as_list(or_empty(content.get("parts"), [])):
        part = as_dict(item)
        thought = or_empty(part.get("thought"), False)
        if type(thought) is not bool:
            # Hidden thinking could be taken for the answer.
            raise InvalidJson
        # An empty signature is the same as none.
        signature = part.get("thoughtSignature")
        signature = None if signature == "" else signature
        # `partMetadata` only describes the part.
        known = part.keys() - {"thoughtSignature", "thought", "partMetadata"}
        if thought and known <= {"text"}:
            # A summary of the thinking is not the answer, but its data must go back.
            if signature is not None:
                parts.append(RawText("", signature))
        elif known == {"functionCall"}:
            call = as_dict(part["functionCall"])
            parts.append(
                RawCall(
                    call.get("name"), call.get("args", {}), call.get("id"), signature
                )
            )
        elif known == {"text"} or (not known and signature is not None):
            parts.append(RawText(part.get("text", ""), signature))
        else:
            # Something else, such as code or an image, was not asked for.
            finish = Finish.MALFORMED
    return finish, tuple(parts)


def _usage(value: object) -> Usage | None:
    if not isinstance(value, dict):
        return None
    # Gemini leaves out a count of zero, and reports thinking apart from the output.
    thoughts = value.get("thoughtsTokenCount")
    return Usage(
        input=_sum(value.get("promptTokenCount"), value.get("toolUsePromptTokenCount")),
        output=_sum(value.get("candidatesTokenCount", 0), thoughts),
        reasoning=thoughts,
        total=value.get("totalTokenCount"),
    )


def _sum(first: object, second: object) -> object:
    """Add a count that may be missing. An odd value makes the sum unusable."""
    if second is None:
        return first
    if type(first) is not int or type(second) is not int or min(first, second) < 0:
        return None
    return first + second


def _error(answer: Answer) -> ProviderError:
    error = error_object(answer)
    details = error.get("details")
    found = (
        [item for item in details if isinstance(item, dict)]
        if (isinstance(details, list))
        else []
    )
    kind = kind_for_status(answer.status)
    if answer.status == 429 and (
        error.get("code") == "quota_exceeded" or _daily_quota(found)
    ):
        kind = ErrorKind.QUOTA_EXHAUSTED
    if answer.status == 400 and any(
        item.get("reason") == "API_KEY_INVALID" for item in found
    ):
        kind = ErrorKind.AUTHENTICATION
    waits = [parse_wait(item.get("retryDelay")) for item in found]
    wait = next((wait for wait in waits if wait is not None), None)
    if wait is None:
        wait = parse_wait(answer.headers.get("retry-after"))
    return ProviderError(kind, status=answer.status, retry_after=wait)


def _daily_quota(details: list[dict[str, object]]) -> bool:
    for item in details:
        violations = item.get("violations")
        for violation in violations if isinstance(violations, list) else []:
            quota = violation.get("quotaId") if isinstance(violation, dict) else None
            if isinstance(quota, str) and "PerDay" in quota:
                return True
    return False
