"""multilingual-e5-small on ONNX Runtime, quantised to 8 bits. One text at a time, on one thread."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import urllib.request
from pathlib import Path
from typing import Literal

import numpy as np

logger = logging.getLogger(__name__)

NAME = "multilingual-e5-small"
#: XLM-RoBERTa's ids around the tokenizer's own, which are shifted by one.
_BOS, _EOS, _UNK = 0, 2, 3
MAX_TOKENS = 512

_HUB = "https://huggingface.co"
#: File -> (pinned URL, sha256). The model is MIT licensed.
FILES = {
    "model_quantized.onnx": (
        f"{_HUB}/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78"
        "/onnx/model_quantized.onnx",
        "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
    ),
    "sentencepiece.bpe.model": (
        f"{_HUB}/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3"
        "/sentencepiece.bpe.model",
        "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865",
    ),
}


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def ensure_files(directory: Path) -> None:
    """Download what is missing, 123 MB in all. A file that is not the pinned one is replaced."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, (url, wanted) in FILES.items():
        path = directory / name
        if path.exists() and _digest(path) == wanted:
            continue
        logger.info("downloading %s", name)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as part:
            try:
                with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 - pinned above
                    while block := response.read(1 << 20):
                        part.write(block)
                part.close()
                if _digest(Path(part.name)) != wanted:
                    raise RuntimeError(f"{name} is not the file that was pinned")
                os.replace(part.name, path)
            finally:
                Path(part.name).unlink(missing_ok=True)


class Model:
    def __init__(self, directory: Path) -> None:
        import onnxruntime
        import sentencepiece

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = int(os.environ.get("ORT_NUM_THREADS") or 1)
        options.inter_op_num_threads = 1
        self._tokens = sentencepiece.SentencePieceProcessor(model_file=str(directory / "sentencepiece.bpe.model"))
        self._session = onnxruntime.InferenceSession(
            str(directory / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
        )

    def embed(self, text: str, kind: Literal["query", "passage"]) -> list[float]:
        pieces = self._tokens.encode(f"{kind}: {text}")[: MAX_TOKENS - 2]
        ids = np.array([[_BOS, *(p + 1 if p else _UNK for p in pieces), _EOS]], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": np.ones_like(ids), "token_type_ids": np.zeros_like(ids)}
        hidden = self._session.run(None, feed)[0][0]
        vector = hidden.mean(axis=0)
        return (vector / np.linalg.norm(vector)).tolist()
