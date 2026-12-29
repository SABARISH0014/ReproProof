from app import shrink


def test_keeps_the_color() -> None:
    assert shrink([40, 20], [10, 200, 30], 2) == [[20, 10], [10, 200, 30]]
