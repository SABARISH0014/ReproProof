from app import nearest


def test_returns_the_nearest_points_in_order() -> None:
    points = [[0.0, 0.0], [5.0, 5.0], [1.0, 0.0]]
    assert nearest(points, [0.9, 0.0], 2) == [2, 0]
