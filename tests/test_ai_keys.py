"""Tests for the key file and for the search for the user's own keys."""

import base64
import copy
import json
import random
import string
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest
from ai_wire import (
    DONE,
    GEMINI_KEY,
    GROQ_KEY,
    GROQ_SCRIPT,
    KEYS,
    Service,
    answer,
    gemini_reply,
    groq_call,
    groq_reply,
)
from provider_kit import LOOKUP, Scenario, ask

from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_groq import GroqProvider
from reproproof.ai_keys import KeyFileError, load_keys
from reproproof.ai_provider import (
    AiUsage,
    ApiKey,
    AssistantMessage,
    ErrorKind,
    KeyRing,
    LimitReached,
    Message,
    ModelId,
    Opaque,
    OwnKeyFound,
    ProviderError,
    Request,
    TextPart,
    Tool,
    ToolCall,
    ToolResult,
    ToolResults,
    UserMessage,
    complete,
)
from reproproof.ai_settings import GEMINI, GROQ
from reproproof.ai_settings import PROVIDERS as SETTINGS

PROVIDERS = ("gemini", "groq")

GROQ_LINE = f"GROQ_API_KEY={GROQ_KEY}"
GOOD = f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n"


PLAIN = "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"


def write(folder: Path, data: str | bytes) -> Path:
    path = folder / "keys.txt"
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def check_loaded(path: Path) -> None:
    keys = load_keys(path, PROVIDERS)
    assert keys.key("gemini").reveal() == GEMINI_KEY
    assert keys.key("groq").reveal() == GROQ_KEY


@pytest.mark.parametrize(
    "text",
    [
        GOOD,
        GOOD.replace("\n", "\r\n"),
        GOOD.rstrip("\n"),
        f"  GOOGLE_API_KEY =  {GEMINI_KEY}  \n\n\tGROQ_API_KEY= {GROQ_KEY}\t\n",
        f"GOOGLE_API_KEY='{GEMINI_KEY}'\nGROQ_API_KEY=\"{GROQ_KEY}\"  # mine\n",
        f'GOOGLE_API_KEY=" {GEMINI_KEY} "\nGROQ_API_KEY={GROQ_KEY} # mine\n',
        f"# keys\nexport GOOGLE_API_KEY={GEMINI_KEY}\nOTHER=1\nnonsense\n{GROQ_LINE}\n",
    ],
)
def test_a_key_file_is_read_in_every_usual_form(tmp_path: Path, text: str) -> None:
    check_loaded(write(tmp_path, text))
    check_loaded(write(tmp_path, b"\xef\xbb\xbf" + text.encode()))
    check_loaded(write(tmp_path, text.encode("utf-16")))
    check_loaded(write(tmp_path, b"\xfe\xff" + text.encode("utf-16-be")))


