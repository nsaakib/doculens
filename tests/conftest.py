import os
from pathlib import Path

# Fast, offline vectors by default; tests that check semantic quality opt into the real model.
os.environ.setdefault("DOCULENS_EMBEDDINGS", "hash")
os.environ.setdefault("FASTEMBED_CACHE_PATH", str(Path(__file__).resolve().parents[1] / ".models"))
