from __future__ import annotations

# Chunking layer for CodeLens' semantic code search.
#
# Scope boundary: the analyzer *produces* embeddable chunks and stops there. Embedding
# providers (hash / Ollama / Gemini) and the Qdrant collection live in the backend, so
# nothing here imports an embedding model, a vector client or `app.*`.
#
#     from codelens_analyzer.embeddings import chunk_symbols
#
#     chunks = chunk_symbols(analysis.files, lambda path: (root / path).read_text("utf-8"))
#     for chunk in chunks:
#         store.upsert(chunk.id, embed(chunk.embedding_text), chunk.to_dict())
from .chunking import (
    CHARS_PER_TOKEN,
    CONTAINER_SYMBOL_TYPES,
    DEFAULT_MAX_CHARS,
    DEFAULT_SYMBOL_TYPES,
    CodeChunk,
    chunk_file,
    chunk_id,
    chunk_symbols,
    estimate_tokens,
)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "CHARS_PER_TOKEN",
    "CONTAINER_SYMBOL_TYPES",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_SYMBOL_TYPES",
    "CodeChunk",
    "chunk_file",
    "chunk_id",
    "chunk_symbols",
    "estimate_tokens",
]
