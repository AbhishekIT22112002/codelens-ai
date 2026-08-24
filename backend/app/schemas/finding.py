from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import FindingCategory, FindingSource, FindingStatus, Severity

__all__ = [
    "FindingCreate",
    "FindingRead",
    "LLMFinding",
    "LLMFindingList",
    "coerce_category",
    "coerce_severity",
]

MAX_EVIDENCE_ITEMS = 12
MAX_SUGGESTED_TESTS = 10

_SEVERITY_ALIASES: dict[str, Severity] = {
    "info": Severity.INFO,
    "informational": Severity.INFO,
    "note": Severity.INFO,
    "notice": Severity.INFO,
    "hint": Severity.INFO,
    "style": Severity.INFO,
    "trivial": Severity.INFO,
    "low": Severity.LOW,
    "minor": Severity.LOW,
    "medium": Severity.MEDIUM,
    "moderate": Severity.MEDIUM,
    "warning": Severity.MEDIUM,
    "warn": Severity.MEDIUM,
    "high": Severity.HIGH,
    "major": Severity.HIGH,
    "error": Severity.HIGH,
    "critical": Severity.CRITICAL,
    "blocker": Severity.CRITICAL,
    "fatal": Severity.CRITICAL,
    "severe": Severity.CRITICAL,
}

_CATEGORY_ALIASES: dict[str, FindingCategory] = {
    "breaking_change": FindingCategory.BREAKING_CHANGE,
    "breaking": FindingCategory.BREAKING_CHANGE,
    "regression": FindingCategory.BREAKING_CHANGE,
    "api_break": FindingCategory.BREAKING_CHANGE,
    "signature_change": FindingCategory.BREAKING_CHANGE,
    "missing_test": FindingCategory.MISSING_TEST,
    "missing_tests": FindingCategory.MISSING_TEST,
    "test": FindingCategory.MISSING_TEST,
    "tests": FindingCategory.MISSING_TEST,
    "test_coverage": FindingCategory.MISSING_TEST,
    "coverage": FindingCategory.MISSING_TEST,
    "dependency_risk": FindingCategory.DEPENDENCY_RISK,
    "dependency": FindingCategory.DEPENDENCY_RISK,
    "dependencies": FindingCategory.DEPENDENCY_RISK,
    "coupling": FindingCategory.DEPENDENCY_RISK,
    "complexity": FindingCategory.COMPLEXITY,
    "maintainability": FindingCategory.COMPLEXITY,
    "security": FindingCategory.SECURITY,
    "vulnerability": FindingCategory.SECURITY,
    "injection": FindingCategory.SECURITY,
    "secret": FindingCategory.SECURITY,
    "lint": FindingCategory.LINT,
    "linting": FindingCategory.LINT,
    "style_violation": FindingCategory.LINT,
    "type_error": FindingCategory.TYPE_ERROR,
    "type": FindingCategory.TYPE_ERROR,
    "typing": FindingCategory.TYPE_ERROR,
    "types": FindingCategory.TYPE_ERROR,
    "performance": FindingCategory.PERFORMANCE,
    "perf": FindingCategory.PERFORMANCE,
    "architecture": FindingCategory.ARCHITECTURE,
    "design": FindingCategory.ARCHITECTURE,
    "layering": FindingCategory.ARCHITECTURE,
    "cycle": FindingCategory.ARCHITECTURE,
    "documentation": FindingCategory.DOCUMENTATION,
    "docs": FindingCategory.DOCUMENTATION,
    "doc": FindingCategory.DOCUMENTATION,
    "duplication": FindingCategory.DUPLICATION,
    "duplicate": FindingCategory.DUPLICATION,
    "duplicate_code": FindingCategory.DUPLICATION,
    "copy_paste": FindingCategory.DUPLICATION,
    "vulnerable_dependency": FindingCategory.VULNERABLE_DEPENDENCY,
    "vulnerable_dependencies": FindingCategory.VULNERABLE_DEPENDENCY,
    "cve": FindingCategory.VULNERABLE_DEPENDENCY,
    "supply_chain": FindingCategory.VULNERABLE_DEPENDENCY,
    "other": FindingCategory.OTHER,
}

# JSON-Schema keywords that OpenAI/Anthropic strict structured-output modes reject.
_STRICT_UNSUPPORTED_KEYS = frozenset(
    {
        "default",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "minimum",
        "pattern",
    }
)


def _normalise_token(value: Any) -> str:
    """Lower-case a raw enum-ish token and collapse separators to underscores."""
    text = str(value).strip().lower()
    for char in (" ", "-", ".", "/"):
        text = text.replace(char, "_")
    while "__" in text:
        text = text.replace("__", "_")
    return text.strip("_")


