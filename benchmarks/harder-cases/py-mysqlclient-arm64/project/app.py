"""Escape text for a MySQL statement."""

import json
import sys

import MySQLdb


def escape(text: str) -> str:
    return MySQLdb.escape_string(text.encode()).decode()


if __name__ == "__main__":
    print(json.dumps(escape(**json.load(sys.stdin))))
