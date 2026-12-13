from collections import Counter
import hashlib
import math
import re

from .invoices import concepts


DIMENSIONS = 384
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "that", "the", "this", "to", "with",
}


def vector_text(text):
    """Encode invoice terminology in a stable, credential-free vector."""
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
    return "[" + ",".join(f"{value:.6g}" for value in dimensions) + "]"
