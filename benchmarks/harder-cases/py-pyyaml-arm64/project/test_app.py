from app import set_value


def test_changes_one_value() -> None:
    assert set_value("name: demo\nports: [80]\n", "name", "shop") == (
        "name: shop\nports:\n- 80\n"
    )
