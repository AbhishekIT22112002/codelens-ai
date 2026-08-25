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
    ``chunking.py``      Symbol-aware chunks for a version, embedded and upserted.
    ``retrieval.py``     :class:`~app.services.ai.retrieval.HybridRetriever` — symbol
                         search, vector search and graph expansion, fused by reciprocal
                         rank.
    ``context.py``       :class:`~app.services.ai.context.ContextBuilder`, where the
                         token budget decides what the model gets to see.
    ``findings.py``      The structured-findings call, and the validation that drops
                         everything the evidence does not support.
    ``summary.py``       The pull-request summary, with a deterministic fallback that
                         cannot fail.
    ``filter.py``        :class:`~app.services.ai.filter.FindingFilter` — ADR-0009's
                         publishing gate.
    ``assistant.py``     The repository Q&A entry point.

Both layers are re-exported here, and importing this package still constructs nothing:
every provider, client and model is built lazily by its factory on first use, so
``import app.services.ai`` opens no socket and loads no weights.

With no credentials at all (``LLM_PROVIDER=mock``, ``EMBEDDING_PROVIDER=hash``, no
Qdrant) every name below still works: the mock derives findings from the evidence
bundle, the hashing embedder gives deterministic offline vectors, and vector search
returns an empty list so retrieval falls back to symbol search (build-contract §15).
"""

from __future__ import annotations

from app.services.ai.assistant import answer_question, retrieval_only_answer
from app.services.ai.chunking import (
    ChunkIndexResult,
    SourceLookup,
    build_source_lookup,
    chunk_version,
    chunks_for_version,
    index_version_chunks,
    parsed_files_from_db,
)
from app.services.ai.context import ContextBuilder, PromptContext, truncate_middle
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
from app.services.ai.filter import (
    FilterResult,
    FindingFilter,
    canonical_dedupe_key,
    filter_to_changed_lines,
    merge_rule_and_llm_findings,
)
from app.services.ai.findings import (
    generate_findings,
    generate_suggested_tests,
    llm_findings_to_create,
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
from app.services.ai.retrieval import (
    HybridRetriever,
    QueryKind,
    RetrievedChunk,
    classify_query,
    extract_identifiers,
)
from app.services.ai.summary import deterministic_pr_summary, generate_pr_summary
from app.services.ai.vector_store import QdrantStore, VectorHit, get_vector_store

__all__ = [
    "FEW_SHOT_FINDINGS",
    "SYSTEM_CODE_ASSISTANT",
    "SYSTEM_PR_REVIEWER",
    "SYSTEM_SUMMARISER",
    "AnthropicProvider",
    "ChunkIndexResult",
    "ContextBuilder",
    "Embedder",
    "FilterResult",
    "FindingFilter",
    "GeminiEmbedder",
    "GeminiProvider",
    "HashingEmbedder",
    "HybridRetriever",
    "LLMMessage",
    "LLMProvider",
    "LLMResponse",
    "MockLLMProvider",
    "OllamaEmbedder",
    "OllamaProvider",
    "OpenAIEmbedder",
    "OpenAIProvider",
    "PromptContext",
    "QdrantStore",
    "QueryKind",
    "RetrievedChunk",
    "SentenceTransformerEmbedder",
    "SourceLookup",
    "VectorHit",
    "answer_question",
    "build_findings_prompt",
    "build_qa_prompt",
    "build_source_lookup",
    "build_summary_prompt",
    "build_test_suggestion_prompt",
    "canonical_dedupe_key",
    "chunk_version",
    "chunks_for_version",
    "classify_query",
    "complete_json",
    "deterministic_pr_summary",
    "extract_identifiers",
    "filter_to_changed_lines",
    "generate_findings",
    "generate_pr_summary",
    "generate_suggested_tests",
    "get_embedder",
    "get_llm_provider",
    "get_vector_store",
    "index_version_chunks",
    "llm_findings_to_create",
    "merge_rule_and_llm_findings",
    "parsed_files_from_db",
    "render_evidence_block",
    "retrieval_only_answer",
    "tokenize_code",
    "truncate_middle",
]
