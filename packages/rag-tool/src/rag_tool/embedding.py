"""Local ONNX MiniLM encoder. Tokenization, inference and pooling use the same model files."""

import hashlib
import os
from functools import lru_cache
from pathlib import Path

import numpy as np
from tokenizers import Tokenizer

# Bump when window boundaries, inference or pooling change the stored vector.
_VECTOR_PROFILE = "paragraph-windows-128-mean-l2-v1"


def local_dir(setting: str) -> Path:
    value = os.environ.get(setting)
    if not value or not Path(value).is_dir():
        raise ValueError(f"{setting} 必须指向本地模型目录（model.onnx、tokenizer.json）。")
    return Path(value).resolve()


class LocalModel:
    def __init__(self, path: Path):
        # ORT initializes its telemetry provider at native module import.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        import onnxruntime as ort

        ort.disable_telemetry_events()
        tokenizer = path / "tokenizer.json"
        weights = path / "model.onnx"
        digests = [_VECTOR_PROFILE]
        for file in (tokenizer, weights):
            with file.open("rb") as stream:
                digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
        self.identity = hashlib.sha256(":".join(digests).encode()).hexdigest()
        self.tokenizer = Tokenizer.from_file(str(tokenizer))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(weights), opts, providers=["CPUExecutionProvider"])

    def infer(self, text: str, pair: str | None = None, *, limit: int) -> np.ndarray:
        encoded = self.tokenizer.encode(text, pair)
        if len(encoded.ids) > limit:
            raise ValueError("输入超过本地模型 token 预算。")
        fields = {
            "input_ids": encoded.ids,
            "attention_mask": encoded.attention_mask,
            "token_type_ids": encoded.type_ids,
        }
        inputs = {
            node.name: np.asarray([fields[node.name]], dtype=np.int64)
            for node in self.session.get_inputs()
        }
        return self.session.run(None, inputs)[0][0]

    def spans(self, text: str):
        from .documents import paragraphs

        # Keep paragraph boundaries even under the token budget: a long passage may
        # split inside a paragraph, but two adjacent facts never share one vector.
        for block_start, block_stop in paragraphs(text):
            if not text[block_start:block_stop].strip():
                continue
            start = block_start
            while start < block_stop:
                remaining = text[start:block_stop]
                encoded = self.tokenizer.encode(remaining)
                if len(encoded.ids) <= 128:
                    yield start, block_stop, remaining
                    start = block_stop
                    break
                # Account for both special tokens. Re-tokenize cut prefixes, since
                # SentencePiece can segment a word differently at the new boundary.
                end = max(1, encoded.offsets[126][1])
                part = remaining[:end]
                while len(self.tokenizer.encode(part).ids) > 128:
                    part = part[:-1]
                if start + len(part) < block_stop:
                    for separator in ("\n", "。", "！", "？", "；", ". ", " "):
                        boundary = part.rfind(separator)
                        if boundary >= len(part) // 3:
                            part = part[: boundary + len(separator)]
                            break
                if not part or len(self.tokenizer.encode(part).ids) > 128:
                    raise ValueError("无法在 token 预算内保存原文边界。")
                stop = start + len(part)
                yield start, stop, part
                start = stop

    def vector(self, text: str) -> list[float]:
        # Legacy StudyRoute passages can exceed the encoder window. Pool their windows
        # under the original passage ID so that a hit still opens that exact passage.
        embeddings = []
        for _, _, part in self.spans(text):
            tokens = self.infer(part, limit=128)
            if tokens.ndim != 2:
                raise ValueError("Embedding ONNX 模型必须输出逐 token 隐状态。")
            embeddings.append(tokens.mean(axis=0))
        if not embeddings:
            raise ValueError("不能为无内容的片段生成向量。")
        vector = np.mean(embeddings, axis=0)
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm == 0:
            raise ValueError("Embedding 返回了无效向量。")
        return (vector / norm).tolist()


@lru_cache(maxsize=2)
def load_model(path: Path) -> LocalModel:
    return LocalModel(path)
