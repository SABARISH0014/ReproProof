"""Shrink a picture of one color."""

import json
import sys

from PIL import Image


def shrink(size: list[int], color: list[int], factor: int) -> list[list[int]]:
    """Return the new size and the color of the first pixel."""
    picture = Image.new("RGB", tuple(size), tuple(color))
    smaller = picture.resize(
        (size[0] // factor, size[1] // factor), resample=Image.ANTIALIAS
    )
    return [list(smaller.size), list(smaller.getpixel((0, 0)))]


if __name__ == "__main__":
    print(json.dumps(shrink(**json.load(sys.stdin))))
