"""The hiding rules that are only for text to and from an AI provider."""

import json
import random
import subprocess
import sys
import time
import traceback
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from ai_wire import answer, gemini_call, gemini_reply
from test_ai_failover import GOOD, World, broken, http, question
from test_ai_provider import (
    ALL_SHAPES,
    contents,
    raw,
    refused,
    results_request,
    send,
)

from reproproof import ai_failover
from reproproof.ai_failover import AiJob, Mode, providers_for
from reproproof.ai_hiding import (
    AI_URL_CREDENTIALS,
    ALL_RULES,
    HIDDEN_TEXT,
    KEY_FORMATS,
    has_marker,
    stepwise_spans,
)
from reproproof.ai_provider import (
    ESCAPE,
    MAX_TEXT,
    AiLimits,
    AiUsage,
    ApiKey,
    AssistantMessage,
    ErrorKind,
    KeyRing,
    Limit,
    LimitReached,
    LiveProvider,
    PossibleKey,
    ProviderError,
    RawCall,
    RawText,
    Refusal,
    Reply,
    Request,
    ToolCall,
    ToolResult,
    _check_arguments,
    _clean,
    _clean_parts,
    _unescape,
    complete,
    has_own_key,
    prepare,
    tokens_needed,
)
from reproproof.credential_patterns import SIGNATURES
from reproproof.output_safety import SECRETS, credential_content, redact_credentials

VALUE = "Zk3x" + "9Qm7"
LONG = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC2dF4gH6"


def cleaned(text: str) -> str:
    return contents(prepare(results_request("ok ", text)))[1]


def reply_text(text: str) -> str:
    return send(raw(RawText(text))).message.text


# Forms that only the new rules catch

FORMS = [
    f"api_key={VALUE}",
    f"api-key: {VALUE}",
    f"APIKEY={VALUE}",
    f"OPENAI_API_KEY={VALUE}",
    f"AWS_SECRET_ACCESS_KEY={VALUE}",
    f"apiKey: {VALUE}",
    f'"api_key": "{VALUE}"',
    f'"apiKey" : "{VALUE} and more"',
    f"--api-key={VALUE}",
    f"--api-key {VALUE}",
    f"passphrase={VALUE}",
    f"MYSQL_PWD={VALUE}",
    f"passwords={VALUE}",
    f"dbpassword={VALUE}",
    f"PGPASSWORD={VALUE}",
    f"authtoken={VALUE}",
    f"accessToken: {VALUE}",
    f"clientsecret={VALUE}",
    f"--password {VALUE}",
    f"--http-password\t{VALUE}",
    f"--token '{VALUE} and more'",
    f"--client-secret {VALUE}",
    f'--password", "{VALUE}',
    f"--password', '{VALUE}",
    f"Authorization: token {VALUE}",
    f"Authorization: ApiKey {VALUE}",
    f"Authorization: {VALUE}",
    f"Authorization: Custom {VALUE}",
    f"Authorization: Custom {'a' * 60}{VALUE}",
    f'Authorization: OAuth oauth_nonce="u", oauth_signature="{VALUE}"',
    f'Authorization: Hawk id="u", mac="{VALUE}"',
    f"Authorization: AWS4-HMAC-SHA256 Credential=u, Signature={VALUE}",
    *(
        f"{word}_key={VALUE}"
        for word in ("secret", "private", "auth", "account", "encryption", "signing")
    ),
    *(
        f"{word}Token={VALUE}"
        for word in ("refresh", "session", "bearer", "api", "bot", "id")
    ),
    f"Authorization=Basic {VALUE}==",
    f'Authorization: Digest username="u", response="{VALUE}"',
    f'"Authorization": "Token {VALUE}',
]


@pytest.mark.parametrize("form", FORMS)
def test_new_forms_are_hidden_only_in_text_for_an_ai(form: str) -> None:
    # Projects, logs and reports keep today's rules. That is a known gap.
    text = f"pip said {form}"
    assert redact_credentials(text) == text
    assert not credential_content(text.encode())
    for shown in (cleaned(text), reply_text(text)):
        assert HIDDEN_TEXT in shown
        assert VALUE not in shown
        assert "more" not in shown
        assert shown.startswith("pip said ")
    error = refused(raw(RawCall("look_up", {"name": text})))
    assert error.kind is ErrorKind.INVALID_REPLY
    assert error.refusal is Refusal.CREDENTIAL
    assert VALUE not in f"{error}{error.args}{error.refusal}"


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {VALUE}",
        f"Authorization: Basic {VALUE}==",
        f"https://user:{VALUE}@host.invalid/simple",
        f"https://{VALUE}@host.invalid/simple",
        *(f"key {key} end" for key in ALL_SHAPES),
    ],
)
def test_forms_that_the_shared_rules_catch_stay_hidden(text: str) -> None:
    assert credential_content(text.encode())
    for shown in (cleaned(text), reply_text(text)):
        assert HIDDEN_TEXT in shown
        assert VALUE not in shown


@pytest.mark.parametrize(
    "scheme", ["token", "Basic", "Bearer", "ApiKey", "Api-Key", "Negotiate", "Key"]
)
@pytest.mark.parametrize("sign", [":", "="])
def test_an_authorization_without_a_digit_is_hidden(scheme: str, sign: str) -> None:
    assert cleaned(f"Authorization{sign} {scheme} hunt") == "[redacted]"
    # Only a short word after an unknown scheme stays. That is a known limit.
    assert cleaned(f"Authorization{sign} NTLM hunter") == "[redacted]"
    assert cleaned(f"Authorization{sign} Custom hunt") == "[redacted] hunt"
    assert cleaned(f"Authorization{sign} Custom h7") == "[redacted]"


# Nothing that was hidden before may show now


@pytest.mark.parametrize(
    "text",
    [
        *(
            f"{name}: Bearer {VALUE}"
            for name in ("api_key", "X-Api-Key", "accessToken", "dbpassword")
        ),
        f"--token Bearer {VALUE}",
        f"passwd: Bearer bearer {VALUE}",
        f"passwd: Bearer bearer\tBEARER {VALUE}",
        f"api_key=https://u,x:{VALUE}@h/",
        f"api_key=https://u;x:{VALUE}@h/",
        json.dumps(json.dumps({"password": f'a" {VALUE}'})),
        json.dumps(json.dumps({"api_key": f'a" {VALUE}'})),
        json.dumps({"log": json.dumps({"token": f'a" {VALUE}'})}),
        json.dumps(json.dumps({"log": json.dumps({"apiKey": f'a" {VALUE}'})})),
    ],
)
def test_two_rules_on_one_value_hide_all_of_it(text: str) -> None:
    assert VALUE not in cleaned(text)
    assert VALUE not in reply_text(text)


