from app import predict


def test_doubles_every_value() -> None:
    assert predict([1.0, -2.5]) == [2.0, -5.0]
