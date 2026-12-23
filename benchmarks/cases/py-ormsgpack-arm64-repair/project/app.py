"""Round-trip a dictionary using the project's pinned dependency."""

import ormsgpack


def main() -> None:
    original = {"answer": 42}
    decoded = ormsgpack.unpackb(ormsgpack.packb(original))
    if decoded != original:
        raise ValueError("Dictionary changed in the round trip.")
    print('{"answer":42}')


if __name__ == "__main__":
    main()
