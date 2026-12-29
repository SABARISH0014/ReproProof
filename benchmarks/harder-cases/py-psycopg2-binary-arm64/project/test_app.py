from app import with_database


def test_changes_only_the_database() -> None:
    assert with_database("host=db.example user=reader dbname=old", "sales") == {
        "host": "db.example",
        "user": "reader",
        "dbname": "sales",
    }