NESTED = [
    f'[["hello"],"{VALUE}"]',
    f'[[["a"]], ["b", {{"c": "{VALUE}"}}]]',
    f'{{"a": {{"b": 1}}, "c": "{VALUE}"}}',
    f'{{"a": [1, 2], "b": {{"c": ["{VALUE}"]}}, "d": "{VALUE}"}}',
    f'["a]", "{VALUE}"]',
    f"['a\\']', '{VALUE}']",
    f'[\n  "a",\n  "{VALUE}"\n]',
    f'["a"]["b", "{VALUE}"]',
    f'["a"]x{{"b", "{VALUE}"}}',
    f'("a", "{VALUE}")',
    f'get("a", "{VALUE}")',
    f"[a)b, {VALUE}]",
    f"[a}}, '{VALUE}']",
    f"{{'a': [x)y], 'b': '{VALUE}'}}",
]


@pytest.mark.parametrize("value", NESTED)
@pytest.mark.parametrize("name", ["api_key", "password", "accessToken"])
def test_a_whole_list_or_object_is_hidden(value: str, name: str) -> None:
    assert cleaned(f"set {name}={value}, then") == "set [redacted], then"
    text = f'{{"{name}": {value}, "next": 1}}'
    assert cleaned(text) == '{"[redacted], "next": 1}'
    for _ in range(2):
        text = json.dumps(text)
        assert VALUE not in cleaned(text)
    assert refused(raw(RawCall("look_up", {"name": text}))).refusal


ODD_TEXTS = [
    "a",
    "]",
    "}",
    ")",
    "[",
    "{",
    '"',
    "'",
    "\\",
    "\\\\",
    ", ",
    " ",
    "x\ny",
    "7.3",
]


def odd_value(source: random.Random, depth: int) -> object:
    """A made-up list, object or text with signs that can mislead the search."""
    kind = source.randrange(4) if depth else 3
    if kind == 0:
        return [odd_value(source, depth - 1) for _ in range(source.randrange(4))]
    if kind == 1:
        keys = ["".join(source.choices(ODD_TEXTS, k=2)) + str(i) for i in range(2)]
        return {key: odd_value(source, depth - 1) for key in keys}
    if kind == 2:
        return VALUE
    return "".join(source.choices(ODD_TEXTS, k=source.randrange(5)))


def test_real_json_and_python_values_are_hidden_as_a_whole() -> None:
    source = random.Random(7)
    for number in range(800):
        value = [odd_value(source, 3), VALUE]
        source.shuffle(value)
        outer = value if number % 2 else {"a": value[0], "]": value[1]}
        name = source.choice(["api_key", "password", "accessToken", "pwd"])
        for shown in (json.dumps(outer), repr(outer), json.dumps(outer, indent=1)):
            text = f"set {name}={shown}, then"
            # The shared rules hide the whole text if they find more behind escapes.
            assert cleaned(text) in ("set [redacted], then", HIDDEN_TEXT), text
        text = json.dumps({name: outer, "next": 1})
        for _ in range(3):
            assert VALUE not in cleaned(text), text
            text = json.dumps(text)


@pytest.mark.parametrize("backslashes", range(8))
def test_backslashes_before_a_quote_are_counted(backslashes: int) -> None:
    listed = ["hello" + "\\" * backslashes, "]", VALUE]
    text = "api_key=" + json.dumps(listed)
    assert cleaned(text) == reply_text(text) == "[redacted]"


@pytest.mark.parametrize("name", ["api_key", "accessToken", "dbpassword"])
def test_only_the_value_goes_in_json_kept_as_a_text(name: str) -> None:
    text = json.dumps({"log": json.dumps({"a": "kept", name: VALUE, "b": "also kept"})})
    shown = cleaned(text)
    assert VALUE not in shown
    assert "kept" in shown
    assert "also kept" in shown
    harmless = json.dumps({"log": json.dumps({"line": "rpassword=7.3"})})
    assert cleaned(harmless) == harmless


def test_a_bracket_inside_quotes_opens_nothing() -> None:
    text = 'set api_key="a[b", then ok'
    assert cleaned(text) == "set [redacted], then ok"


def test_an_open_list_is_hidden_to_the_end_of_its_line() -> None:
    text = f'see token: ["a", "{VALUE}"\nnext line'
    assert cleaned(text) == "see [redacted]\nnext line"


@pytest.mark.parametrize(
    "text",
    [
        "Unexpected token: api_key=[\nV\n]",
        "Unexpected token: password=(\nV\n)",
        "Unexpected token: my_token=[\nV\n]",
        "Unexpected token: (a)api_key=[\nV\n]",
        "Unexpected token: x[0]password=[\nV\n]",
        'Unexpected token: ({"api_key": [\nV\n]})',
        'Unexpected token: ( {"api_key": [\nV\n]} )',
        "api_key=[ Unexpected token: (\nV\n)]",
        "api_key=[ Unexpected token: (\n)\nV\n]",
        "token:{\nUnexpected token:(} V\n)}",
        "token:{\nUnexpected token:(} V",
        "Unexpected token: (\nV\n)",
        "unexpected_token: [\nV\n]",
    ],
)
@pytest.mark.parametrize("end", ["\n", "\r\n"])
def test_a_list_near_a_parser_message_is_hidden_as_a_whole(text: str, end: str) -> None:
    # There is no exception for `Unexpected token:`. Every try at one showed a value.
    shown = cleaned(text.replace("V", VALUE).replace("\n", end) + f"{end}kept")
    assert VALUE not in shown
    assert shown.endswith(f"{HIDDEN_TEXT}{end}kept")


def test_known_limit_error_lines_after_a_parser_message() -> None:
    # The lines are hidden only if the bracket closes later.
    error = "ERROR: build failed with exit code 1"
    text = f"SyntaxError: Unexpected token: (\n{error}\n"
    assert cleaned(text) == f"SyntaxError: Unexpected {HIDDEN_TEXT}\n{error}\n"
    assert cleaned(f"{text})\nkept") == f"SyntaxError: Unexpected {HIDDEN_TEXT}\nkept"


@pytest.mark.parametrize(
    "text",
    [
        'Unexpected token: ({"api_key": [\nV\n]',
        "api_key=[ Unexpected token: (\nV\n]",
        "api_key=[ x (\nV\n]",
    ],
)
def test_known_limit_a_list_with_a_bracket_that_never_closes(text: str) -> None:
    assert VALUE in cleaned(text.replace("V", VALUE))


@pytest.mark.parametrize(
    "log",
    sorted((Path(__file__).parent / "fixtures/classifier").glob("real-*.log")),
    ids=lambda path: path.name,
)
def test_recorded_logs_keep_every_line(log: Path) -> None:
    text = log.read_text("utf-8")
    assert "error" in text.casefold()
    assert cleaned(text) == text