def coerce_severity(value: Any) -> Severity:
    """Map an arbitrary LLM/tool severity token onto :class:`Severity`.

    Unrecognised tokens degrade to :attr:`Severity.LOW` so that a mislabelled finding is
    filtered out rather than published as noise.
    """
    if isinstance(value, Severity):
        return value
    token = _normalise_token(value)
    if not token:
        return Severity.LOW
    try:
        return Severity(token)
    except ValueError:
        return _SEVERITY_ALIASES.get(token, Severity.LOW)


def coerce_category(value: Any) -> FindingCategory:
    """Map an arbitrary LLM/tool category token onto :class:`FindingCategory`.

    Unrecognised tokens degrade to :attr:`FindingCategory.OTHER`.
    """
    if isinstance(value, FindingCategory):
        return value
    token = _normalise_token(value)
    if not token:
        return FindingCategory.OTHER
    try:
        return FindingCategory(token)
    except ValueError:
        return _CATEGORY_ALIASES.get(token, FindingCategory.OTHER)


def _coerce_string_list(value: Any, *, max_items: int) -> list[str]:
    """Normalise a loose ``evidence``/``suggested_tests`` value into a bounded str list."""
    if value is None:
        return []
    if isinstance(value, str):
        candidates: list[Any] = [value]
    elif isinstance(value, (list, tuple, set)):
        candidates = list(value)
    else:
        candidates = [value]
    items: list[str] = []
    for candidate in candidates:
        text = str(candidate).strip()
        if text and text not in items:
            items.append(text)
        if len(items) >= max_items:
            break
    return items


