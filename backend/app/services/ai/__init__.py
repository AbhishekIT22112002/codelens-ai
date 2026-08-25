"""The AI layer: swappable providers under a deterministic RAG pipeline.

CodeLens is deterministic-first (ADR-0008). Everything in this package sits *above* the
analyzer and *below* the orchestrator, and none of it is allowed to be the source of a
fact: the parser, the dependency graph, the static-analysis tools and git history produce
the evidence, and the model explains and prioritises it.

Provider layer (this brief)
    ``llm.py``           :class:`~app.services.ai.llm.LLMProvider` and its five
                         implementations, plus
                         :func:`~app.services.ai.llm.complete_json` — the one function
                         every structured caller uses.
    ``embeddings.py``    :class:`~app.services.ai.embeddings.Embedder` and its five
                         implementations, defaulting to a genuinely useful offline
                         hashing embedder.
    ``vector_store.py``  :class:`~app.services.ai.vector_store.QdrantStore`, where
                         tenant isolation is enforced in code (ADR-0014).
    ``prompts.py``       Every prompt string, and the deterministic evidence renderer.

Pipeline layer (sibling modules)
    ``chunking.py``, ``retrieval.py``, ``context.py``, ``findings.py``, ``summary.py``,
    ``filter.py``, ``assistant.py``.

Only the provider layer is re-exported here. Import pipeline modules from their own
module so that importing this package never constructs a client or loads a model.

With no credentials at all (``LLM_PROVIDER=mock``, ``EMBEDDING_PROVIDER=hash``, no
Qdrant) every name below still works: the mock derives findings from the evidence
bundle, the hashing embedder gives deterministic offline vectors, and vector search
returns an empty list so retrieval falls back to symbol search (build-contract §15).
"""

from __future__ import annotations

from app.services.ai.embeddings import (
    Embedder,
    GeminiEmbedder,
    HashingEmbedder,
    OllamaEmbedder,
    OpenAIEmbedder,
    SentenceTransformerEmbedder,
    get_embedder,
    tokenize_code,
)
from app.services.ai.llm import (
    AnthropicProvider,
    GeminiProvider,
    LLMMessage,
    LLMProvider,
    LLMResponse,
    MockLLMProvider,
    OllamaProvider,
    OpenAIProvider,
    complete_json,
    get_llm_provider,
)
from app.services.ai.prompts import (
    FEW_SHOT_FINDINGS,
    SYSTEM_CODE_ASSISTANT,
    SYSTEM_PR_REVIEWER,
    SYSTEM_SUMMARISER,
    build_findings_prompt,
    build_qa_prompt,
    build_summary_prompt,
    build_test_suggestion_prompt,
    render_evidence_block,
)
from app.services.ai.vector_store import QdrantStore, VectorHit, get_vector_store

__all__ = [
    "FEW_SHOT_FINDINGS",
    "SYSTEM_CODE_ASSISTANT",
    "SYSTEM_PR_REVIEWER",
    "SYSTEM_SUMMARISER",
    "AnthropicProvider",
    "Embedder",
    "GeminiEmbedder",
    "GeminiProvider",
    "HashingEmbedder",
    "LLMMessage",
    "LLMProvider",
    "LLMResponse",
    "MockLLMProvider",
    "OllamaEmbedder",
    "OllamaProvider",
    "OpenAIEmbedder",
    "OpenAIProvider",
    "QdrantStore",
    "SentenceTransformerEmbedder",
    "VectorHit",
    "build_findings_prompt",
    "build_qa_prompt",
    "build_summary_prompt",
    "build_test_suggestion_prompt",
    "complete_json",
    "get_embedder",
    "get_llm_provider",
    "get_vector_store",
    "render_evidence_block",
    "tokenize_code",
]
