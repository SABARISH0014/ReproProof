from app import totals


def test_adds_up_each_name() -> None:
    rows = [
        {"name": "tea", "amount": 2},
        {"name": "milk", "amount": 5},
        {"name": "tea", "amount": 4},
    ]
    assert totals(rows) == {"milk": 5, "tea": 6}