def test_open_brackets_in_a_log_do_not_hide_the_rest() -> None:
    error = "ERROR: no matching distribution"
    build = "building module 17 of 300\n" * 300
    log = "a0.js: Unexpected token: (\n" * 1_000 + build + error
    expected = "a0.js: Unexpected [redacted]\n" * 1_000 + build + error
    assert cleaned(log) == expected
    opened = cleaned("api_key=[a, b\n" * 300 + error)
    assert opened == "[redacted]\n" * 300 + error
    # Very many of them would take too long, so then the rest of the text goes.
    many = cleaned("api_key=[a, b\n" * 15_000 + f"x {VALUE}")
    assert many.startswith("[redacted]\n[redacted]")
    assert VALUE not in many


def test_a_credential_next_to_a_windows_path_hides_only_itself() -> None:
    text = f"C:\\new\\tools: password={VALUE}, then C:\\bin"
    assert cleaned(text) == "C:\\new\\tools: [redacted], then C:\\bin"


def test_signs_before_a_web_address_stay_as_in_the_shared_rules() -> None:
    text = f"0.-+https://user:{VALUE}@host.invalid"
    assert cleaned(text) == redact_credentials(text) == "0.-+[redacted]host.invalid"


def hidden_before(text: str) -> str:
    """What the shared rules alone hide, as before Day 23."""
    hidden = redact_credentials(text)
    form = hidden
    for _ in range(4):
        if credential_content(form.encode()):
            return HIDDEN_TEXT
        form = ESCAPE.sub(_unescape, form)
    return hidden


def test_everything_that_the_shared_rules_hide_stays_hidden() -> None:
    source = random.Random(23)
    names = ["password", "token", "api_key", "dbpassword", "Authorization", "--token"]
    names += ["Bearer", "https://u:", "passwd", "accessToken", "//u:p@h"]
    signs = [
        "=",
        ": ",
        " ",
        '": "',
        '\\": \\"',
        '\\\\\\": \\\\\\"',
        "='",
        ": Basic ",
        ": Bearer ",
    ]
    middles = [
        "",
        "",
        "a ",
        'a\\" ',
        'a\\\\\\" ',
        "a,",
        "a;",
        "a}",
        "a%",
        "a\n",
        "7.3 ",
    ]
    middles += ["PASSWORD ", "\\", "a' ", "{ ", "[", "a@", '" ', "\\n", "=", "bearer "]
    ends = ["", '"', "'", '\\"', "}", "\n", "@h/", " x"]
    hidden = 0
    for _ in range(6_000):
        parts = [source.choice(names), source.choice(signs)]
        parts += [source.choice(middles), source.choice(middles)]
        text = "".join([source.choice(["", "{", '{"', "x "]), *parts, VALUE])
        text += source.choice(ends)
        if VALUE not in hidden_before(text):
            hidden += 1
            assert VALUE not in cleaned(text), text
    assert hidden > 1_200


# What must stay visible, because a repair needs it


@pytest.mark.parametrize(
    "text",
    [
        "rpassword=7.3",
        'rpassword = "^7.3"',
        'rpassword = "7"',
        '"rpassword": "~7.3.1",',
        "rpassword==7.3.1",
        "rpassword>=7.3",
        "rpassword: 1.0.0rc1",
        'rpassword = { version = "7.3", features = [] }',
        '"rpassword": {"version": "7.3"}',
        'rpassword = {version="7.3",default-features=false,features=["std","x-y"]}',
        "(rpassword=7.3)",
        "rpassword = '7.3'",
        '{\\"rpassword\\": \\"7.3\\"}',
        json.dumps(
            json.dumps({"rpassword": {"version": "7.3", "features": ["a", "b"]}})
        ),
        "--password 'PASSWORD'",
        '--token "<TOKEN>"',
        '"--api-key", "KEY"',
        "['rpassword=7.3']",
        "[--password PASSWORD]",
        "api-key: 1.2.x",
        "tiktoken: not found",
        "tiktoken==0.7.0",
        "jsonwebtoken: 9.0.2",
        "--password PASSWORD",
        "--token TOKEN, then",
        "--api-key <KEY>",
        "--api-key API_KEY",
        "--password --force",
        "keyring 25.0: no password store",
        "sk-learn-extension-for-something-long-2",
        "task-proj-requirements-generator",
        "task-" + LONG,
        "sk-" + "learn_extension_for_something_long",
        "see https://host.invalid/simple/psutil/",
    ],
)
def test_harmless_text_stays(text: str) -> None:
    assert cleaned(text) == text
    assert reply_text(text) == text
    reply = send(raw(RawCall("look_up", {"name": text})))
    assert reply.message.calls[0].arguments == {"name": text}


@pytest.mark.parametrize(
    "text",
    [
        "rpassword=7.3xK9bQ",
        "api_key=1.2.3-K9bQ",
        'dbpassword="7.3 xK9bQ"',
        "dbpassword=1234",
        "api_key={ K9bQ",
        'api_key={ version = "K9bQ" }',
        "--password HUNTER",
        "--password PASSWORD1",
        "--password password",
        "--token $PW",
        'api_key=7.3"K9bQ',
        "--password TOKEN'K9bQ",
        'passwords: ["ab", "K9bQ"]',
        "api_key={ab}K9bQ",
        "dbpassword=7.3)K9bQ",
        "api_key=\"7.3'",
        "api_key={version=\"7.3'}",
        'api_key={version="7.3",features=["std""other"]}',
        'api_key={version="7.3",features=["std" "other"]}',
        'api_key={version="7.3",features=[\'std"]}',
        'api_key={version="7.3" optional=true}',
        'api_key={version="7.3",optional=1}',
        '--password "SECRET>"',
        "--password <SECRET",
        "--password \"SECRET'",
        "--password SECRET]K9bQ",
        '--password "TOKEN")K9bQ',
        'api_key={version="7",value="K9bQ"}',
        'api_key={version="7"}K9bQ',
        'api_key={ version = "7", features = ["K9bQ"] }',
        'api_key={ version = "7", features = ["std"], path = "K9bQ" }',
        'dbpassword="ab"K9bQ',
    ],
)
def test_a_value_that_only_looks_like_an_exception_is_hidden(text: str) -> None:
    for shown in (cleaned(text), reply_text(text)):
        assert HIDDEN_TEXT in shown
        assert refused(raw(RawCall("look_up", {"name": text}))).refusal
        for part in ("K9bQ", "7.3", "1234", "HUNTER", "PASSWORD1", "$PW", "SECRET"):
            assert part not in shown


def test_recorded_logs_stay_unchanged() -> None:
    logs = sorted((Path(__file__).parent / "fixtures/classifier").glob("real-*.log"))
    assert logs
    for log in logs:
        text = log.read_text("utf-8")
        assert cleaned(text) == redact_credentials(text), log.name


# Web addresses with an `@` in the password


