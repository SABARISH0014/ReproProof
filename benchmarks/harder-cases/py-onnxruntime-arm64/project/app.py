"""Run the stored model, which doubles its input."""

import json
import sys

import numpy as np
import onnxruntime


def predict(values: list[float]) -> list[float]:
    session = onnxruntime.InferenceSession(
        "model.onnx", providers=["CPUExecutionProvider"]
    )
    (result,) = session.run(None, {"x": np.array(values, dtype="float32")})
    return result.tolist()


if __name__ == "__main__":
    print(json.dumps(predict(**json.load(sys.stdin))))