def _strictify(node: Any) -> Any:
    """Recursively rewrite a JSON schema so strict structured-output modes accept it."""
    if isinstance(node, list):
        return [_strictify(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {
        key: _strictify(value) for key, value in node.items() if key not in _STRICT_UNSUPPORTED_KEYS
    }
    if out.get("type") == "object" or "properties" in out:
        properties = out.get("properties") or {}
        out["type"] = "object"
        out["properties"] = properties
        out["additionalProperties"] = False
        out["required"] = list(properties.keys())
    return out


class FindingRead(BaseModel):
    """A persisted finding as returned by the API."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    pr_analysis_id: UUID
    pull_request_id: UUID
    repository_id: UUID
    symbol_id: UUID | None = None
    file_path: str
    line: int | None = None
    end_line: int | None = None
    severity: Severity
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    category: FindingCategory
    source: FindingSource
    status: FindingStatus = FindingStatus.PENDING
    title: str
    message: str
    explanation: str | None = None
    evidence: list[str] = Field(default_factory=list)
    suggested_action: str | None = None
    suggested_tests: list[str] = Field(default_factory=list)
    rule_id: str | None = None
    dedupe_key: str
    github_comment_id: int | None = None
    published_at: datetime | None = None
    created_at: datetime


class FindingCreate(BaseModel):
    """Internal payload used by services to persist a finding.

    ``dedupe_key`` participates in ``UniqueConstraint(pr_analysis_id, dedupe_key)`` and is
    computed by ``app.services.ai.filter`` before insertion.
    """

    model_config = ConfigDict(from_attributes=True)

    pr_analysis_id: UUID
    pull_request_id: UUID
    repository_id: UUID
    symbol_id: UUID | None = None
    file_path: str
    line: int | None = None
    end_line: int | None = None
    severity: Severity
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    category: FindingCategory
    source: FindingSource
    status: FindingStatus = FindingStatus.PENDING
    title: str = Field(max_length=300)
    message: str
    explanation: str | None = None
    evidence: list[str] = Field(default_factory=list)
    suggested_action: str | None = None
    suggested_tests: list[str] = Field(default_factory=list)
    rule_id: str | None = Field(default=None, max_length=128)
    dedupe_key: str = Field(max_length=64)

    @field_validator("severity", mode="before")
    @classmethod
    def _coerce_severity(cls, value: Any) -> Severity:
        """Accept tool-specific severity spellings."""
        return coerce_severity(value)

    @field_validator("category", mode="before")
    @classmethod
    def _coerce_category(cls, value: Any) -> FindingCategory:
        """Accept tool-specific category spellings, degrading to ``OTHER``."""
        return coerce_category(value)


class LLMFinding(BaseModel):
    """The strict contract an LLM must satisfy for a single finding.

    Every field is defensively coerced: confidence is clamped into ``0..1`` (percentages
    are accepted and rescaled), unknown categories collapse to
    :attr:`FindingCategory.OTHER`, unknown severities collapse to :attr:`Severity.LOW`,
    and free-form evidence is normalised into a bounded list of strings.
    """

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    severity: Severity = Field(description="One of: info, low, medium, high, critical.")
    confidence: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="How certain the model is that the finding is real, from 0 to 1.",
    )
    category: FindingCategory = Field(description="The kind of problem being reported.")
    file: str = Field(
        min_length=1,
        max_length=1024,
        description="Repository-relative path of the affected file.",
    )
    line: int | None = Field(default=None, description="1-based line number, if known.")
    title: str = Field(
        min_length=1,
        max_length=300,
        description="Short imperative headline, e.g. 'Potential breaking change'.",
    )
    explanation: str = Field(
        min_length=1,
        description="Why this is a problem, grounded in the supplied evidence.",
    )
    evidence: list[str] = Field(
        default_factory=list,
        description="Verbatim facts from the analysis context that support the finding.",
    )
    suggested_action: str | None = Field(
        default=None,
        description="Concrete remediation the author should take.",
    )
    suggested_tests: list[str] = Field(
        default_factory=list,
        description="Specific tests that would catch a regression here.",
    )

    @field_validator("severity", mode="before")
    @classmethod
    def _validate_severity(cls, value: Any) -> Severity:
        """Coerce loose severity tokens (``"HIGH"``, ``"warning"``, ...)."""
        return coerce_severity(value)

    @field_validator("category", mode="before")
    @classmethod
    def _validate_category(cls, value: Any) -> FindingCategory:
        """Coerce loose category tokens, falling back to ``OTHER``."""
        return coerce_category(value)

    @field_validator("confidence", mode="before")
    @classmethod
    def _validate_confidence(cls, value: Any) -> float:
        """Clamp confidence into ``0..1``, accepting ``0.94``, ``94`` and ``"94%"``."""
        if value is None:
            return 0.0
        number: float
        if isinstance(value, (bool, int, float)):
            number = float(value)
        else:
            text = str(value).strip()
            is_percent = text.endswith("%")
            text = text.rstrip("%").strip()
            try:
                number = float(text)
            except ValueError:
                return 0.0
            if is_percent:
                number /= 100.0
        if number > 1.0:
            number = number / 100.0 if number <= 100.0 else 1.0
        if number < 0.0:
            number = 0.0
        return min(max(number, 0.0), 1.0)

    @field_validator("file", mode="before")
    @classmethod
    def _validate_file(cls, value: Any) -> str:
        """Normalise separators and strip ``./`` or leading ``/`` from the path."""
        text = str(value or "").strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        return text.lstrip("/")

    @field_validator("line", mode="before")
    @classmethod
    def _validate_line(cls, value: Any) -> int | None:
        """Drop zero/negative/unparseable line numbers instead of failing validation."""
        if value is None or value == "":
            return None
        try:
            line = int(value)
        except (TypeError, ValueError):
            return None
        return line if line > 0 else None

    @field_validator("title", "explanation", "suggested_action", mode="before")
    @classmethod
    def _strip_text(cls, value: Any) -> Any:
        """Trim surrounding whitespace on free-text fields."""
        if value is None:
            return None
        return str(value).strip()

    @field_validator("evidence", mode="before")
    @classmethod
    def _validate_evidence(cls, value: Any) -> list[str]:
        """Normalise evidence into a de-duplicated, bounded list of strings."""
        return _coerce_string_list(value, max_items=MAX_EVIDENCE_ITEMS)

    @field_validator("suggested_tests", mode="before")
    @classmethod
    def _validate_suggested_tests(cls, value: Any) -> list[str]:
        """Normalise suggested tests into a de-duplicated, bounded list of strings."""
        return _coerce_string_list(value, max_items=MAX_SUGGESTED_TESTS)


class LLMFindingList(BaseModel):
    """Wrapper the LLM emits: a single object holding every finding.

    A top-level object (rather than a bare array) is required by strict structured-output
    modes; :meth:`json_schema` produces the schema to hand to the provider.
    """

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    findings: list[LLMFinding] = Field(default_factory=list)

    @classmethod
    def json_schema(cls, *, strict: bool = True) -> dict[str, Any]:
        """Return the JSON schema used to constrain LLM structured output.

        Args:
            strict: When ``True`` (the default) the schema is rewritten so that every
                object forbids additional properties, lists all properties as required,
                and drops keywords that strict provider modes reject.

        Returns:
            A JSON-schema dictionary ready to pass as a provider response format.
        """
        schema = cls.model_json_schema(ref_template="#/$defs/{model}")
        return _strictify(schema) if strict else schema