@pytest.mark.parametrize(
    "login",
    [
        f"user:a@{VALUE}",
        f"user:@{VALUE}@@",
        f"user:a@b@c@{VALUE}",
        # A mail address as the user name.
        f"me@mail.invalid:{VALUE}",
        f"user:a@b:?#{VALUE}",
        *(f"user:a@b{sign}{VALUE}" for sign in ",;'\"()[]{}<>|`"),
        *(f"user:a@{VALUE}{sign}" for sign in ",;'\"()[]{}<>|`"),
        f"user:a,@{VALUE};@c",
    ],
)
@pytest.mark.parametrize("end", ["", "/simple", ":8080/x", ", then", "'}"])
def test_a_password_with_an_at_sign_is_hidden(login: str, end: str) -> None:
    text = f"see https://{login}@host.invalid{end}"
    assert cleaned(text) == f"see [redacted]host.invalid{end}"
    assert reply_text(text) == f"see [redacted]host.invalid{end}"
    # The shared rules stay as they are, so no other project or report is refused.
    assert VALUE in redact_credentials(text)


def test_random_passwords_with_single_signs_are_hidden() -> None:
    chance = random.Random(54)
    pieces = [*"aB3_@@", *(sign + "x" for sign in ",;'\"()[]{}<>|`"), ")@", ",@", "'@"]
    for _ in range(2_000):
        parts = ["".join(chance.choices(pieces, k=chance.randint(0, 6))) for _ in "ab"]
        text = f"x https://u:{parts[0]}@{VALUE}{parts[1]}@host.invalid/y"
        assert cleaned(text) == "x [redacted]host.invalid/y", text


def test_random_passwords_with_at_signs_are_hidden() -> None:
    chance = random.Random(53)
    signs = "aB3-._~!$&*+=:%?#@@@"
    for _ in range(2_000):
        parts = ["".join(chance.choices(signs, k=chance.randint(0, 9))) for _ in "ab"]
        text = f"x https://u:{parts[0]}@{VALUE}{parts[1]}@host.invalid/y"
        assert cleaned(text) == "x [redacted]host.invalid/y", text


@pytest.mark.parametrize("between", [",", ", ", " ", '"', "'", '", "', '","', "','"])
@pytest.mark.parametrize("path", ["", "/simple"])
@pytest.mark.parametrize("more", ["", "a@", "me@mail.invalid:", "a@b,", "a@b'"])
def test_two_addresses_on_one_line_show_no_password(
    between: str, path: str, more: str
) -> None:
    first, second = VALUE, VALUE[::-1]
    text = (
        f"see https://u:{more}{first}@one.invalid{path}{between}"
        f"https://v:{more}{second}@two.invalid{path} end"
    )
    for shown in (cleaned(text), reply_text(text)):
        assert first not in shown
        assert second not in shown
        assert shown.startswith("see [redacted]")
        assert shown.endswith(f"two.invalid{path} end")


@pytest.mark.parametrize(
    "text",
    [
        "git+https://host.invalid/project.git@v1.0",
        "package @ https://host.invalid/file.whl",
        "https://host.invalid/@scope/pkg@1.0 and me@mail.invalid",
        "git@host.invalid:org/repo.git@v1.0",
    ],
)
def test_addresses_without_a_password_stay(text: str) -> None:
    assert cleaned(text) == text


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # The shared rules already hide the user name `git`.
        ("git+ssh://git@h.invalid/org/repo.git@v1.0", "h.invalid/org/repo.git@v1.0"),
        ("https://u:x@h.invalid/a@b", "h.invalid/a@b"),
        ("https://u:x@h.invalid me@mail.invalid", "h.invalid me@mail.invalid"),
        ("https://u:x@h.invalid, me@mail.invalid", "h.invalid, me@mail.invalid"),
        ('https://u:x@h.invalid","mail":"me@m"', 'h.invalid","mail":"me@m"'),
        ("https://u:x@h.invalid','me@mail.invalid'", "h.invalid','me@mail.invalid'"),
        ("https://u:x@h.invalid\\nme@mail.invalid", "h.invalid\\nme@mail.invalid"),
    ],
)
def test_what_follows_the_host_stays(before: str, after: str) -> None:
    assert cleaned(before) == f"[redacted]{after}" == redact_credentials(before)


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("https://u:x@h.invalid?mail=me@mail.invalid", "mail.invalid"),
        ("https://u:x@h.invalid#me@v1", "v1"),
        ("ssh://git@h.invalid:repo.git@v1.0", "v1.0"),
        ("docker://user@h.invalid:5000@sha256:ab", "sha256:ab"),
        ("https://u:x@h.invalid,me@mail.invalid", "mail.invalid"),
    ],
)
def test_known_limit_too_much_of_an_address_is_hidden(text: str, left: str) -> None:
    assert cleaned(text) == f"[redacted]{left}"


@pytest.mark.parametrize(
    ("text", "shared", "left"),
    [
        (
            "https://h.invalid?to=a@one.invalid&cc=b@two.invalid",
            "one.invalid&cc=b@two.invalid",
            "two.invalid",
        ),
        ("https://h.invalid#a@one&b@two", "one&b@two", "two"),
        ("https://h.invalid,a@one,b@two", "one,b@two", "two"),
        ("https://h.invalid:8080,a@one,b@two", "one,b@two", "two"),
    ],
)
def test_known_limit_an_address_without_a_login_loses_more(
    text: str, shared: str, left: str
) -> None:
    # The shared rule already hides up to the first `@`. No password is shown.
    assert redact_credentials(text) == f"[redacted]{shared}"
    assert cleaned(text) == f"[redacted]{left}"


@pytest.mark.parametrize("login", [f"u,x:a@{VALUE}", f"user:2024?b=c@{VALUE}"])
def test_logins_that_look_like_an_address_without_one_are_hidden(login: str) -> None:
    """An exception for addresses without a login would show these passwords."""
    text = f"see https://{login}@host.invalid/simple"
    assert cleaned(text) == "see [redacted]host.invalid/simple"
    assert reply_text(text) == "see [redacted]host.invalid/simple"


@pytest.mark.parametrize("rest", ["b/c", "b\\c", "b,,c", "b,!c", "b c"])
def test_known_limit_signs_that_end_an_address(rest: str) -> None:
    assert rest in cleaned(f"https://user:a@{rest}@host.invalid")


