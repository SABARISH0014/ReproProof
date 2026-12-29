"""Split a number into its low and high halves."""

import json
import sys

import win32api


def split(value: int) -> list[int]:
    return [win32api.LOWORD(value), win32api.HIWORD(value)]


if __name__ == "__main__":
    print(json.dumps(split(**json.load(sys.stdin))))
