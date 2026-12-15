import gc
import os
import threading
from typing import List, Optional
from langchain_core.embeddings import Embeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter

# Cap native ONNX/OpenMP thread pools before importing fastembed to keep memory low on 512MB instances
os.environ.setdefault("OMP_NUM_THREADS", os.getenv("FASTEMBED_THREADS", "1"))
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

from fastembed import TextEmbedding

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_FASTEMBED_CACHE = os.path.join(_BASE_DIR, "data", "models", "fastembed")


def get_fastembed_cache_dir() -> str:
    """Returns the local cache directory for FastEmbed models (persistent across Render build -> runtime)."""
    cache_dir = os.getenv("FASTEMBED_CACHE_PATH", "").strip() or DEFAULT_FASTEMBED_CACHE
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def get_embedding_batch_size() -> int:
    """Configurable embedding batch size (default 8 for low peak memory on 512MB instances)."""
    try:
        return max(1, int(os.getenv("EMBEDDING_BATCH_SIZE", "8")))
    except ValueError:
        return 8


def get_onnx_threads() -> int:
    """Configurable ONNX Runtime thread count (default 1 to minimize thread arena memory)."""
    try:
        return max(1, int(os.getenv("FASTEMBED_THREADS", "1")))
    except ValueError:
        return 1


_MODEL_LOCK = threading.Lock()
_SHARED_MODELS: dict[str, TextEmbedding] = {}


def get_shared_text_embedding(model_name: str = "BAAI/bge-small-en-v1.5") -> TextEmbedding:
    """Ensures only one TextEmbedding ONNX model instance is loaded per process."""
    with _MODEL_LOCK:
        if model_name not in _SHARED_MODELS:
            _SHARED_MODELS[model_name] = TextEmbedding(
                model_name=model_name,
                cache_dir=get_fastembed_cache_dir(),
                threads=get_onnx_threads(),
            )
        return _SHARED_MODELS[model_name]


def safe_str(val) -> str:
    """Safely normalizes any content, list of chunks, or dict structure into a clean string."""
    if isinstance(val, str):
        return val
    elif isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text", "") or item.get("content", "") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    elif isinstance(val, dict):
        return str(val.get("text", "") or val.get("content", "") or str(val))
    elif val is None:
        return ""
    return str(val)


class LocalFastEmbeddings(Embeddings):
    """Local, ultra-fast embedding model (BGE-small) running locally via ONNX with ZERO API quota limits."""

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5", batch_size: Optional[int] = None):
        self.model_name = model_name
        self.batch_size = batch_size
        self.model = get_shared_text_embedding(model_name)

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        """Embeds documents in small configurable batches to cap peak ONNX Runtime memory."""
        safe_texts = [safe_str(t) for t in texts]
        if not safe_texts:
            return []
        bs = self.batch_size if self.batch_size is not None else get_embedding_batch_size()
        vectors: List[List[float]] = []
        for i in range(0, len(safe_texts), bs):
            batch = safe_texts[i : i + bs]
            vectors.extend(e.tolist() for e in self.model.embed(batch, batch_size=bs))
        if len(safe_texts) > bs:
            gc.collect()
        return vectors

    def embed_query(self, text: str) -> List[float]:
        from backend.utils.cache import embedding_cache
        norm = safe_str(text)
        cached = embedding_cache.get(norm)
        if cached is not None:
            return cached
        vec = list(self.model.embed([norm], batch_size=1))[0].tolist()
        embedding_cache.set(norm, vec)
        return vec

embeddings = LocalFastEmbeddings()

splitter = RecursiveCharacterTextSplitter(
    chunk_size=750,
    chunk_overlap=90,
    separators=["\n\n", "\n", ". ", " ", ""]
)