@pytest.mark.parametrize("part", ["a://u:p@", "a://", "@", "x@", "a,", ",", "u@x'"])
def test_long_addresses_are_searched_quickly(part: str) -> None:
    text = "https://u:p@" + part * (500_000 // len(part))
    before = time.process_time()
    list(AI_URL_CREDENTIALS.finditer(text))
    # Normally under 0.1 seconds. Quadratic: minutes.
    assert time.process_time() - before < 5


# OpenAI keys with a `-` near their start

OPENAI_KEYS = [
    "sk-" + kind + "-" + "aB3d-E5gH7_jK9mN1p-Q3sT5vW7yZ9bC2dF4gH6" + LONG
    for kind in ("svcacct", "admin")
]


@pytest.mark.parametrize("key", OPENAI_KEYS)
def test_openai_keys_with_a_hyphen_are_hidden(key: str) -> None:
    for long in (key, key + "aB3-" * 2_000):
        assert cleaned(f"use {long}, then") == "use [redacted], then"
        assert reply_text(f"use {long}, then") == "use [redacted], then"
    assert refused(raw(RawCall("look_up", {"name": key}))).refusal is Refusal.CREDENTIAL
    half = len(key) // 2
    for written in (key, f"use {key}", key.replace("-", "\\u002d", 1)):
        pieces = (written[: half + 5], written[half + 5 :])
        calls = [RawCall("look_up", {"name": text}) for text in pieces]
        assert refused(raw(*calls)).refusal is Refusal.CREDENTIAL
    # After a letter, only the search from the start of each piece finds it.
    calls = [RawCall("look_up", {"name": x}) for x in ("abc", key[:half], key[half:])]
    assert refused(raw(*calls)).refusal is Refusal.CREDENTIAL
    # `key_guard.py` has its own rule. This one must not change which projects it refuses.
    assert not any(rule.search(key) for rule in KEY_FORMATS)


@pytest.mark.parametrize(
    "name",
    [
        "task-admin-tools",
        "sk-admin-tools",
        "flask-admin-MultiTenant2-template-for-docker-2026-arm64",
        "sk-admin-dashboard-texts-for-the-slovak-version-2026-05",
        "sk-svcacct-names-of-the-accounts-for-the-shop-in-the-city",
        "sk-admin-dashboard-texts-for-MyCompany-in-the-city-of-Pune",
    ],
)
def test_names_that_look_like_openai_keys_stay(name: str) -> None:
    assert cleaned(f"install {name}==1.0") == f"install {name}==1.0"
    assert reply_text(name) == name


# Long keys and key blocks

NEW_SHAPES = [
    "sk-" + LONG,
    "sk-" + "svcacct-" + LONG,
    "gh" + "o_" + LONG,
    "gh" + "u_" + LONG,
    "gh" + "s_" + LONG,
    "gh" + "r_" + LONG,
    "AS" + "IA" + "ABCDEFGH12345678",
    "py" + "pi-AgE" + LONG + LONG,
    "np" + "m_" + LONG,
    "h" + "f_" + LONG,
    "gl" + "pat-" + LONG,
]


@pytest.mark.parametrize("key", NEW_SHAPES)
def test_new_key_formats_are_hidden(key: str) -> None:
    assert not credential_content(key.encode())
    assert cleaned(f"use {key}, then") == "use [redacted], then"
    assert reply_text(f"use {key}, then") == "use [redacted], then"
    assert refused(raw(RawCall("look_up", {"name": key}))).refusal is Refusal.CREDENTIAL
    # Also in two pieces, as results and as arguments.
    half = len(key) // 2
    pieces = ("ok", key[:half], key[half:])
    assert contents(prepare(results_request(*pieces))) == [HIDDEN_TEXT] * 3
    for texts in (pieces, (f"use {pieces[1]}", pieces[2])):
        calls = [RawCall("look_up", {"name": text}) for text in texts]
        assert refused(raw(*calls)).refusal is Refusal.CREDENTIAL


@pytest.mark.parametrize("key", [*ALL_SHAPES, *NEW_SHAPES])
@pytest.mark.parametrize("extra", [1, 40, 500, 5_000, 100_000])
@pytest.mark.parametrize("kind", ["A", "7", "a-", "_b", "\u00e9"])
def test_a_long_key_leaves_no_end_visible(key: str, extra: int, kind: str) -> None:
    text = f"before {key}{(kind * extra)[:extra]} after"
    assert cleaned(text) == "before [redacted] after"
    assert reply_text(text[:20_000]).startswith("before [redacted]")


@pytest.mark.parametrize(
    "text",
    [
        'password="a\\"' + VALUE + '"',
        'api_key="a\\"' + VALUE + '"',
        'api_key="a\\" ' + VALUE + '"',
        'password="a\\" ' + VALUE + '"',
        '{\\"token\\": \\"' + VALUE + '\\"}',
        "Bearer abc%" + VALUE,
        "api_key=" + VALUE * 20_000,
        "password=" + VALUE * 20_000,
        'dbpassword="' + VALUE * 20_000,
        "--password " + VALUE * 20_000,
        "Authorization: token " + VALUE * 20_000,
        "Bearer " + VALUE * 20_000,
    ],
)
def test_a_value_leaves_no_end_visible(text: str) -> None:
    shown = cleaned(text)
    assert HIDDEN_TEXT in shown
    assert VALUE[-4:] not in shown
    assert len(shown) < 30


@pytest.mark.parametrize(
    "kind", ["", "RSA ", "EC ", "DSA ", "OPENSSH ", "ENCRYPTED ", "PGP "]
)
def test_a_key_block_is_hidden_also_without_its_end(kind: str) -> None:
    label = f"{kind}PRIVATE KEY" + (" BLOCK" if kind == "PGP " else "")
    begin, end = f"-----BEGIN {label}-----", f"-----END {label}-----"
    lines = f"{VALUE}\n\nComment: made up\n{LONG}\n= last"
    whole = f"before\n{begin}\n{lines}\n{end}\nafter"
    assert cleaned(whole) == "before\n[redacted]\nafter"
    assert reply_text(whole) == "before\n[redacted]\nafter"
    for cut in (begin, f"{begin}\n{lines}", f"{begin}\n{lines}\n{end[:-1]}"):
        # Everything up to the end of the text goes, also what follows the block.
        assert cleaned(f"before\n{cut}\nafter") == "before\n[redacted]"
        assert reply_text(f"before\n{cut}\nafter") == "before\n[redacted]"
        name = {"name": f"{cut}\nafter"}
        assert refused(raw(RawCall("look_up", name))).refusal is Refusal.CREDENTIAL
    # The start and the rest can also come as two results of one message.
    split = results_request(f"{begin}\n{VALUE}", LONG, end)
    assert LONG not in "".join(contents(prepare(split)))


# A tool call with the marker


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "[redacted]"},
        {"name": "1.0 [REDACTED]"},
        {"name": "\\u005bredacted]"},
    ],
)
def test_a_tool_call_with_the_marker_is_refused(arguments: dict[str, object]) -> None:
    error = refused(raw(RawText("ok"), RawCall("look_up", arguments)))
    assert error.kind is ErrorKind.INVALID_REPLY
    assert error.refusal is Refusal.HIDDEN
    with pytest.raises(ValueError, match="mark of hidden text"):
        ToolCall("1", "look_up", '{"a": [{"[redacted]": 1}]}')


def test_a_suggested_fix_is_never_altered() -> None:
    # `api_key=api_key` would be hidden in a text. In a tool call it ends the reply.
    error = refused(raw(RawCall("look_up", {"name": "api_key=api_key"})))
    assert error.refusal is Refusal.CREDENTIAL
    message = send(raw(RawText("Change it to api_key=api_key"))).message
    assert message.text == "Change it to [redacted]"
    assert has_marker(message.text)
    assert not message.calls
    # The marker may stay in ordinary text, so that a conversation can go on.
    again = prepare(results_request("ok", message.text))
    assert contents(again) == ["ok", message.text]
    assert isinstance(again.messages[1], AssistantMessage)


