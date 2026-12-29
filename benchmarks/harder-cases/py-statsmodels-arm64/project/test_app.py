from app import fit_line


def test_finds_start_and_slope() -> None:
    assert fit_line([0.0, 1.0, 2.0, 3.0], [1.0, 3.0, 5.0, 7.0]) == [1.0, 2.0]
