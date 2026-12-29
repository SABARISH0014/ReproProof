from app import totals


def test_works_out_every_line() -> None:
    assert totals([2.0, 0.5], [3.0, 4.0], 1.0) == [7.0, 3.0]