@pytest.mark.parametrize("mark", ["[redacted]", "\\u005bredacted]", "x[REDACTED]"])
def test_a_call_id_with_the_marker_is_refused(mark: str) -> None:
    error = refused(raw(RawCall("look_up", {"name": "a"}, id=mark)))
    assert error.kind is ErrorKind.INVALID_REPLY
    assert error.refusal is Refusal.HIDDEN
    for build in (
        lambda: ToolCall(mark, "look_up", "{}"),
        lambda: ToolResult(mark, "look_up", "a"),
    ):
        with pytest.raises(ValueError, match="mark of hidden text"):
            build()


@pytest.mark.parametrize("call_id", ["pwd=x", "pwd:x", "pwd=xy", "api_key=x"])
def test_a_short_password_is_refused_everywhere(call_id: str) -> None:
    error = refused(raw(RawCall("look_up", {"name": "a"}, id=call_id)))
    assert error.refusal is Refusal.CREDENTIAL
    assert refused(raw(RawCall("look_up", {"name": call_id}))).refusal
    assert cleaned(call_id) == HIDDEN_TEXT
    pieces = (call_id[:4], call_id[4:])
    assert contents(prepare(results_request("ok ", *pieces))) == [HIDDEN_TEXT] * 3


@pytest.mark.parametrize("refusal", [SimpleNamespace(value="x"), "x", 1, ErrorKind])
def test_only_the_fixed_reasons_are_accepted(refusal: object) -> None:
    with pytest.raises(ValueError, match="fixed reasons") as caught:
        replace(question(), refusal=refusal)  # type: ignore[arg-type]
    assert str(caught.value) == "Expected one of the fixed reasons"


# The reason on the retry

ANSWERS: dict[Refusal, dict[str, object]] = {
    Refusal.CREDENTIAL: {"name": f"api_key={VALUE}"},
    Refusal.HIDDEN: {"name": "[redacted]"},
    Refusal.FORM: {"limit": 1, "other": VALUE},
}
WRONG = {why: answer(200, gemini_reply(gemini_call(**a))) for why, a in ANSWERS.items()}


def bodies(world: World, name: str) -> list[str]:
    return [json.dumps(body) for body in world.services[name].bodies]


@pytest.mark.parametrize("why", list(Refusal))
@pytest.mark.parametrize("mode", list(Mode))
def test_the_retry_gives_a_reason_without_the_value(why: Refusal, mode: Mode) -> None:
    world = World(gemini=[WRONG[why], GOOD["gemini"]])
    names = ("gemini",) if mode is Mode.FIXED else ()
    job = world.job(*names, mode=mode)
    asked = question()
    assert isinstance(job.ask(asked), Reply)
    first, second = bodies(world, "gemini")
    assert "refused" not in first
    assert f"Your last reply was refused. {why.value}" in second
    assert sum(reason.value in second for reason in Refusal) == 1
    assert VALUE not in second + json.dumps(job.record())
    assert HIDDEN_TEXT not in second
    # Only the system text changed, and the caller's request did not.
    assert asked == question()
    before, after = world.services["gemini"].bodies
    assert {**before, "systemInstruction": 0} == {**after, "systemInstruction": 0}
    # The estimate counts the reason.
    given = [step.estimated_input_tokens for step in job.steps]
    assert given[0] is not None
    assert given[1] is not None
    assert given[0] < given[1] <= given[0] + 100
    # A later question starts without it.
    assert isinstance(job.ask(asked), Reply)
    assert bodies(world, "gemini")[2] == first


def test_a_reply_without_a_readable_form_gives_the_form_as_reason() -> None:
    world = World(
        gemini=[
            answer(200, gemini_reply(finish="MALFORMED_FUNCTION_CALL")),
            GOOD["gemini"],
        ]
    )
    assert isinstance(world.job().ask(question()), Reply)
    assert Refusal.FORM.value in bodies(world, "gemini")[1]


def test_the_reason_never_costs_the_job_its_retry() -> None:
    """With every budget: the same steps as without a reason, and it is never exceeded."""
    seen = set()
    for budget in range(600, 2_600, 10):
        outcomes = []
        for wanted in (True, False):
            world = World(gemini=[WRONG[Refusal.FORM], GOOD["gemini"]])
            job = world.job(limits=AiLimits(max_tokens=budget))
            with pytest.MonkeyPatch.context() as patch:
                if not wanted:
                    patch.setattr(ai_failover, "_explained", lambda ready, _: ready)
                job.ask(question())
            assert job.usage.tokens <= budget
            outcomes.append(world.order)
            if wanted and world.order == ["gemini", "gemini"]:
                retry = job.steps[0]
                assert (retry.action, retry.why) == ("retry", None)
                seen.add("refused" in bodies(world, "gemini")[1])
        assert outcomes[0] == outcomes[1], budget
    assert seen == {True, False}


def test_the_next_provider_gets_no_reason() -> None:
    world = World(gemini=[WRONG[Refusal.CREDENTIAL]])
    assert isinstance(world.job().ask(question()), Reply)
    assert world.order == ["gemini", "gemini", "groq"]
    assert "refused" not in bodies(world, "groq")[0]
    assert VALUE not in bodies(world, "groq")[0]


@pytest.mark.parametrize(
    "system",
    [
        "Notes.\n-----BEGIN PGP PRIVATE KEY BLOCK-----\nabc",
        "Notes.\n-----BEGIN RSA PRIVATE KEY-----\nabc",
        "Notes. password:",
        "Notes. api_key=",
        "Notes. Authorization:",
        "Notes. --password",
        "Notes. Bearer ",
        "Notes. api_key=[",
        'Notes. password="',
    ],
)
@pytest.mark.parametrize("why", list(Refusal))
def test_hiding_never_takes_the_reason_away(system: str, why: Refusal) -> None:
    world = World(gemini=[WRONG[why], GOOD["gemini"]])
    job = world.job()
    assert isinstance(job.ask(replace(question(), system=system)), Reply)
    second = world.services["gemini"].bodies[1]["systemInstruction"]
    assert f"Your last reply was refused. {why.value}" in json.dumps(second)
    # Both requests name the place where something was hidden.
    first, again = job.usage.records
    assert ("system" in first.possible_keys) == ("system" in again.possible_keys)


@pytest.mark.parametrize(
    "key", ["Yourlastreplywasrefused", "helpYourlastreplywas", "lastreplywasrefusedIt"]
)
def test_a_reason_that_equals_an_own_key_is_left_out(key: str) -> None:
    world = World(gemini=[WRONG[Refusal.FORM], GOOD["gemini"]])
    keys = KeyRing({"gemini": ApiKey(key)})
    job = AiJob(
        providers_for(keys, ("gemini",), world.sender),
        world.breaker,
        mode=Mode.FIXED,
        seconds=600,
        now=lambda: world.time,
        sleep=world.sleep,
    )
    assert isinstance(job.ask(question()), Reply)
    first, second = bodies(world, "gemini")
    assert first == second
    assert job.usage.requests == 2


