from app import escape


def test_escapes_a_quote() -> None:
    assert escape("it's") == "it\\'s"
