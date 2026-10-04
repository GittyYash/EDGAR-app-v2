"""A torch-free BERT encoder in numpy, for embedding queries when torch can't load.

Windows Smart App Control can block torch's DLLs ("An Application Control policy has blocked this
file"). This runs the same model (BAAI/bge-small-en-v1.5, already in the Hugging Face cache) with the
same weights, tokenizer, CLS pooling and normalization as sentence-transformers, so its vectors match
the index built with sentence-transformers (on Colab or locally) up to float rounding.
Plain numpy is fast enough for queries (a few milliseconds each); bulk document embedding should
still use Colab.
"""

import json
import struct
from pathlib import Path

import numpy as np
from tokenizers import Tokenizer

DTYPES = {"F32": np.float32, "F16": np.float16, "I64": np.int64}


def model_folder(model_name):
    """The cached snapshot folder of a Hugging Face model (no download)."""
    from huggingface_hub import snapshot_download
    return Path(snapshot_download(model_name, local_files_only=True))


def load_safetensors(path):
    """{name: array} from a .safetensors file (8-byte header length, JSON header, raw tensor bytes)."""
    with open(path, "rb") as f:
        header_size = struct.unpack("<Q", f.read(8))[0]
        header = json.loads(f.read(header_size))
        data = f.read()
    tensors = {}
    for name, info in header.items():
        if name == "__metadata__":
            continue
        start, end = info["data_offsets"]
        array = np.frombuffer(data[start:end], dtype=DTYPES[info["dtype"]]).reshape(info["shape"])
        if array.dtype != np.int64:
            # float64 throughout: numpy's matmul is ~50x slower when float32 and float64 operands mix.
            array = array.astype(np.float64)
        # Dense weights are stored transposed (in x out) so each layer is a plain x @ W.
        tensors[name] = np.ascontiguousarray(array.T if name.endswith("dense.weight") or
                                             name.endswith(("query.weight", "key.weight", "value.weight")) else array)
    return tensors


def erf(x):
    """Error function (Abramowitz & Stegun 7.1.26, max error 1.5e-7), for exact-form GELU."""
    sign = np.sign(x)
    x = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * x)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * np.exp(-x * x)
    return sign * y


def layer_norm(x, weight, bias, eps):
    mean = x.mean(-1, keepdims=True)
    var = ((x - mean) ** 2).mean(-1, keepdims=True)
    return (x - mean) / np.sqrt(var + eps) * weight + bias


class NumpyBert:
    def __init__(self, model_name, max_length=512):
        folder = model_folder(model_name)
        config = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        self.heads = config["num_attention_heads"]
        self.layers = config["num_hidden_layers"]
        self.eps = config["layer_norm_eps"]
        self.w = load_safetensors(folder / "model.safetensors")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length)
        self.tokenizer.no_padding()

    def encode_one(self, text):
        """Normalized CLS embedding of one text."""
        w = self.w
        ids = np.array(self.tokenizer.encode(text).ids)
        x = (w["embeddings.word_embeddings.weight"][ids]
             + w["embeddings.position_embeddings.weight"][: len(ids)]
             + w["embeddings.token_type_embeddings.weight"][0])
        x = layer_norm(x, w["embeddings.LayerNorm.weight"], w["embeddings.LayerNorm.bias"], self.eps)
        size = x.shape[1] // self.heads
        for i in range(self.layers):
            p = f"encoder.layer.{i}."
            def dense(h, name):
                return h @ w[p + name + ".weight"] + w[p + name + ".bias"]
            q, k, v = (dense(x, f"attention.self.{n}").reshape(len(ids), self.heads, size).transpose(1, 0, 2)
                       for n in ("query", "key", "value"))
            scores = q @ k.transpose(0, 2, 1) / np.sqrt(size)
            scores = np.exp(scores - scores.max(-1, keepdims=True))
            attention = (scores / scores.sum(-1, keepdims=True)) @ v
            attention = attention.transpose(1, 0, 2).reshape(len(ids), -1)
            x = layer_norm(dense(attention, "attention.output.dense") + x,
                           w[p + "attention.output.LayerNorm.weight"], w[p + "attention.output.LayerNorm.bias"], self.eps)
            hidden = dense(x, "intermediate.dense")
            hidden = 0.5 * hidden * (1.0 + erf(hidden / np.sqrt(2.0)))      # GELU (exact form)
            x = layer_norm(dense(hidden, "output.dense") + x,
                           w[p + "output.LayerNorm.weight"], w[p + "output.LayerNorm.bias"], self.eps)
        cls = x[0]
        return cls / np.linalg.norm(cls)

    def encode(self, texts, normalize_embeddings=True, **_):
        """Same call shape as SentenceTransformer.encode (vectors are always normalized).
        BLAS runs single-threaded here: for these small matrices, waking OpenBLAS threads costs far
        more than the math (measured: ~2 s per query multi-threaded vs ~30 ms single-threaded)."""
        from threadpoolctl import threadpool_limits
        with threadpool_limits(limits=1, user_api="blas"):
            if isinstance(texts, str):
                return self.encode_one(texts)
            return np.stack([self.encode_one(t) for t in texts])