def test_the_reason_is_searched_for_own_keys_too() -> None:
    keys = KeyRing({"gemini": ApiKey("Yourlastreplywasrefused")})
    (provider,) = providers_for(keys, ("gemini",), World().sender)
    assert not has_own_key(provider, question())
    assert has_own_key(provider, replace(question(), refusal=Refusal.FORM))


# After hiding, `Go api_key=...` ends with the marker, and the reason comes right after it.
JOINED_KEY = "GoredactedYourlastre"


@pytest.mark.parametrize("name", ["gemini", "groq", "openrouter"])
@pytest.mark.parametrize("mode", list(Mode))
def test_a_reason_that_equals_a_key_only_after_hiding_is_left_out(
    name: str, mode: Mode
) -> None:
    world = World(**{name: [broken(name), GOOD[name]]})
    job = AiJob(
        providers_for(KeyRing({name: ApiKey(JOINED_KEY)}), (name,), world.sender),
        world.breaker,
        mode=mode,
        seconds=600,
        now=lambda: world.time,
        sleep=world.sleep,
    )
    asked = replace(question(), system=f"Go api_key={VALUE}")
    assert isinstance(job.ask(asked), Reply)
    first, second = bodies(world, name)
    assert first == second
    assert "last reply" not in second
    assert job.usage.requests == len(world.order) == 2
    assert JOINED_KEY not in repr((job.record(), job.steps, job.ending))


def test_the_last_check_still_stops_a_key_that_hiding_put_together() -> None:
    # The question itself equals the key after hiding, so nothing may be sent at all.
    world = World(gemini=[GOOD["gemini"]])
    key = "GoredactedNowRepairIt"
    (provider,) = providers_for(
        KeyRing({"gemini": ApiKey(key)}), ("gemini",), world.sender
    )
    asked = replace(question(), system=f"Go api_key={VALUE} Now Repair It")
    assert not has_own_key(provider, asked)
    assert has_own_key(provider, prepare(asked))
    with pytest.raises(ProviderError) as caught:
        complete(provider, asked, AiUsage())
    assert caught.value.kind is ErrorKind.OWN_KEY
    assert world.order == []
    shown = "".join(traceback.format_exception(caught.value))
    trace = caught.value.__traceback__
    while trace is not None:
        shown += repr(trace.tb_frame.f_locals) if "src" in str(trace.tb_frame) else ""
        trace = trace.tb_next
    assert key not in shown
    assert VALUE not in str(caught.value)


def test_the_reason_is_added_only_once() -> None:
    request = prepare(replace(question(), refusal=Refusal.FORM))
    assert request.refusal is None
    assert request.system.count("refused") == 1
    assert prepare(request) == request


def test_other_failures_give_no_reason() -> None:
    world = World(gemini=[http("gemini", 503), GOOD["gemini"]])
    assert isinstance(world.job().ask(question()), Reply)
    first, second = bodies(world, "gemini")
    assert first == second


def test_a_reason_longer_than_a_text_is_left_out() -> None:
    system = "a" * (MAX_TEXT - 10)
    request = replace(question(), system=system, refusal=Refusal.FORM)
    assert prepare(request).system == system


def test_a_reason_above_the_token_limit_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def limited(provider: LiveProvider, request: Request) -> int:
        if request.refusal is not None:
            raise LimitReached(Limit.MINUTE_TOKENS)
        return tokens_needed(provider, request)

    monkeypatch.setattr(ai_failover, "tokens_needed", limited)
    world = World(gemini=[WRONG[Refusal.FORM], GOOD["gemini"]])
    assert isinstance(world.job().ask(question()), Reply)
    first, second = bodies(world, "gemini")
    assert first == second


# Speed


def test_long_runs_of_backslashes_are_read_only_once() -> None:
    texts = [
        "api_key=[a,\n" * 100 + "\\" * 18_000,
        "api_key=[a,\n" * 1_000 + "\\" * 200_000,
        ("api_key=[" + "\\" * 500 + "\n") * 400,
        # Many closed lists in one very long line.
        ("Unexpected token: (a) " * 12_000)[: MAX_TEXT - 100],
        ("Unexpected token: ()[]()[] " * 10_000)[: MAX_TEXT - 100],
        ("Unexpected token: " + "()" * 40 + " ") * 2_600,
    ]
    before = time.perf_counter()
    for text in texts:
        assert HIDDEN_TEXT in cleaned(text)
    # Together about 4 seconds. Before, the first one alone took 7.
    assert time.perf_counter() - before < 20


# What the shared rules hide step by step

# After `token:Authorization:Bearer` is hidden, the next rule finds the second header.
STEPS = [
    f"token:Authorization:Bearer Authorization:Bearer\n{VALUE}",
    f"passwd=Authorization:Bearer Authorization: Bearer ]{VALUE}",
    f"secret: authorization:basic Authorization: Basic {VALUE}",
]


@pytest.mark.parametrize("text", STEPS)
def test_what_comes_to_light_step_by_step_is_hidden(text: str) -> None:
    assert VALUE not in redact_credentials(text)
    for shown in (cleaned(text), reply_text(text), cleaned(f"a {text} b\nkept")):
        assert VALUE not in shown
    assert cleaned(f"before\n{text}\nkept").startswith("before\n[redacted]")
    assert cleaned(f"before\n{text}\nkept").endswith("\nkept")
    # In a tool call, and split over several pieces.
    assert refused(raw(RawCall("look_up", {"name": text}))).refusal
    for cut in range(1, len(text)):
        shown = "".join(contents(prepare(results_request(text[:cut], text[cut:]))))
        assert VALUE not in shown
        assert shown.count(HIDDEN_TEXT) == 2 or cut > text.index(VALUE)


def test_the_steps_never_show_more_than_the_rules_alone() -> None:
    # The rules alone leave something suspicious here, so the whole text stays hidden.
    text = "kept token:Authorization:Bearer Authorization:Bearer \\u003d kept"
    assert cleaned(text) == HIDDEN_TEXT


def test_the_places_of_the_steps_are_exact() -> None:
    around = "\u4e01\u4e02\u4e03"
    for text in STEPS:
        shown = _clean(f"{around}\n{text}\n{around} kept\n{around}")
        assert shown.startswith(f"{around}\n[redacted]")
        assert shown.endswith(f"[redacted]\n{around} kept\n{around}")
    assert stepwise_spans(STEPS[0]) == [(0, 26), (27, len(STEPS[0]))]
    # A later rule finds something between two places of an earlier one.
    between = "token=a, Authorization: Basic x1, token=b"
    assert stepwise_spans(between) == [(0, 7), (9, 32), (34, 41)]
    assert stepwise_spans("see +1https://user:pw@host") == [(6, 22)]


