"""Hybrid retrieval: lexical symbol search, vector search and graph expansion, fused.

Pure vector search is the wrong default for code. Ask "where is ``calculate_draft``" and
an embedding model happily returns ``compute_total``, ``estimate_price`` and
``draft_repository`` — all *semantically adjacent*, none of them the answer. The user
named an identifier, and an identifier has an exact answer that a ``LIKE`` query finds in
a millisecond (ADR-0010).

So this module runs three retrievers and fuses their rankings:

1. **Symbol search** (:meth:`app.repositories.symbol.SymbolRepo.search`) — exact, then
   prefix, then substring matches on ``name`` and ``qualified_name``. Highest precision
   for anything the user actually typed.
2. **Vector search** (:meth:`app.services.ai.vector_store.QdrantStore.search`) — the only
   retriever that answers a question phrased as prose ("how does billing round tax?").
   Returns ``[]`` when Qdrant is absent, and the pipeline simply continues.
3. **Graph expansion** — for the best symbol hits, one hop through the resolved
   dependency graph in both directions. This is the part no other code assistant has:
   the model gets to see how a symbol is *used*, not just how it is defined, which is the
   difference between "here is the function" and "here are the four call sites that
   assume its old contract".

Reciprocal rank fusion
----------------------
The three retrievers produce scores on incomparable scales — a rank position, a cosine
similarity in ``0..1``, and a hop count. Normalising them against each other requires
tuning constants that go stale the moment the embedding model changes. Reciprocal rank
fusion sidesteps that entirely by throwing the scores away and keeping only the
*ordering*::

    score(d) = Σ over strategies s that returned d:  weight[s] / (K + rank_s(d))

with ``K`` = :data:`RRF_K` (60, the constant from Cormack, Clarke & Buettcher 2009). The
large ``K`` flattens the head of each list, so a document ranked first by one retriever
does not automatically beat a document ranked second by two of them — agreement between
retrievers is what wins, which is exactly the property we want. Per-strategy weights
(:data:`STRATEGY_WEIGHTS`) then tilt the fusion according to what kind of question was
asked, because "where is X" and "how does the auth flow work" want opposite mixes.

Query classification is deliberately rule-based (:func:`classify_query`). Spending an LLM
call, and a second of latency, to decide how to weight a retrieval that is about to feed
another LLM call is a bad trade; the rules below get the five cases right often enough
that the fusion absorbs the mistakes.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Final
from uuid import UUID

from app.core.errors import PermissionDeniedError
from app.core.logging import get_logger
from app.models.enums import RelationshipType
from app.models.symbol import Symbol
from app.repositories.relationship import RelationshipRepo
from app.repositories.symbol import NODE_ID_SEPARATOR, SymbolRepo, symbol_node_id
from app.services.ai.embeddings import Embedder, get_embedder
from app.services.ai.vector_store import QdrantStore, VectorHit, get_vector_store

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.repository_version import RepositoryVersion

__all__ = [
    "GRAPH_EDGE_TYPES",
    "MAX_GRAPH_SEEDS",
    "MAX_PR_SEED_QUERIES",
    "MAX_SYMBOL_QUERIES",
    "RRF_K",
    "STRATEGY_WEIGHTS",
    "HybridRetriever",
    "QueryKind",
    "RetrievedChunk",
    "classify_query",
    "extract_identifiers",
]

logger = get_logger(__name__)

#: Reciprocal-rank-fusion constant. 60 is the value from the original TREC evaluation and
#: has held up well; raising it flattens the fusion further, lowering it lets a single
#: retriever's top hit dominate.
RRF_K: Final[int] = 60

#: Edge kinds that make the *source* node a user of the *target* node. Matches
#: ``app.services.risk.rules.CALLER_EDGE_TYPES`` — containment edges (``DEFINES``) are
#: excluded, because "the file that declares it" is not useful context.
GRAPH_EDGE_TYPES: Final[tuple[RelationshipType, ...]] = (
    RelationshipType.CALLS,
    RelationshipType.USES,
    RelationshipType.IMPORTS,
    RelationshipType.EXTENDS,
    RelationshipType.IMPLEMENTS,
    RelationshipType.TESTS,
)

#: Identifiers pulled out of one question and searched separately. Four covers
#: "how does X call Y" without turning one question into a dozen queries.
MAX_SYMBOL_QUERIES: Final[int] = 4

#: Symbols whose neighbourhood is expanded. The graph fans out fast; past a handful of
#: seeds the neighbours stop being about the question.
MAX_GRAPH_SEEDS: Final[int] = 8

#: Changed symbols used as vector-search seeds in :meth:`HybridRetriever.retrieve_for_pr`.
MAX_PR_SEED_QUERIES: Final[int] = 5

#: Neighbours kept per seed symbol, so one hub symbol with 300 callers cannot crowd out
#: every other seed's neighbourhood.
_MAX_NEIGHBOURS_PER_SEED: Final[int] = 6

#: Rows examined when resolving one changed-symbol name to a row. Exact matches rank
#: first, so a handful is always enough.
_SEED_MATCH_LIMIT: Final[int] = 5

#: Rows fetched per strategy before fusion. Fusion needs depth to work with; the caller's
#: ``k`` applies to the fused list, not to each retriever.
_STRATEGY_DEPTH_FACTOR: Final[int] = 3
_MIN_STRATEGY_DEPTH: Final[int] = 10
_MAX_STRATEGY_DEPTH: Final[int] = 60

#: Characters of a docstring kept in a synthesised symbol stub.
_MAX_STUB_DOC_CHARS: Final[int] = 400


# ================================================================ query classification ===


class QueryKind(str, Enum):
    """What a user's question is actually asking for.

    The value drives :data:`STRATEGY_WEIGHTS`, and nothing else — a misclassification
    changes the blend, never the correctness, of the result.
    """

    SYMBOL_LOOKUP = "symbol_lookup"
    ARCHITECTURE = "architecture"
    HOWTO = "howto"
    IMPACT = "impact"
    GENERAL = "general"


#: Per-kind strategy weights for the fusion. Read a row as "for this kind of question,
#: trust these retrievers in this proportion".
#:
#: * ``symbol_lookup`` leans on lexical search: the user typed the name.
#: * ``architecture`` and ``howto`` lean on vectors: the user described a behaviour.
#: * ``impact`` leans on the graph: the question *is* the graph.
STRATEGY_WEIGHTS: Final[Mapping[QueryKind, Mapping[str, float]]] = {
    QueryKind.SYMBOL_LOOKUP: {"symbol": 1.00, "vector": 0.35, "graph": 0.55},
    QueryKind.ARCHITECTURE: {"symbol": 0.35, "vector": 1.00, "graph": 0.75},
    QueryKind.HOWTO: {"symbol": 0.45, "vector": 1.00, "graph": 0.40},
    QueryKind.IMPACT: {"symbol": 0.80, "vector": 0.40, "graph": 1.00},
    QueryKind.GENERAL: {"symbol": 0.70, "vector": 0.90, "graph": 0.50},
}

#: Phrases that mean "what breaks if I touch this". Checked first: they usually also
#: contain an identifier, and the impact blend is the right answer when they do.
_IMPACT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bwho (?:calls|uses|depends)\b",
        r"\bwhat (?:calls|uses|breaks|depends|happens if)\b",
        r"\bblast radius\b",
        r"\bimpact(?:ed|s)?\b",
        r"\baffect(?:s|ed|ing)?\b",
        r"\bdependen(?:ts|cies|cy)\b",
        r"\bcallers?\b",
        r"\bcall sites?\b",
        r"\bsafe to (?:change|remove|delete|rename)\b",
        r"\bif i (?:change|remove|delete|rename)\b",
    )
)

#: Phrases that ask about shape rather than behaviour.
_ARCHITECTURE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(pattern)
    for pattern in (
        r"\barchitecture\b",
        r"\bstructure[ds]?\b",
        r"\boverview\b",
        r"\bhigh[- ]level\b",
        r"\bdesign(?:ed)?\b",
        r"\blayer(?:s|ing)?\b",
        r"\bmodules?\b",
        r"\bpackages?\b",
        r"\bcomponents?\b",
        r"\borganis|organiz",
        r"\bdata flow\b",
        r"\bhow (?:is|are|does) (?:the|this) \w+ (?:organised|organized|structured|laid out)\b",
    )
)

#: Phrases that ask for a recipe.
_HOWTO_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bhow (?:do|would|can|should) (?:i|we|you)\b",
        r"\bhow to\b",
        r"\bwhat'?s the (?:right|best) way\b",
        r"\bexamples?\b",
        r"\busage\b",
        r"\bwhere (?:do|should) i (?:add|put)\b",
    )
)

#: Phrases that ask for a location or a definition.
_LOOKUP_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bwhere (?:is|are|does|do)\b",
        r"\bfind\b",
        r"\blocate\b",
        r"\bdefin(?:ed|ition|itions)\b",
        r"\bimplement(?:ed|ation)\b",
        r"\bshow me\b",
        r"\bwhat (?:is|does) `?[\w./]+`?\b",
    )
)

#: Tokens that look like identifiers but never are.
_IDENTIFIER_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a", "about", "all", "an", "and", "any", "are", "be", "between", "but", "by",
        "call", "calls", "can", "class", "code", "day", "do", "does", "file", "files",
        "for", "from", "function", "get", "give", "how", "i", "if", "in", "is", "it",
        "its", "list", "me", "method", "module", "my", "of", "on", "or", "our", "please",
        "project", "repo", "repository", "show", "so", "tell", "test", "tests", "that",
        "the", "their", "then", "there", "these", "they", "this", "to", "us", "use",
        "used", "uses", "using", "we", "what", "when", "where", "which", "who", "why",
        "with", "would", "you", "your",
    }
)  # fmt: skip

#: Backticked spans — whatever a user quotes, they mean literally.
_BACKTICK_RE: Final[re.Pattern[str]] = re.compile(r"`([^`]{1,200})`")
#: A dotted / slashed identifier or path, optionally with trailing call parentheses.
_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[./][A-Za-z0-9_]+)*")
#: Internal capital letters, i.e. camelCase or PascalCase.
_CAMEL_RE: Final[re.Pattern[str]] = re.compile(r"[a-z][A-Z]|^[A-Z][a-z]+[A-Z]")


def classify_query(question: str) -> QueryKind:
    """Classify a question so the fusion knows which retriever to trust.

    Rule-based on purpose: an LLM round trip to pick weights for an LLM round trip is
    latency and spend for a decision the fusion is designed to be robust to.

    The order of the tests is the whole design. Impact questions are checked first
    because they almost always name a symbol too ("who calls ``compute_tax``"), and
    answering those with lexical search alone would return the definition and none of the
    call sites the user asked about. Architecture is checked before how-to because
    "how is this structured" is a shape question wearing a how-to's clothes.

    Args:
        question: The user's question, verbatim.

    Returns:
        The matching :class:`QueryKind`; :attr:`QueryKind.GENERAL` when nothing matches
        or the question is empty.
    """
    text = str(question or "").strip().lower()
    if not text:
        return QueryKind.GENERAL

    if any(pattern.search(text) for pattern in _IMPACT_PATTERNS):
        return QueryKind.IMPACT
    if any(pattern.search(text) for pattern in _ARCHITECTURE_PATTERNS):
        return QueryKind.ARCHITECTURE
    if any(pattern.search(text) for pattern in _HOWTO_PATTERNS):
        return QueryKind.HOWTO
    if any(pattern.search(text) for pattern in _LOOKUP_PATTERNS):
        return QueryKind.SYMBOL_LOOKUP
    # A short question that is *only* an identifier ("calculate_draft",
    # "DraftService.build") is a lookup even though it contains no question words. The
    # token has to actually look like code: "tell me something" is not a symbol lookup.
    tokens = _IDENTIFIER_RE.findall(str(question or ""))
    if len(text.split()) <= 3 and any(_looks_like_code(token) for token in tokens):
        return QueryKind.SYMBOL_LOOKUP
    return QueryKind.GENERAL


def extract_identifiers(question: str, *, limit: int = MAX_SYMBOL_QUERIES) -> list[str]:
    """Pull the code identifiers out of a natural-language question.

    ``SymbolRepo.search`` matches on ``name``/``qualified_name`` substrings, so handing
    it a whole sentence returns nothing. This narrows a question down to the tokens that
    could plausibly be a declaration, most-likely first:

    1. anything the user put in backticks (an explicit "I mean this literally");
    2. tokens that *look* like code — an underscore, internal capitals, a dot or a slash,
       or trailing ``()``;
    3. failing both, the longest remaining word, so a one-word question still searches.

    Args:
        question: The user's question.
        limit: Maximum identifiers returned.

    Returns:
        Distinct search terms, best first. Empty when the question contains nothing
        searchable.
    """
    text = str(question or "")
    if not text.strip():
        return []

    ordered: list[str] = []
    seen: set[str] = set()

    def push(token: str) -> None:
        cleaned = token.strip().strip("`'\"").removesuffix("()").strip(".,;:!?()[]{}")
        if not cleaned or cleaned.lower() in _IDENTIFIER_STOPWORDS or len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(cleaned)

    for quoted in _BACKTICK_RE.findall(text):
        for token in _IDENTIFIER_RE.findall(quoted):
            push(token)

    code_like: list[str] = []
    plain: list[str] = []
    for token in _IDENTIFIER_RE.findall(text):
        bucket = code_like if _looks_like_code(token) else plain
        bucket.append(token)
    for token in code_like:
        push(token)

    if not ordered:
        for token in sorted(plain, key=len, reverse=True):
            push(token)
            if ordered:
                break
    return ordered[: max(1, limit)]


def _looks_like_code(token: str) -> bool:
    """Whether a bare token is shaped like an identifier rather than an English word."""
    if token.lower() in _IDENTIFIER_STOPWORDS:
        return False
    if "_" in token or "." in token or "/" in token:
        return True
    return bool(_CAMEL_RE.search(token))


# ====================================================================== result shape ===


@dataclass(slots=True)
class RetrievedChunk:
    """One piece of repository context, with everything a citation needs.

    Attributes:
        node_id: Graph node id (``"path/to/file.py::Qualified.name"``), the identity used
            to de-duplicate across the three retrievers.
        file_path: Repository-relative POSIX path.
        qualified_name: Symbol's qualified name; ``""`` for a whole-file window.
        start_line: 1-based first line of :attr:`text` in the file.
        end_line: 1-based last line of :attr:`text` in the file.
        language: Analyzer language value.
        text: Source text, or a synthesised signature-plus-docstring stub when the chunk
            came from the symbol index and no vector text was available.
        score: Fused reciprocal-rank score. Comparable within one retrieval only.
        strategies: Which retrievers returned this chunk, in the order they ran.
        symbol_type: ``SymbolType`` value, or ``"module"`` for a file window.
        symbol_id: Database id of the symbol, when one was resolved.
        signature: The declaration line, when known — kept separate so the context
            builder can truncate a snippet's body and still show its contract.
        is_test: Whether the chunk belongs to test code.
    """

    node_id: str
    file_path: str
    qualified_name: str
    start_line: int
    end_line: int
    language: str
    text: str
    score: float
    strategies: list[str] = field(default_factory=list)
    symbol_type: str = ""
    symbol_id: UUID | None = None
    signature: str | None = None
    is_test: bool = False

    @property
    def citation(self) -> str:
        """``path:start-end``, the exact form used in prompts and published comments."""
        if self.start_line and self.end_line and self.end_line != self.start_line:
            return f"{self.file_path}:{self.start_line}-{self.end_line}"
        if self.start_line:
            return f"{self.file_path}:{self.start_line}"
        return self.file_path

    @property
    def display_name(self) -> str:
        """The symbol's qualified name, falling back to the file path."""
        return self.qualified_name or self.file_path


