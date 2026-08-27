from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import AnalysisStatus, JobStatus, JobType, RiskLevel

__all__ = [
    "AnalyzeRequest",
    "JobEvent",
    "JobRead",
    "PRAnalysisRead",
    "RiskBreakdown",
    "SignalsRead",
    "SignatureChangeRead",
]


class RiskBreakdown(BaseModel):
    """Explainable decomposition of a PR risk score.

    Every component is a ``0..100`` sub-score; ``weights`` holds the weight applied to each
    component and ``explanations`` a one-line human rationale per component. Defaults are
    zeroed so that the ``{}`` stored in ``pr_analyses.risk_breakdown`` before scoring still
    validates.
    """

    model_config = ConfigDict(from_attributes=True)

    dependency_impact: float = 0.0
    complexity: float = 0.0
    change_size: float = 0.0
    historical_churn: float = 0.0
    test_coverage: float = 0.0
    security: float = 0.0
    weights: dict[str, float] = Field(default_factory=dict)
    total: float = 0.0
    level: RiskLevel = RiskLevel.LOW
    explanations: dict[str, str] = Field(default_factory=dict)


class SignatureChangeRead(BaseModel):
    """A public symbol whose signature changed between base and head.

    Mirrors ``app.services.analysis.signals.SignatureChange``; extra keys are preserved so
    the serialised form in ``pr_analyses.signals`` never fails to load.
    """

    model_config = ConfigDict(from_attributes=True, extra="allow")

    qualified_name: str = ""
    file_path: str | None = None
    old_signature: str | None = None
    new_signature: str | None = None
    added_parameters: list[str] = Field(default_factory=list)
    removed_parameters: list[str] = Field(default_factory=list)
    return_type_changed: bool = False
    is_breaking: bool = False
    caller_count: int = 0


class SignalsRead(BaseModel):
    """The deterministic evidence bundle fed to the risk engine.

    Mirrors ``app.services.analysis.signals.AnalysisSignals`` and is persisted verbatim in
    ``pr_analyses.signals``. ``extra="allow"`` keeps forward-compatible keys such as
    ``tools_skipped`` readable even as the producer grows new fields.
    """

    model_config = ConfigDict(from_attributes=True, extra="allow")

    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    symbols_changed: int = 0
    symbols_affected: int = 0
    direct_dependents: int = 0
    indirect_dependents: int = 0
    apis_affected: int = 0
    tests_affected: int = 0
    tests_changed: int = 0
    max_complexity: int = 0
    avg_complexity: float = 0.0
    complexity_delta: int = 0
    max_fan_in: int = 0
    cycles_touched: int = 0
    churn_score: float = 0.0
    hotspot_score: float = 0.0
    test_coverage_ratio: float = 0.0
    missing_test_symbols: list[str] = Field(default_factory=list)
    security_findings: int = 0
    critical_security_findings: int = 0
    vulnerable_dependencies: int = 0
    signature_changes: list[SignatureChangeRead] = Field(default_factory=list)
    deleted_public_symbols: list[str] = Field(default_factory=list)
    blast_radius: int = 0
    tools_skipped: list[str] = Field(default_factory=list)

    @field_validator("tools_skipped", mode="before")
    @classmethod
    def _accept_reason_mapping(cls, value: Any) -> Any:
        """Accept the ``{tool: reason}`` mapping the producer actually writes.

        ``AnalysisSignals.tools_skipped`` is a mapping of tool name to why it was
        skipped; this field is a list of names. Validating the real payload therefore
        raised, and every endpoint that serialises an analysis had to remember to
        flatten it first. One did. The repository detail endpoint did not, so any
        repository whose latest analysis had skipped a tool -- which is most of them,
        since eslint is skipped on a Python-only diff -- answered 500 with
        "An unexpected internal error occurred".

        Normalising here means the shape is handled once, at the boundary that declares
        it, rather than at each of the callers that happen to remember.

        The reasons are not discarded: they stay on the model under
        ``tools_skipped_reasons`` because this schema is ``extra="allow"``.
        """
        if isinstance(value, Mapping):
            return sorted(str(tool) for tool in value)
        return value

    @model_validator(mode="before")
    @classmethod
    def _keep_skip_reasons(cls, data: Any) -> Any:
        """Preserve the skip reasons alongside the flattened names."""
        if isinstance(data, Mapping):
            skipped = data.get("tools_skipped")
            if isinstance(skipped, Mapping) and "tools_skipped_reasons" not in data:
                merged = dict(data)
                merged["tools_skipped_reasons"] = {
                    str(tool): str(reason) for tool, reason in skipped.items()
                }
                return merged
        return data


class JobRead(BaseModel):
    """An asynchronous analysis job (repository index or pull-request analysis)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    job_type: JobType
    status: JobStatus
    progress: int = Field(default=0, ge=0, le=100)
    stage: str | None = None
    attempt: int = 0
    max_attempts: int = 3
    commit_sha: str
    error: str | None = None
    queued_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = None
    repository_id: UUID
    pull_request_id: UUID | None = None


class JobEvent(BaseModel):
    """One server-sent event emitted by ``GET /jobs/{job_id}/events``."""

    model_config = ConfigDict(from_attributes=True)

    job_id: UUID
    status: JobStatus
    stage: str | None = None
    progress: int = Field(default=0, ge=0, le=100)
    message: str | None = None
    ts: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))


class AnalyzeRequest(BaseModel):
    """Body of ``POST /repositories/{id}/analyze`` and ``POST /pull-requests/{id}/analyze``.

    Supply ``sha`` to pin an exact commit, or ``ref`` to resolve a branch/tag; when both are
    omitted the repository default branch (or the PR head) is used. ``force`` bypasses the
    idempotency check and re-runs an already-completed analysis.
    """

    model_config = ConfigDict(from_attributes=True)

    ref: str | None = Field(default=None, max_length=255)
    sha: str | None = Field(default=None, min_length=7, max_length=40)
    force: bool = False


class PRAnalysisRead(BaseModel):
    """The full result of analysing one pull-request head commit."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    pull_request_id: UUID
    repository_id: UUID
    analysis_job_id: UUID | None = None
    base_sha: str
    head_sha: str
    status: AnalysisStatus = AnalysisStatus.PENDING
    risk_score: float | None = None
    risk_level: RiskLevel | None = None
    risk_breakdown: RiskBreakdown = Field(default_factory=RiskBreakdown)
    ml_defect_probability: float | None = None
    blast_radius: int = 0
    files_changed: int = 0
    symbols_changed: int = 0
    symbols_affected: int = 0
    apis_affected: int = 0
    tests_affected: int = 0
    findings_count: int = 0
    published_findings_count: int = 0
    summary_markdown: str | None = None
    impact_graph: dict[str, Any] = Field(default_factory=dict)
    signals: SignalsRead = Field(default_factory=SignalsRead)
    llm_model: str | None = None
    llm_tokens_in: int = 0
    llm_tokens_out: int = 0
    llm_cost_usd: float = 0.0
    duration_ms: int | None = None
    check_run_id: int | None = None
    error: str | None = None
    created_at: datetime
    completed_at: datetime | None = None
    updated_at: datetime
    findings_summary: dict[str, int] = Field(
        default_factory=dict,
        description="Counts of published findings keyed by severity value.",
    )