@pytest.mark.parametrize("text", STEPS)
def test_the_steps_are_added_to_the_other_places(text: str) -> None:
    shown = cleaned(f"dbpassword={VALUE}x\nkept\n{text}\n--api-key {VALUE}y\nkept")
    assert VALUE not in shown
    assert shown.startswith("db[redacted]\nkept\n[redacted]")
    assert shown.endswith("\n[redacted]\nkept")


def test_more_behind_escapes_still_hides_the_whole_text() -> None:
    for text in (
        "kept token:Authorization:Bearer \\ntoken:a",
        'kept "token\\":o',
        f"kept\ndbpasswd=丆{'AKIA' + 'A1B2C3D4' * 2}",
    ):
        assert "kept" in redact_credentials(text)
        assert _clean(text) == cleaned(text) == HIDDEN_TEXT, text


@pytest.mark.parametrize(
    "pieces",
    [
        ["use api_k", f"ey={VALUE}"],
        ["see --pass", f"word {VALUE}"],
        ["my dbpass", "word", f"={VALUE}"],
        ["api_key=", VALUE],
    ],
)
def test_a_key_split_over_two_texts_hides_both(pieces: list[str]) -> None:
    # Only the rules for AI text see these, not the shared ones.
    assert _clean_parts(pieces) == [HIDDEN_TEXT] * len(pieces)


def test_a_split_that_only_the_shared_rules_see_hides_all_pieces() -> None:
    # They do not know `dbpassword=`, so for them the pieces differ from the whole.
    assert _clean_parts(["db", f"password={VALUE}"]) == [HIDDEN_TEXT] * 2


STEP_PARTS = [
    *("token:", "password=", "passwd =", "secret: ", '"token": "', "api_key="),
    *("Authorization:Bearer ", "authorization: basic ", "Authorization: Bearer\n"),
    *("token:Authorization:Bearer ", "passwd=authorization:basic "),
    *("Bearer ", "https://user:", "@host/", "://", "[redacted]", "ERROR: failed"),
    *(" ", " ", "\n", "\r\n", '"', "'", ",", ";", "]", "}", "(", "\\", '\\"', "=", ":"),
]


def signed_text(source: random.Random) -> str:
    """Rule words with signs between them. Every sign is there only once."""
    signs = iter(range(0x4E00, 0x9FFF))
    pieces = []
    for _ in range(source.randrange(3, 16)):
        pieces.append(source.choice(STEP_PARTS))
        if source.random() < 0.6:
            size = source.randrange(1, 5)
            pieces.append("".join(chr(next(signs)) for _ in range(size)))
    return "".join(pieces)


def signs_in(text: str) -> set[str]:
    return {sign for sign in text if "\u4e00" <= sign <= "\u9fff"}


def test_nothing_that_the_shared_rules_hide_is_visible() -> None:
    source = random.Random(23)
    steps = 0
    for _ in range(6_000):
        text = signed_text(source)
        shared = redact_credentials(text)
        gone = signs_in(text) - signs_in(shared)
        assert not gone & signs_in(_clean(text)), text
        cut = source.randrange(len(text) + 1)
        both = _clean_parts([text[:cut], text[cut:]])
        assert not gone & signs_in("".join(both)), (text, cut)
        pieces = "".join(map(redact_credentials, (text[:cut], text[cut:])))
        if shared != pieces:
            assert not signs_in("".join(both)), (text, cut)
        if shared != text:
            with pytest.raises(PossibleKey):
                _check_arguments({"name": text})
        plain = set[str]()
        for rule in (*SECRETS, *SIGNATURES):
            for match in rule.finditer(text):
                plain |= signs_in(match[0])
        steps += bool(gone - plain)
    # Texts where a rule finds more only after another one.
    assert steps > 20


HOSTILE = r"""
import sys, time
from reproproof.ai_hiding import ALL_RULES
from reproproof.ai_provider import MAX_TEXT, _clean, _clean_parts
kind, number = sys.argv[1], int(sys.argv[2])
parts = ["a", "1", "-", "_", " ", ":", "=", "\\", '"', "a-", "a_", "1.", "a+.-", "x://",
    "://a:", "^~ v", "password", "password ", "password=", 'password="\\', "api_key",
    "api_key=1.", "api_key={ ", "token ", "dbpassword=", "--password ", "--a-", "--",
    '--token" , ', "authorization", "authorization: ", "authorization: digest ",
    '[]', '(', 'api_key=[ ', 'api_key=["', "api_key=[[]", "api_key=[] ", 'api_key={version="7",',
    "api_key=(\n", "--password-", "authorization: basic ", "bearer ", "bearer a", "-----BEGIN ", "-----BEGIN A ",
    "-----BEGIN PRIVATE KEY-----", "-----BEGIN PGP PRIVATE KEY BLOCK-----", "sk-",
    "sk-1a", "sk-a_", "sk-ant-", "sk-or-v1-", "gho_a", "ghp_a", "AKIAA", "ASIAA",
    "AIzaa", "pypi-AgE", "npm_a", "hf_a", "glpat-", "xoxb-", "gsk_a", "github_pat_"]
slowest = 0
if kind == "whole":
    parts = parts[number::8]
for part in parts:
    for start in ("", 'api_key="', "api_key="):
        for end in ("", "!"):
            text = (start + part * MAX_TEXT)[: MAX_TEXT - 1] + end
            before = time.perf_counter()
            if kind == "rule":
                ALL_RULES[number].sub("", text)
            elif not start and end == "!":
                _clean(text)
                size = MAX_TEXT // 32
                _clean_parts([text[i : i + size] for i in range(0, MAX_TEXT, size)])
            slowest = max(slowest, time.perf_counter() - before)
print(slowest)
"""


@pytest.mark.parametrize(
    ("kind", "number"),
    [("rule", n) for n in range(len(ALL_RULES))] + [("whole", n) for n in range(8)],
)
def test_hostile_text_is_searched_quickly(kind: str, number: int) -> None:
    """Every rule on its own, today's shared rules too, and then the whole cleaning."""
    try:
        done = subprocess.run(
            [sys.executable, "-c", HOSTILE, kind, str(number)],
            check=True,
            capture_output=True,
            text=True,
            timeout=50,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("A rule is far too slow on hostile text")
    # Normally under 0.1 seconds for a rule and 2 for the whole. Quadratic: minutes.
    assert float(done.stdout) < (3 if kind == "rule" else 15)


@pytest.mark.parametrize(
    "piece", ["-", "a", "\\", "--a-b", "api_key=[ ", "1.2", "token"]
)
def test_very_many_pieces_are_searched_quickly(piece: str) -> None:
    pieces = [piece] * 32_768
    start = time.perf_counter()
    _clean_parts(pieces)
    # About one second on the development machine. The slow form needed minutes.
    assert time.perf_counter() - start < 20