@dataclass(slots=True)
class _Candidate:
    """A chunk under construction, before fusion has decided its rank."""

    node_id: str
    file_path: str
    qualified_name: str
    start_line: int
    end_line: int
    language: str
    text: str
    symbol_type: str
    symbol_id: UUID | None = None
    signature: str | None = None
    is_test: bool = False
    score: float = 0.0
    strategies: list[str] = field(default_factory=list)

    def note(self, strategy: str) -> None:
        """Record that ``strategy`` also returned this candidate."""
        if strategy not in self.strategies:
            self.strategies.append(strategy)

    def to_chunk(self) -> RetrievedChunk:
        """Freeze this candidate into its public form."""
        return RetrievedChunk(
            node_id=self.node_id,
            file_path=self.file_path,
            qualified_name=self.qualified_name,
            start_line=self.start_line,
            end_line=self.end_line,
            language=self.language,
            text=self.text,
            score=round(self.score, 6),
            strategies=list(self.strategies),
            symbol_type=self.symbol_type,
            symbol_id=self.symbol_id,
            signature=self.signature,
            is_test=self.is_test,
        )


# ========================================================================= retriever ===


class HybridRetriever:
    """Retrieves repository context by fusing lexical, vector and graph search.

    One instance is cheap: it holds a session and two providers, opens nothing and caches
    nothing. Build one per request.

    Attributes:
        db: The caller's session.
        embedder: Embedding provider used for the vector leg.
        store: Vector store used for the vector leg.
    """

    def __init__(
        self,
        db: Session,
        embedder: Embedder | None = None,
        store: QdrantStore | None = None,
    ) -> None:
        """Bind the retriever to a session and its providers.

        Args:
            db: An open SQLAlchemy session, never committed here.
            embedder: Embedding provider; ``None`` uses
                :func:`~app.services.ai.embeddings.get_embedder`.
            store: Vector store; ``None`` uses
                :func:`~app.services.ai.vector_store.get_vector_store`.
        """
        self.db = db
        self.embedder = embedder or get_embedder()
        self.store = store or get_vector_store()
        self._symbols = SymbolRepo(db)
        self._relationships = RelationshipRepo(db)

    # ------------------------------------------------------------------ public API ---

    def retrieve(
        self,
        query: str,
        *,
        organization_id: UUID,
        version: RepositoryVersion,
        k: int = 12,
        language: str | None = None,
        kind: QueryKind | None = None,
    ) -> list[RetrievedChunk]:
        """Retrieve the ``k`` most relevant chunks for a natural-language query.

        Args:
            query: The user's question, verbatim.
            organization_id: Owning organisation. Enforced on the vector search and
                checked against the version's repository (ADR-0014).
            version: The indexed snapshot to search.
            k: Chunks returned after fusion.
            language: Optional analyzer language filter (``"python"``, ``"typescript"``).
            kind: Pre-computed classification; ``None`` calls :func:`classify_query`.

        Returns:
            Fused chunks, best first. Empty when the query is empty or nothing matched.
        """
        self._assert_tenant(organization_id, version)
        text = str(query or "").strip()
        if not text:
            return []

        resolved_kind = kind or classify_query(text)
        weights = STRATEGY_WEIGHTS[resolved_kind]
        depth = _strategy_depth(k)
        candidates: dict[str, _Candidate] = {}

        symbol_rows = self._symbol_search(version, text, limit=depth, language=language)
        self._fuse_symbols(candidates, symbol_rows, weight=weights["symbol"])

        vector_hits = self._vector_search(
            [text],
            organization_id=organization_id,
            version=version,
            limit=depth,
            language=language,
        )
        self._fuse_vectors(candidates, vector_hits, weight=weights["vector"])

        seeds = self._seed_symbol_ids(candidates, symbol_rows)
        neighbours = self._graph_expansion(version, seeds, language=language)
        self._fuse_symbols(
            candidates,
            neighbours,
            weight=weights["graph"],
            strategy="graph",
            exclude=set(seeds),
        )

        results = _rank(candidates, k)
        logger.info(
            "retrieval.completed",
            repository_version_id=str(version.id),
            kind=resolved_kind.value,
            symbol_hits=len(symbol_rows),
            vector_hits=len(vector_hits),
            graph_hits=len(neighbours),
            returned=len(results),
            vector_store=self.store.available,
        )
        return results

    def retrieve_for_pr(
        self,
        *,
        organization_id: UUID,
        version: RepositoryVersion,
        changed_symbols: Sequence[str] = (),
        symbol_ids: Sequence[UUID] = (),
        k: int = 12,
        language: str | None = None,
    ) -> list[RetrievedChunk]:
        """Retrieve context for a pull request, seeded by what the diff changed.

        The pull-request variant of :meth:`retrieve`. There is no question to classify,
        so the weights are fixed at :attr:`QueryKind.IMPACT`: what a reviewer needs is
        the neighbourhood of the changed symbols, not code that reads like them.

        The vector leg still runs, seeded from each changed symbol's own text, because it
        is what surfaces the *near-duplicate* — the second implementation of the same
        rounding rule that this diff forgot to update.

        Args:
            organization_id: Owning organisation (ADR-0014).
            version: The indexed snapshot — normally the head version.
            changed_symbols: Qualified names of the symbols the diff touched.
            symbol_ids: Database ids of those symbols, when the caller already has them.
            k: Chunks returned after fusion.
            language: Optional analyzer language filter.

        Returns:
            Fused chunks, best first.
        """
        self._assert_tenant(organization_id, version)
        weights = STRATEGY_WEIGHTS[QueryKind.IMPACT]
        depth = _strategy_depth(k)
        candidates: dict[str, _Candidate] = {}

        seed_rows = self._resolve_seeds(version, changed_symbols, symbol_ids)
        if not seed_rows:
            logger.debug("retrieval.pr_no_seeds", repository_version_id=str(version.id))
            return []
        self._fuse_symbols(candidates, seed_rows, weight=weights["symbol"])

        queries = [_seed_query(row) for row in seed_rows[:MAX_PR_SEED_QUERIES]]
        vector_hits = self._vector_search(
            [query for query in queries if query],
            organization_id=organization_id,
            version=version,
            limit=depth,
            language=language,
        )
        self._fuse_vectors(candidates, vector_hits, weight=weights["vector"])

        seeds = [row.id for row in seed_rows[:MAX_GRAPH_SEEDS]]
        neighbours = self._graph_expansion(version, seeds, language=language)
        self._fuse_symbols(
            candidates,
            neighbours,
            weight=weights["graph"],
            strategy="graph",
            exclude=set(seeds),
        )

        results = _rank(candidates, k)
        logger.info(
            "retrieval.pr_completed",
            repository_version_id=str(version.id),
            seeds=len(seed_rows),
            vector_hits=len(vector_hits),
            graph_hits=len(neighbours),
            returned=len(results),
        )
        return results

    # ------------------------------------------------------------------ strategies ---

    def _symbol_search(
        self,
        version: RepositoryVersion,
        query: str,
        *,
        limit: int,
        language: str | None,
    ) -> list[Symbol]:
        """Run lexical symbol search for every identifier in ``query``.

        Each identifier is searched separately and the result lists are concatenated in
        identifier order, so the first identifier's exact match outranks the second
        identifier's exact match. Order is the only thing fusion consumes.
        """
        terms = extract_identifiers(query)
        if not terms:
            return []
        ordered: list[Symbol] = []
        seen: set[UUID] = set()
        per_term = max(3, limit // len(terms))
        for term in terms:
            for symbol in self._symbols.search(version.id, term, limit=per_term):
                if symbol.id in seen:
                    continue
                if language and _enum_value(symbol.language) != language:
                    continue
                seen.add(symbol.id)
                ordered.append(symbol)
        return ordered[:limit]

    def _vector_search(
        self,
        queries: Sequence[str],
        *,
        organization_id: UUID,
        version: RepositoryVersion,
        limit: int,
        language: str | None,
    ) -> list[VectorHit]:
        """Embed every query and search the vector store, merging by best rank.

        Returns ``[]`` — never raises — when Qdrant or the embedder is unavailable, which
        is what makes the whole retriever degrade to symbol search (build-contract §15).
        """
        texts = [text for text in (str(q or "").strip() for q in queries) if text]
        if not texts or not self.store.available:
            return []
        try:
            vectors = self.embedder.embed(texts)
        except Exception as exc:  # noqa: BLE001 - retrieval degrades, never fails
            logger.warning("retrieval.embed_failed", error=str(exc)[:200])
            return []

        merged: dict[str, VectorHit] = {}
        order: list[str] = []
        for vector in vectors:
            hits = self.store.search(
                vector,
                organization_id=organization_id,
                repository_version_id=version.id,
                limit=limit,
                language=language,
            )
            for hit in hits:
                if hit.id in merged:
                    # Keep the better score; the position is already claimed.
                    if hit.score > merged[hit.id].score:
                        merged[hit.id] = hit
                    continue
                merged[hit.id] = hit
                order.append(hit.id)
        return [merged[hit_id] for hit_id in order][:limit]

    def _graph_expansion(
        self,
        version: RepositoryVersion,
        seed_ids: Sequence[UUID],
        *,
        language: str | None,
    ) -> list[Symbol]:
        """Return the one-hop neighbourhood of ``seed_ids``, callers before callees.

        Callers come first deliberately: a reviewer (and a model) learns more from the
        four places that *use* a function than from the helpers it happens to call.
        """
        seeds = list(dict.fromkeys(seed_ids))[:MAX_GRAPH_SEEDS]
        if not seeds:
            return []
        seed_set = set(seeds)
        edges = self._relationships.direct_edges_for_symbols(
            version.id,
            seeds,
            types=GRAPH_EDGE_TYPES,
        )
        if not edges:
            return []

        # (neighbour id) -> (is_callee, -confidence) sort key, best kept.
        ranked: dict[UUID, tuple[int, float]] = {}
        per_seed: dict[UUID, int] = {}
        for edge in edges:
            source, target = edge.source_symbol_id, edge.target_symbol_id
            if target is None:
                continue
            if target in seed_set and source not in seed_set:
                neighbour, anchor, is_callee = source, target, 0
            elif source in seed_set and target not in seed_set:
                neighbour, anchor, is_callee = target, source, 1
            else:
                continue
            if per_seed.get(anchor, 0) >= _MAX_NEIGHBOURS_PER_SEED and neighbour not in ranked:
                continue
            key = (is_callee, -float(edge.confidence or 0.0))
            existing = ranked.get(neighbour)
            if existing is None:
                ranked[neighbour] = key
                per_seed[anchor] = per_seed.get(anchor, 0) + 1
            elif key < existing:
                ranked[neighbour] = key

        if not ranked:
            return []
        rows = self._symbols.by_ids(ranked.keys(), version_id=version.id)
        rows.sort(key=lambda row: (*ranked[row.id], row.qualified_name))
        if language:
            rows = [row for row in rows if _enum_value(row.language) == language]
        return rows

    def _resolve_seeds(
        self,
        version: RepositoryVersion,
        changed_symbols: Sequence[str],
        symbol_ids: Sequence[UUID],
    ) -> list[Symbol]:
        """Resolve a pull request's changed symbols to rows, ids first then names.

        Names may arrive either as a bare qualified name or as a full
        ``path/to/file.py::Qualified.name`` node id, because the diff analyser and the
        graph disagree about which they hand out. Both are resolved through
        :meth:`SymbolRepo.search`, whose top rank is an exact ``qualified_name`` match and
        which eagerly loads the file — a bare qualified name is not unique across files,
        so a node id's path is used to disambiguate when one was supplied.
        """
        rows: list[Symbol] = []
        seen: set[UUID] = set()
        if symbol_ids:
            for symbol in self._symbols.by_ids(symbol_ids, version_id=version.id):
                if symbol.id not in seen:
                    seen.add(symbol.id)
                    rows.append(symbol)

        for raw in changed_symbols:
            name = str(raw or "").strip()
            if not name:
                continue
            file_path = ""
            if NODE_ID_SEPARATOR in name:
                file_path, _, name = name.partition(NODE_ID_SEPARATOR)
            matched = self._match_seed(version, name.strip(), file_path.strip())
            if matched is not None and matched.id not in seen:
                seen.add(matched.id)
                rows.append(matched)
        return rows

    def _match_seed(
        self,
        version: RepositoryVersion,
        qualified_name: str,
        file_path: str,
    ) -> Symbol | None:
        """Find the one symbol a changed-symbol name refers to, or ``None``."""
        if not qualified_name:
            return None
        candidates = self._symbols.search(
            version.id,
            qualified_name,
            limit=_SEED_MATCH_LIMIT,
            file_path=file_path or None,
        )
        for symbol in candidates:
            if symbol.qualified_name == qualified_name:
                return symbol
        for symbol in candidates:
            if symbol.name == qualified_name:
                return symbol
        return candidates[0] if candidates else None

    @staticmethod
    def _seed_symbol_ids(
        candidates: Mapping[str, _Candidate],
        symbol_rows: Sequence[Symbol],
    ) -> list[UUID]:
        """Choose which symbols the graph leg expands.

        The best fused candidates first — a symbol both the lexical and the vector leg
        agreed on is the one whose neighbourhood is worth a query — then any remaining
        lexical hits, so a query that Qdrant could not serve still expands something.

        Args:
            candidates: The pool built by the lexical and vector legs.
            symbol_rows: The lexical hits, in their original ranking.

        Returns:
            Distinct symbol ids, best first, capped at :data:`MAX_GRAPH_SEEDS`.
        """
        ordered = sorted(candidates.values(), key=lambda item: (-item.score, item.node_id))
        seeds: list[UUID] = [
            candidate.symbol_id for candidate in ordered if candidate.symbol_id is not None
        ]
        seeds.extend(row.id for row in symbol_rows)
        return list(dict.fromkeys(seeds))[:MAX_GRAPH_SEEDS]

    # --------------------------------------------------------------------- fusion ---

    def _fuse_symbols(
        self,
        candidates: dict[str, _Candidate],
        rows: Sequence[Symbol],
        *,
        weight: float,
        strategy: str = "symbol",
        exclude: set[UUID] | None = None,
    ) -> None:
        """Fold a ranked list of symbol rows into the candidate pool."""
        blocked = exclude or set()
        rank = 0
        for row in rows:
            if row.id in blocked:
                continue
            rank += 1
            node_id = symbol_node_id(_file_path(row), row.qualified_name)
            candidate = candidates.get(node_id)
            if candidate is None:
                candidate = _candidate_from_symbol(node_id, row)
                candidates[node_id] = candidate
            elif candidate.symbol_id is None:
                candidate.symbol_id = row.id
                candidate.signature = candidate.signature or row.signature
                candidate.symbol_type = candidate.symbol_type or _enum_value(row.type)
            candidate.note(strategy)
            candidate.score += weight / (RRF_K + rank)

    def _fuse_vectors(
        self,
        candidates: dict[str, _Candidate],
        hits: Sequence[VectorHit],
        *,
        weight: float,
    ) -> None:
        """Fold a ranked list of vector hits into the candidate pool.

        A vector hit that lands on a symbol already found lexically upgrades it: the
        stored chunk text replaces the synthesised stub, and the line range moves to the
        chunk's, so the citation still matches the text the model is shown.
        """
        for rank, hit in enumerate(hits, start=1):
            node_id = _vector_node_id(hit)
            candidate = candidates.get(node_id)
            if candidate is None:
                candidate = _candidate_from_hit(node_id, hit)
                candidates[node_id] = candidate
            elif hit.text.strip():
                candidate.text = hit.text
                candidate.start_line = hit.start_line or candidate.start_line
                candidate.end_line = hit.end_line or candidate.end_line
                candidate.signature = candidate.signature or _payload_signature(hit)
            candidate.note("vector")
            candidate.score += weight / (RRF_K + rank)

    # --------------------------------------------------------------------- tenancy ---

    @staticmethod
    def _assert_tenant(organization_id: UUID, version: RepositoryVersion) -> None:
        """Refuse to retrieve from a version another organisation owns (ADR-0014).

        The caller has normally already resolved the repository for the requesting user,
        but retrieval is one hop from a prompt, and a prompt is one hop from a leak, so
        the check is repeated here rather than assumed.

        Raises:
            PermissionDeniedError: The version belongs to a different organisation.
        """
        if organization_id is None:  # pragma: no cover - defensive
            raise PermissionDeniedError("organization_id is required for retrieval")
        owner = getattr(version.repository, "organization_id", None)
        if owner is not None and owner != organization_id:
            logger.warning(
                "retrieval.tenant_mismatch",
                repository_version_id=str(version.id),
                organization_id=str(organization_id),
            )
            raise PermissionDeniedError("This repository belongs to another organization.")


# ========================================================================= helpers ===


def _strategy_depth(k: int) -> int:
    """How many rows each retriever fetches before fusion."""
    return max(_MIN_STRATEGY_DEPTH, min(_MAX_STRATEGY_DEPTH, int(k) * _STRATEGY_DEPTH_FACTOR))


def _rank(candidates: Mapping[str, _Candidate], k: int) -> list[RetrievedChunk]:
    """Order the fused pool and cut it to ``k``.

    Ties break on the number of agreeing strategies, then on node id, so a retrieval is
    byte-for-byte reproducible — which is what makes a prompt reproducible.
    """
    ordered = sorted(
        candidates.values(),
        key=lambda item: (-item.score, -len(item.strategies), item.node_id),
    )
    return [candidate.to_chunk() for candidate in ordered[: max(1, int(k))]]


def _candidate_from_symbol(node_id: str, row: Symbol) -> _Candidate:
    """Build a candidate from a database symbol row."""
    return _Candidate(
        node_id=node_id,
        file_path=_file_path(row),
        qualified_name=row.qualified_name,
        start_line=int(row.start_line or 0),
        end_line=int(row.end_line or 0),
        language=_enum_value(row.language),
        text=_symbol_stub(row),
        symbol_type=_enum_value(row.type),
        symbol_id=row.id,
        signature=row.signature,
        is_test=bool(row.is_test),
    )


def _candidate_from_hit(node_id: str, hit: VectorHit) -> _Candidate:
    """Build a candidate from a vector-store hit."""
    return _Candidate(
        node_id=node_id,
        file_path=hit.file_path,
        qualified_name=hit.qualified_name,
        start_line=int(hit.start_line or 0),
        end_line=int(hit.end_line or 0),
        language=hit.language,
        text=hit.text,
        symbol_type=hit.symbol_type,
        signature=_payload_signature(hit),
        is_test=bool(hit.payload.get("is_test", False)),
    )


def _payload_signature(hit: VectorHit) -> str | None:
    """Read the signature the chunker stored in a hit's metadata, if any."""
    value = hit.payload.get("signature")
    return str(value) if value else None


def _vector_node_id(hit: VectorHit) -> str:
    """Identity of a vector hit, matching :func:`symbol_node_id` when it names a symbol.

    A file-window chunk has no qualified name, so it is keyed by its line offset instead;
    two windows over the same file are genuinely different context.
    """
    if hit.qualified_name:
        return symbol_node_id(hit.file_path, hit.qualified_name)
    return f"{hit.file_path}::@{hit.start_line}"


def _symbol_stub(row: Symbol) -> str:
    """Render a symbol row as text, for when no stored chunk text is available.

    The database keeps declarations, not bodies, so this is a signature and a docstring —
    honest about what it is. It is still enough for "where is X" and it always carries a
    correct ``file:line`` range.
    """
    header = row.signature or f"{_enum_value(row.type)} {row.qualified_name}"
    docstring = (row.docstring or "").strip()
    if not docstring:
        return header
    if len(docstring) > _MAX_STUB_DOC_CHARS:
        docstring = docstring[: _MAX_STUB_DOC_CHARS - 1].rstrip() + "…"
    return f"{header}\n{docstring}"


def _seed_query(row: Symbol) -> str:
    """Build the vector-search query text for one changed symbol."""
    parts = [row.qualified_name, row.signature or "", (row.docstring or "").strip()[:200]]
    return " ".join(part for part in parts if part).strip()


def _file_path(row: Symbol) -> str:
    """Repository-relative path of a symbol's file, tolerating an unloaded relation."""
    file = getattr(row, "file", None)
    return str(getattr(file, "path", "") or "")


def _enum_value(value: object) -> str:
    """Return an enum member's value, or the plain string it already is."""
    return str(getattr(value, "value", value) or "")
