"""Text embeddings for semantic search.

Three interchangeable backends produce 384-dimensional vectors so the pgvector
column and HNSW index stay the same whichever one a deployment uses:

* ``local`` (default): a sentence-embedding model run on CPU through fastembed
  (ONNX Runtime). The default model is BAAI/bge-small-en-v1.5.
* ``api``: any OpenAI-compatible ``/embeddings`` endpoint, asked for 384
  dimensions (for example text-embedding-3-small).
* ``hash``: a deterministic hashed bag-of-words vector. It needs no model and is
  meant for offline tests only; it does not capture meaning.

Every stored vector records the model that produced it. When the configured
model changes, workers re-embed stale rows in the background.
"""
from collections import Counter
import hashlib
import json
import math
import os
import re
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .invoices import concepts


DIMENSIONS = 384
DEFAULT_LOCAL_MODEL = "BAAI/bge-small-en-v1.5"
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "that", "the", "this", "to", "with",
}
# Cosine distance above which a semantic match is treated as unrelated, and how far
# behind the best match a result may be. Calibrated on invoice passages; see docs/evaluation.md.
MAX_DISTANCE = {"local": 0.45, "api": 0.65, "hash": 0.76}
MARGIN = {"local": 0.06, "api": 0.08, "hash": None}
_model = None
_model_lock = Lock()


class EmbeddingUnavailable(RuntimeError):
    pass


def backend():
    value = os.getenv("DOCULENS_EMBEDDINGS", "local").strip().lower()
    if value not in MAX_DISTANCE:
        raise EmbeddingUnavailable("DOCULENS_EMBEDDINGS must be local, api or hash")
    return value


def model_name():
    kind = backend()
    if kind == "hash":
        return "hash-v1"
    if kind == "api":
        name = os.getenv("DOCULENS_EMBEDDING_MODEL", "").strip()
        if not name:
            raise EmbeddingUnavailable("Set DOCULENS_EMBEDDING_MODEL for API embeddings")
        return name
    return os.getenv("DOCULENS_EMBEDDING_MODEL", "").strip() or DEFAULT_LOCAL_MODEL


def model_id():
    """Identifier stored with each vector; vectors from different models never mix."""
    return f"{backend()}:{model_name()}"


def max_distance():
    configured = os.getenv("DOCULENS_SEMANTIC_MAX_DISTANCE")
    return float(configured) if configured else MAX_DISTANCE[backend()]


def margin():
    configured = os.getenv("DOCULENS_SEMANTIC_MARGIN")
    return float(configured) if configured else MARGIN[backend()]


def describe():
    try:
        return {"backend": backend(), "model": model_name()}
    except EmbeddingUnavailable as exc:
        return {"backend": "unavailable", "model": str(exc)}


def _format(values):
    if len(values) != DIMENSIONS:
        raise EmbeddingUnavailable(f"Embedding model returned {len(values)} dimensions, expected {DIMENSIONS}")
    return "[" + ",".join(f"{float(value):.6g}" for value in values) + "]"


def hash_vector(text):
    """Deterministic keyword vector used by the offline test backend."""
    tokens = re.findall(r"[^\W_]+", text.casefold())
    words = Counter(token for token in tokens if len(token) > 1 and token not in STOP_WORDS)
    dimensions = [0.0] * DIMENSIONS

    def put(feature, weight):
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        slot = int.from_bytes(digest[1:], "little") % DIMENSIONS
        dimensions[slot] += weight if digest[0] & 1 else -weight

    for token, count in words.items():
        put("word:" + token, 1.0 + math.log(count))
    for concept in concepts(text).split():
        put("concept:" + concept, 4.0)
    return _format(dimensions)


def _local_model():
    global _model
    with _model_lock:
        if _model is None:
            try:
                from fastembed import TextEmbedding
            except ImportError as exc:
                raise EmbeddingUnavailable("Install fastembed for local semantic search") from exc
            threads = int(os.getenv("DOCULENS_EMBEDDING_THREADS", "1"))
            try:
                _model = TextEmbedding(model_name(), threads=threads,
                                       cache_dir=os.getenv("FASTEMBED_CACHE_PATH") or None)
            except Exception as exc:  # Model download or ONNX initialisation.
                raise EmbeddingUnavailable(f"Could not load embedding model {model_name()}") from exc
        return _model


def _api_embed(texts):
    base = (os.getenv("DOCULENS_EMBEDDING_BASE_URL") or os.getenv("DOCULENS_LLM_BASE_URL")
            or "https://api.openai.com/v1").rstrip("/")
    key = os.getenv("DOCULENS_EMBEDDING_KEY") or os.getenv("DOCULENS_LLM_KEY", "")
    body = json.dumps({"model": model_name(), "input": texts, "dimensions": DIMENSIONS}).encode()
    for attempt in range(3):
        request = Request(base + "/embeddings", data=body, headers={
            "Content-Type": "application/json", "User-Agent": "DocuLens/1.0", "Authorization": "Bearer " + key,
        })
        try:
            with urlopen(request, timeout=40) as response:
                payload = json.loads(response.read(50_000_000))
            rows = sorted(payload["data"], key=lambda row: row["index"])
            return [row["embedding"] for row in rows]
        except HTTPError as exc:
            if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise EmbeddingUnavailable(f"Embedding provider returned HTTP {exc.code}") from exc
        except (URLError, OSError, ValueError, KeyError, TypeError) as exc:
            if attempt == 2:
                raise EmbeddingUnavailable("Embedding provider is unavailable") from exc
        time.sleep(2 ** attempt)
    raise EmbeddingUnavailable("Embedding provider is unavailable")


def embed_passages(texts):
    texts = [text or " " for text in texts]
    kind = backend()
    if kind == "hash":
        return [hash_vector(text) for text in texts]
    if kind == "api":
        return [_format(vector) for vector in _api_embed(texts)]
    model = _local_model()
    return [_format(vector) for vector in model.passage_embed(texts, batch_size=32)]


def embed_query(text):
    kind = backend()
    if kind == "hash":
        return hash_vector(text)
    if kind == "api":
        return _format(_api_embed([text])[0])
    return _format(next(iter(_local_model().query_embed([text]))))


# Backwards-compatible name for the hash encoder.
vector_text = hash_vector
