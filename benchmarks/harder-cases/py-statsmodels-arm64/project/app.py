"""Fit a straight line to measured points."""

import json
import sys

import numpy as np
import statsmodels.api as sm


def fit_line(x: list[float], y: list[float]) -> list[float]:
    """Return the start value and the slope."""
    result = sm.OLS(np.array(y), sm.add_constant(np.array(x))).fit()
    return [round(float(value), 6) + 0.0 for value in result.params]


if __name__ == "__main__":
    print(json.dumps(fit_line(**json.load(sys.stdin))))