@pytest.mark.parametrize(
    "value",
    [
        "",
        "''",
        '"',
        "   ",
        "# later",
        "short",
        "x" * 19,
        "a" * 60,
        "ab" * 30,
        "-" * 60,
        f"'{GROQ_KEY}",
        f"'{GROQ_KEY}' more",
        f"{GROQ_KEY[:20]} {GROQ_KEY[20:]}",
        GROQ_KEY + "\u00e9",
    ],
)
def test_a_bad_key_is_refused_without_its_value(tmp_path: Path, value: str) -> None:
    path = write(tmp_path, f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={value}\n")
    with pytest.raises(KeyFileError) as caught:
        load_keys(path, PROVIDERS)
    assert str(caught.value) == "GROQ_API_KEY is empty, too short or not a key"
    assert_clean(caught.value, tmp_path)


def assert_clean(error: BaseException, folder: Path) -> None:
    """No value, and no path, in the error or in anything that it carries."""
    assert error.__cause__ is None
    assert error.__context__ is None
    shown = f"{error} {error!r} {vars(error)}"
    assert folder.name not in shown
    assert not KEYS.found_in(shown)
    frame = error.__traceback__
    while frame is not None:
        if Path(frame.tb_frame.f_code.co_filename).name == "ai_keys.py":
            assert not KEYS.found_in(repr(frame.tb_frame.f_locals))
        frame = frame.tb_next


def assert_frames_clean(
    error: BaseException, keys: KeyRing, name: str = "ai_provider.py"
) -> None:
    """The caller's own frame may hold the text, but no frame of this file."""
    seen, frame = 0, error.__traceback__
    while frame is not None:
        if Path(frame.tb_frame.f_code.co_filename).name == name:
            seen += 1
            assert not keys.found_in(*map(repr, frame.tb_frame.f_locals.values()))
        frame = frame.tb_next
    assert seen


def test_other_problems_name_only_the_setting(tmp_path: Path) -> None:
    for data, expected in (
        (GOOD + f"GROQ_API_KEY={GROQ_KEY}\n", "GROQ_API_KEY is in the key file twice"),
        (f"GROQ_API_KEY={GROQ_KEY}", "GOOGLE_API_KEY is missing in the key file"),
        ("", "GOOGLE_API_KEY, GROQ_API_KEY is missing in the key file"),
        (GOOD.encode() + b"\xff", "The key file is not a text file"),
        (GOOD + "x" * 65_536, "The key file is too large"),
    ):
        with pytest.raises(KeyFileError) as caught:
            load_keys(write(tmp_path, data), PROVIDERS)
        assert str(caught.value) == expected
        assert_clean(caught.value, tmp_path)
    for path in (tmp_path, tmp_path / "missing", Path("a\0b")):
        with pytest.raises(KeyFileError, match="key file"):
            load_keys(path, PROVIDERS)


@pytest.mark.parametrize("mark", ["folder", "file"])
def test_a_key_file_inside_a_repository_is_refused(tmp_path: Path, mark: str) -> None:
    # A worktree has a file named .git.
    git = tmp_path / ".git"
    git.mkdir() if mark == "folder" else git.write_text("gitdir: x")
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    with pytest.raises(KeyFileError, match="inside a repository"):
        load_keys(write(deep, GOOD), PROVIDERS)


def test_a_key_file_inside_a_bare_repository_is_refused(tmp_path: Path) -> None:
    for name in ("objects", "refs", "deep"):
        (tmp_path / name).mkdir()
    check_loaded(write(tmp_path, GOOD))
    (tmp_path / "HEAD").write_text("ref: refs/heads/main")
    for folder in (tmp_path, tmp_path / "deep"):
        with pytest.raises(KeyFileError, match="inside a repository"):
            load_keys(write(folder, GOOD), PROVIDERS)


def test_a_key_file_next_to_the_repository_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, keys = tmp_path / "repo", tmp_path / "keys"
    (repository / ".git").mkdir(parents=True)
    keys.mkdir()
    write(keys, GOOD)
    write(repository, GOOD)
    monkeypatch.chdir(repository)
    check_loaded(Path("../keys/keys.txt"))
    for path in ("keys.txt", "../repo/keys.txt", "../keys/../repo/keys.txt"):
        with pytest.raises(KeyFileError, match="inside a repository"):
            load_keys(Path(path), PROVIDERS)


@pytest.mark.parametrize("linked", ["written", "resolved"])
def test_both_ends_of_a_link_must_be_outside_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    """A made-up link, because not every account may create one."""
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    inside, outside = write(tmp_path / "repo", GOOD), write(tmp_path, GOOD)
    path, target = (inside, outside) if linked == "written" else (outside, inside)
    monkeypatch.setattr(Path, "resolve", lambda _: target)
    with pytest.raises(KeyFileError, match="inside a repository"):
        load_keys(path, PROVIDERS)


WRONG = " holds the key of another provider"


def test_keys_on_the_wrong_line_are_refused(tmp_path: Path) -> None:
    for google, groq, expected in (
        (GROQ_KEY, GEMINI_KEY, "GOOGLE_API_KEY" + WRONG),
        (GROQ_KEY, GROQ_KEY, "GOOGLE_API_KEY" + WRONG),
        ("sk-" + PLAIN, GROQ_KEY, "GOOGLE_API_KEY" + WRONG),
        # Two different Google keys.
        (GEMINI_KEY, GEMINI_KEY[::-1], "GROQ_API_KEY" + WRONG),
        (GEMINI_KEY, GEMINI_KEY[:-1], "GROQ_API_KEY" + WRONG),
    ):
        text = f"GOOGLE_API_KEY={google}\nGROQ_API_KEY={groq}\n"
        with pytest.raises(KeyFileError) as caught:
            load_keys(write(tmp_path, text), PROVIDERS)
        assert str(caught.value) == expected
        assert_clean(caught.value, tmp_path)


# The search


def test_a_key_ring_never_shows_or_copies_its_keys() -> None:
    shown = f"{KEYS} {KEYS!r} {[KEYS]} {copy.deepcopy(KEYS)!r}"
    assert not KEYS.found_in(shown)
    assert GROQ_KEY not in shown
    with pytest.raises(ValueError, match="No key"):
        KEYS.key("other")
    for value in ("short-key", "a" * 40):
        with pytest.raises(ValueError, match="too short or too simple") as caught:
            KeyRing({"groq": ApiKey(value)})
        assert value not in str(caught.value)


def escaped(text: str) -> str:
    return "".join(f"\\u{ord(letter):04x}" for letter in text)


def hidden_forms(key: str) -> list[str]:
    url = "".join(f"%{ord(letter):02X}" for letter in key)
    return [
        key,
        f"ok{key}ok",
        f"\x1b[32m{key}_log",
        f"\u00e9{key}\u4e2d",
        f"api_key={key}",
        f"--password {key}",
        json.dumps({"a": {"b": [key]}}),
        json.dumps(json.dumps(json.dumps({"a": key}))),
        escaped(key),
        json.dumps(json.dumps(escaped(key)))[1:-1],
        "x" + escaped(key[:9]) + key[9:],
        url,
        json.dumps(url),
        quote(json.dumps(escaped(key))),
        escaped(url),
        "\n".join(key[i : i + 5] for i in range(0, len(key), 5)),
        '", "'.join(key),
        base64.b64encode(key.encode()).decode(),
        base64.b64encode(f"u:{key}".encode()).decode(),
        base64.urlsafe_b64encode(f"token={key};".encode()).decode(),
        f"cut off here: {key[:20]}",
        f"...{key[-20:]}",
        f"{key[:20]} other text {key[20:]}",
    ]


@pytest.mark.parametrize("key", [GEMINI_KEY, GROQ_KEY])
def test_an_own_key_is_found_in_every_form(key: str) -> None:
    for text in hidden_forms(key):
        assert KEYS.found_in(text), text
        assert KEYS.found_in(text.encode()), text


@pytest.mark.parametrize("key", [GEMINI_KEY, GROQ_KEY, PLAIN])
def test_every_piece_of_sixteen_letters_is_found(key: str) -> None:
    letters = "".join(letter for letter in key if letter.isalnum())
    for start in range(len(letters) - 15):
        assert unknown_key(key).found_in(f"- {letters[start : start + 16]} -")


def test_a_random_key_is_found_wherever_it_is_cut() -> None:
    source = random.Random(20)
    letters = string.ascii_letters + string.digits + "-_."
    for _ in range(300):
        key = "".join(source.choices(letters, k=source.randrange(40, 120)))
        ring = KeyRing({"groq": ApiKey(key)})
        cuts = sorted(source.randrange(len(key) + 1) for _ in range(6))
        pieces = [key[a:b] for a, b in zip([0, *cuts], [*cuts, len(key)], strict=True)]
        texts = [escaped(p) if source.random() < 0.3 else p for p in pieces]
        assert ring.found_in("ok", *texts, "done")
        other = "".join(source.choices(letters, k=2_000))
        assert not ring.found_in(other, KEY_FREE_TEXT)


KEY_FREE_TEXT = (
    "tokenizers==0.13.3 --hash=sha256:" + "0123456789abcdef" * 4 + " MadeUp gsk_ AIzaSy"
)


def test_ordinary_text_is_not_taken_for_an_own_key() -> None:
    folder = Path(__file__).parent / "fixtures" / "classifier"
    for path in sorted(folder.glob("real-*.log")):
        assert not KEYS.found_in(path.read_bytes())
    assert not KEYS.found_in(KEY_FREE_TEXT)
    assert not KEYS.found_in()


CALL = ToolCall("1", "look_up", '{"name":"alpha"}')
THREE = AssistantMessage(tuple(replace(CALL, id=i) for i in "123"))


def results(*texts: str) -> ToolResults:
    return ToolResults(
        tuple(ToolResult(str(i), "look_up", text) for i, text in enumerate(texts, 1))
    )


def unknown_key(letters: str) -> KeyRing:
    """A key that no pattern knows, so that only the exact search can find it."""
    return KeyRing({"gemini": ApiKey(letters), "groq": ApiKey(letters)})


def request_with_key(place: str, key: str) -> Request:
    question = UserMessage("Look.")
    messages: dict[str, tuple[Message, ...]] = {
        "message 1": (UserMessage(f"use\n{key}"),),
        "message 2 text": (
            question,
            AssistantMessage((TextPart(f"ok{key}"),)),
            question,
        ),
        "message 2 call": (
            question,
            AssistantMessage(
                (replace(CALL, arguments_json=json.dumps({"name": key})),)
            ),
            results("ok"),
        ),
        "message 3 result": (question, THREE, results("fine", f"x{key}x", "")),
        "several texts together": (
            question,
            THREE,
            results(f"ok{key[:10]}", key[10:20], f"{key[20:]}ok"),
        ),
        "several texts together: arguments": (
            question,
            AssistantMessage(
                tuple(
                    ToolCall(str(i), "look_up", json.dumps({"name": key[i : i + 10]}))
                    for i in (0, 10, 20)
                )
            ),
            ToolResults(
                tuple(ToolResult(str(i), "look_up", "ok") for i in (0, 10, 20))
            ),
        ),
        "message 2 provider data": (
            question,
            AssistantMessage((TextPart("a", Opaque("gemini", key)),)),
            question,
        ),
    }
    request = ask(GEMINI.model, *messages.get(place, (question,)))
    if place == "system":
        return replace(request, system=f"key {escaped(key)}")
    if place == "tools":
        return replace(request, tools=(replace(LOOKUP, description=f"a {key}"),))
    return request


@pytest.mark.parametrize(
    "place",
    [
        "system",
        "message 1",
        "message 2 text",
        "message 2 call",
        "message 3 result",
        "message 2 provider data",
        "tools",
        "several texts together",
        "several texts together: arguments",
    ],
)
def test_a_request_with_an_own_key_is_never_sent(place: str) -> None:
    # The split pieces of 10 letters are each too short to be found alone.
    keys = unknown_key(PLAIN)
    service = Service(answer(200, gemini_reply(DONE)))
    usage = AiUsage()
    with pytest.raises(OwnKeyFound) as caught:
        complete(GeminiProvider(keys, service), request_with_key(place, PLAIN), usage)
    assert caught.value.places == (place.partition(":")[0],)
    assert not keys.found_in(str(caught.value))
    assert_frames_clean(caught.value, keys)
    assert service.bodies == []
    assert usage.requests == 0


def test_every_text_of_a_request_is_searched() -> None:
    """Also IDs and names, and the key of the other provider."""
    question = UserMessage("Look.")
    long_id = replace(CALL, id="a" + PLAIN)
    named = replace(CALL, name="a" + PLAIN)
    requests = [
        ask(
            GROQ.model,
            question,
            AssistantMessage((long_id,)),
            ToolResults((ToolResult(long_id.id, "look_up", "ok"),)),
        ),
        replace(ask(GROQ.model), tools=(Tool("a" + PLAIN, "Look."),)),
        ask(
            GROQ.model,
            question,
            AssistantMessage((named,)),
            ToolResults((ToolResult("1", named.name, "ok"),)),
        ),
        ask(
            GROQ.model,
            question,
            AssistantMessage((TextPart("a"),), Opaque("other", PLAIN.encode())),
            question,
        ),
    ]
    service = Service(answer(200, groq_reply({"content": "Done."})))
    for request in requests:
        with pytest.raises(OwnKeyFound):
            complete(GroqProvider(unknown_key(PLAIN), service), request, AiUsage())
    with pytest.raises(OwnKeyFound):
        complete(
            GroqProvider(KEYS, service),
            ask(GROQ.model, UserMessage(GEMINI_KEY)),
            AiUsage(),
        )
    assert service.bodies == []


def test_the_finished_body_is_searched_again() -> None:
    """Without `complete`, the adapter itself still refuses."""
    service = Service(answer(200, gemini_reply(DONE)))
    request = ask(GEMINI.model, UserMessage(PLAIN))
    with pytest.raises(ProviderError) as caught:
        GeminiProvider(unknown_key(PLAIN), service).send(request)
    assert caught.value.kind is ErrorKind.OWN_KEY
    assert_frames_clean(caught.value, unknown_key(PLAIN), "ai_http.py")
    assert service.bodies == []


def test_a_direct_call_cannot_change_the_address_or_the_size() -> None:
    service = Service(answer(200, gemini_reply(DONE)))
    for provider, settings in (
        (GeminiProvider(KEYS, service), GEMINI),
        (GroqProvider(KEYS, service), GROQ),
    ):
        name = settings.model.provider
        for model in (ModelId(name, GROQ_KEY), ModelId(name, "../other")):
            with pytest.raises(ValueError, match="another model") as caught:
                provider.send(ask(model))
            assert not KEYS.found_in(str(caught.value))
        provider.tokens_per_minute = 100
        with pytest.raises(LimitReached):
            provider.send(ask(settings.model))
    assert service.targets == []


def test_a_direct_call_drops_a_reply_with_an_own_key() -> None:
    service = Service(answer(200, groq_reply({"content": f"ok{GROQ_KEY}"})))
    with pytest.raises(ProviderError) as caught:
        GroqProvider(KEYS, service).send(ask(GROQ.model))
    assert_frames_clean(caught.value, KEYS, "ai_http.py")


@pytest.mark.parametrize("key", [GROQ_KEY, GEMINI_KEY])
def test_a_reply_with_an_own_key_is_dropped(key: str) -> None:
    replies = [
        answer(200, groq_reply({"content": f"ok{key}"})),
        answer(200, groq_reply({"content": "Done."}, model=f"m{key}")),
        answer(200, groq_reply({"content": "Done.", "reasoning": key})),
        answer(200, groq_reply({"tool_calls": [groq_call(key, "{}")]})),
        answer(
            200,
            groq_reply({"tool_calls": [groq_call("a", json.dumps({"name": key}))]}),
        ),
        answer(401, {"error": {"message": f"Invalid key {key}"}}),
        answer(502, f"<html>{key}</html>"),
        answer(429, "{}", {"retry-after": key}),
        answer(200, f"broken {escaped(key)}"),
    ]
    for reply in replies:
        usage = AiUsage()
        with pytest.raises(ProviderError) as caught:
            complete(GroqProvider(KEYS, Service(reply)), ask(GROQ.model), usage)
        assert caught.value.kind is ErrorKind.OWN_KEY
        assert not caught.value.retry_once
        assert usage.requests == 1
        assert usage.records[0].outcome == "own_key"
        shown = f"{caught.value} {usage.records} {json.dumps(usage.record())}"
        assert not KEYS.found_in(shown)


def test_a_key_split_over_a_reply_is_dropped_too() -> None:
    keys = unknown_key(PLAIN)
    reply = groq_reply(
        {
            "tool_calls": [
                groq_call("a", json.dumps({"name": "ok" + PLAIN[:10]})),
                groq_call("b", json.dumps({"name": PLAIN[10:20]})),
                groq_call("c", json.dumps({"name": PLAIN[20:]})),
            ]
        },
        "tool_calls",
    )
    usage = AiUsage()
    with pytest.raises(ProviderError) as caught:
        complete(
            GroqProvider(keys, Service(answer(200, reply))), ask(GROQ.model), usage
        )
    assert caught.value.kind is ErrorKind.OWN_KEY
    assert usage.records[0].possible_keys == ("reply",)
    assert usage.records[0].answered is None


def test_a_request_without_a_key_passes() -> None:
    service = Service(GROQ_SCRIPT[Scenario.TEXT])
    reply = complete(GroqProvider(KEYS, service), ask(GROQ.model), AiUsage())
    assert reply.message.text == "Done."
    assert service.keys == [GROQ_KEY]
    assert not KEYS.found_in(json.dumps(service.bodies))


@pytest.mark.parametrize(
    "number",
    [
        "31208479.53768124.20594638",
        "31208479.53768124.20594638.post71",
        "9!31208479.53768124.2059463",
        "3120847953768124205946",
    ],
)
def test_a_key_that_could_be_a_version_is_refused(tmp_path: Path, number: str) -> None:
    with pytest.raises(ValueError, match="too short or too simple") as caught:
        KeyRing({"gemini": ApiKey(number)})
    assert number not in str(caught.value)
    path = tmp_path / "keys.txt"
    path.write_text(f"GOOGLE_API_KEY={number}\nGROQ_API_KEY={GROQ_KEY}\n")
    with pytest.raises(KeyFileError, match="^GOOGLE_API_KEY is empty, too") as failed:
        load_keys(path)
    assert number not in str(failed.value)


def test_keys_in_the_real_formats_still_load(tmp_path: Path) -> None:
    source_ = random.Random(28)
    letters = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz0123456789"

    def made(start: str, size: int, signs: str = letters) -> str:
        return start + "".join(source_.choice(signs) for _ in range(size))

    path = tmp_path / "keys.txt"
    for _ in range(200):
        keys = {
            "gemini": source_.choice(
                [made("AI" + "za", 35, letters + "_-"), made("AQ" + ".", 50)]
            ),
            "groq": made("gs" + "k_", 52),
            "openrouter": made("sk-" + "or-v1-", 64, "0123456789abcdef"),
        }
        path.write_text(
            "".join(f"{SETTINGS[name].key_name}={key}\n" for name, key in keys.items())
        )
        ring = load_keys(path, tuple(keys))
        assert all(ring.key(name).reveal() == key for name, key in keys.items())
