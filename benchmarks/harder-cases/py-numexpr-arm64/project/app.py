"""Work out a price list with one expression."""

import json
import sys

import numexpr
import numpy as np


def totals(prices: list[float], counts: list[float], fee: float) -> list[float]:
    values = {"price": np.array(prices), "count": np.array(counts), "fee": fee}
    return numexpr.evaluate("price * count + fee", local_dict=values).tolist()


if __name__ == "__main__":
    print(json.dumps(totals(**json.load(sys.stdin))))
