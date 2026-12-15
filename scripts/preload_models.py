"""Pre-downloads the FastEmbed ONNX model into the project-local cache during Render build."""
import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from backend.embeddings import get_fastembed_cache_dir, get_shared_text_embedding


def main() -> None:
    cache_dir = get_fastembed_cache_dir()
    print(f"[preload_models] Preloading FastEmbed model into: {cache_dir}")
    get_shared_text_embedding("BAAI/bge-small-en-v1.5")
    print("[preload_models] FastEmbed model ready.")


if __name__ == "__main__":
    main()
