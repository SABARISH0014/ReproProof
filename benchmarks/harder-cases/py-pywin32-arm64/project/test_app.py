from app import split


def test_splits_a_number() -> None:
    assert split(0x00020001) == [1, 2]
