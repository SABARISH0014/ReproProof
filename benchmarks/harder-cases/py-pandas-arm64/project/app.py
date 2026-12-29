"""Add up amounts for each name."""

import json
import sys

import pandas as pd


def totals(rows: list[dict[str, object]]) -> dict[str, int]:
    table = pd.DataFrame(rows)
    return table.groupby("name")["amount"].sum().to_dict()


if __name__ == "__main__":
    print(json.dumps(totals(**json.load(sys.stdin))))
