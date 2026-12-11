"""Round-trip a dictionary using the project's pinned dependency."""

import orjson


def main() -> None:
    original = {"answer": 42}
    decoded = orjson.loads(orjson.dumps(original))
    if decoded != original:
        raise ValueError("Dictionary changed in the round trip.")
    print(orjson.dumps(decoded).decode())


if __name__ == "__main__":
    main()
