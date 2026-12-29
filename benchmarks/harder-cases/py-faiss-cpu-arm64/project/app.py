"""Find the stored points that are nearest to a query."""

import json
import sys

import faiss
import numpy as np


def nearest(points: list[list[float]], query: list[float], count: int) -> list[int]:
    index = faiss.IndexFlatL2(len(query))
    index.add(np.array(points, dtype="float32"))
    _, found = index.search(np.array([query], dtype="float32"), count)
    return found[0].tolist()


if __name__ == "__main__":
    print(json.dumps(nearest(**json.load(sys.stdin))))
