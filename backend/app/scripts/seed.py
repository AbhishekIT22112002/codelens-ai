"""Load the CodeLens demo dataset — the one command between an empty database and a
dashboard that has something to show.

``make seed`` runs ``python -m app.scripts.seed`` inside the ``api`` container, and
``make demo`` chains ``build -> up -> migrate -> seed``. The script therefore has to be
safe to run over and over: a re-run of ``make demo`` on a stack that is already seeded
must not duplicate a single row, and must not fail.

**What gets created** (one coherent story rather than random rows, so every screen of the
dashboard has real data in it):

* one organization, its default risk profile and its GitHub App installation;
* two users — an owner ("admin") and a viewer — whose credentials are read from the
  environment and printed once at the end of a successful run;
* two repositories, ``voyage-api`` (Python) and ``voyage-web`` (TypeScript), each with one
  fully indexed snapshot: files, symbols, dependency-graph relationships, per-symbol and
  per-file metrics (which is what the hotspot list ranks on);
* a cached blast-radius (impact) analysis rooted at the riskiest symbol;
* three pull requests — open, merged and closed — one completed analysis of the open one
  with eight findings spanning every severity, several categories and all four finding
  statuses, plus three completed analysis jobs and one failed one;
* one assistant conversation with a grounded, cited answer;
* two webhook deliveries in the audit log.

**Idempotency.** Every row is created through :func:`_get_or_create`, keyed on the same
*natural* key the application itself uses (an email, a slug, ``(organization, github id)``,
``(version, path)``, ``(analysis, dedupe key)``, ...) — never on a primary key. Each entity
group is written in its own transaction (:func:`app.core.db.session_scope`), so a failure
half-way through leaves the groups that already committed intact and a re-run completes
the rest. The final report says exactly how many rows were created and how many already
existed.

**Determinism.** Primary keys are UUID v5 values derived from a fixed namespace, commit
SHAs are hashes of stable labels, and every "organic-looking" number (churn, commit counts,
maintainability) comes from :data:`RNG_SEED`-seeded :class:`random.Random`. Two clean runs
therefore produce byte-identical demo data. The single deliberate exception is timestamps,
which are anchored to the moment the script runs so the demo always looks recent.

**Safety.** Seeding a production database by accident must be hard, so the script refuses
to run unless the configured ``DATABASE_URL`` points at something that looks local (see
:func:`_check_database_is_local`) and ``ENVIRONMENT`` is not production. ``--force``
overrides the refusal, loudly.

Usage::

    python -m app.scripts.seed              # create anything missing
    python -m app.scripts.seed --reset      # delete the demo rows first, then re-create
    python -m app.scripts.seed --quiet      # no output except errors
    python -m app.scripts.seed --force      # seed a non-local database anyway

Exit codes: ``0`` success, ``1`` refused or failed (argparse itself exits ``2`` on a
usage error).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, TypeVar

from sqlalchemy import delete, func, select
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import session_scope
from app.core.logging import configure_logging, get_logger
from app.core.security import hash_password
from app.models import (
    AnalysisJob,
    Base,
    Conversation,
    File,
    FileMetrics,
    Finding,
    GitHubInstallation,
    ImpactAnalysis,
    Message,
    Organization,
    PRAnalysis,
    PullRequest,
    Relationship,
    Repository,
    RepositoryVersion,
    RiskProfile,
    Symbol,
    SymbolMetrics,
    User,
    WebhookEvent,
)
from app.models.enums import (
    AnalysisStatus,
    FindingCategory,
    FindingSource,
    FindingStatus,
    JobStatus,
    JobType,
    Language,
    MessageRole,
    PullRequestStatus,
    RelationshipType,
    RepositoryVersionStatus,
    RiskLevel,
    Severity,
    SymbolType,
    UserRole,
)
from app.repositories.symbol import symbol_node_id
from app.workers.idempotency import build_idempotency_key

__all__ = ["main", "seed"]

logger = get_logger(__name__)

ModelT = TypeVar("ModelT", bound=Base)

# ======================================================================================
# Constants
# ======================================================================================

#: Namespace for every UUID v5 primary key this script mints. Changing it re-homes the
#: whole demo dataset onto new ids, so it is a constant, never a setting.
SEED_NAMESPACE: Final[uuid.UUID] = uuid.UUID("6d1f4c1e-0e2a-5b7d-9f31-2c6ab0d7e410")

#: Seeds :class:`random.Random` for the churn/complexity jitter, so repeated runs on a
#: clean database produce identical demo data.
RNG_SEED: Final[int] = 20260825

#: Natural key of the demo tenant. ``--reset`` deletes exactly the rows reachable from it.
ORG_SLUG: Final[str] = "northwind-marine"
ORG_NAME: Final[str] = "Northwind Marine"
ORG_GITHUB_LOGIN: Final[str] = "northwind-marine"

#: Demo credentials. Every value is overridable from the environment; the defaults are
#: documented in this module's docstring and in ``--help``, and printed once at the end
#: of a successful run.
#: They satisfy ``app.schemas.auth.validate_password_strength`` so the same credentials
#: also work against ``POST /auth/login`` and password-change flows.
ADMIN_EMAIL_ENV: Final[str] = "SEED_ADMIN_EMAIL"
ADMIN_PASSWORD_ENV: Final[str] = "SEED_ADMIN_PASSWORD"
VIEWER_EMAIL_ENV: Final[str] = "SEED_VIEWER_EMAIL"
VIEWER_PASSWORD_ENV: Final[str] = "SEED_VIEWER_PASSWORD"

DEFAULT_ADMIN_EMAIL: Final[str] = "admin@codelens.dev"
DEFAULT_ADMIN_PASSWORD: Final[str] = "codelens-demo-1"
DEFAULT_VIEWER_EMAIL: Final[str] = "viewer@codelens.dev"
DEFAULT_VIEWER_PASSWORD: Final[str] = "codelens-demo-1"

#: Numeric GitHub identifiers. Deliberately far outside the range GitHub actually issues
#: for these accounts, so demo rows can never collide with a real installation.
INSTALLATION_GITHUB_ID: Final[int] = 55_000_001
INSTALLATION_ACCOUNT_ID: Final[int] = 90_000_001

#: ``X-GitHub-Delivery`` values of the two audit-log rows the seed writes.
WEBHOOK_DELIVERY_IDS: Final[tuple[str, ...]] = (
    "seed-demo-delivery-0001",
    "seed-demo-delivery-0002",
)

#: Mirrors ``app.services.risk.weights.DEFAULT_WEIGHTS`` / ``DEFAULT_THRESHOLDS``. They are
#: copied rather than imported because importing ``app.services.risk`` pulls in the whole
#: analysis stack (and therefore ``codelens_analyzer``), which a seed script must not need.
DEMO_WEIGHTS: Final[dict[str, float]] = {
    "dependency_impact": 0.25,
    "complexity": 0.20,
    "change_size": 0.15,
    "historical_churn": 0.15,
    "test_coverage": 0.15,
    "security": 0.10,
}
DEMO_THRESHOLDS: Final[dict[str, int]] = {"low": 30, "medium": 60, "high": 80}

#: Risk score and defect probability of the seeded pull-request analysis: the real output
#: of ``RiskEngine.score`` over :func:`_analysis_signals` (see :func:`_risk_breakdown`),
#: not round numbers picked to look alarming.
DEMO_RISK_SCORE: Final[float] = 61.0
DEMO_ML_PROBABILITY: Final[float] = 0.61

#: Model name recorded on the LLM-derived rows. Matches the local Ollama default in
#: ``app.core.config.Settings.ollama_model`` so the demo tells a truthful story about
#: which model produced the text.
DEMO_LLM_MODEL: Final[str] = "qwen2.5-coder:3b"

#: Hosts a development database is allowed to live on. Anything else needs ``--force``.
LOCAL_DB_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "",
        "0.0.0.0",  # noqa: S104 - matched against a URL, not bound to
        "127.0.0.1",
        "::1",
        "codelens-db",
        "database",
        "db",
        "host.docker.internal",
        "localhost",
        "postgres",
        "postgresql",
    }
)

#: Host suffixes that are always local (compose/k8s service names, mDNS).
LOCAL_DB_HOST_SUFFIXES: Final[tuple[str, ...]] = (".local", ".localhost", ".internal")

#: Substrings in a database name that make the target look production-shaped.
PRODUCTION_DB_MARKERS: Final[tuple[str, ...]] = ("prod", "live", "staging")

#: Report order — foreign-key dependency order, the same order ``app.models`` uses.
TABLE_ORDER: Final[tuple[str, ...]] = (
    "organizations",
    "users",
    "github_installations",
    "risk_profiles",
    "repositories",
    "repository_versions",
    "files",
    "symbols",
    "relationships",
    "symbol_metrics",
    "file_metrics",
    "impact_analyses",
    "pull_requests",
    "analysis_jobs",
    "pr_analyses",
    "findings",
    "conversations",
    "messages",
    "webhook_events",
)


# ======================================================================================
# Small deterministic helpers
# ======================================================================================


def seed_uuid(label: str) -> uuid.UUID:
    """Return the stable UUID v5 primary key for a demo row.

    Args:
        label: A unique label for the row, e.g. ``"repository:owner/name"``.

    Returns:
        A deterministic UUID inside :data:`SEED_NAMESPACE`.

    """
    return uuid.uuid5(SEED_NAMESPACE, label)


def demo_sha(label: str) -> str:
    """Return a deterministic, plausible 40-character commit SHA.

    Args:
        label: A unique label for the commit, e.g. ``"voyage-api@main"``.

    Returns:
        Exactly 40 lowercase hex characters, which is what ``String(40)`` columns and
        every ``sha``-shaped API field expect.

    """
    return hashlib.sha1(label.encode("utf-8"), usedforsecurity=False).hexdigest()


def content_hash(label: str) -> str:
    """Return a deterministic 64-character sha256 digest for a file's contents."""
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def env_str(name: str, default: str) -> str:
    """Read a non-empty environment override, falling back to a documented default."""
    value = os.environ.get(name, "").strip()
    return value or default


def _clamp(value: float, low: float, high: float) -> float:
    """Constrain ``value`` to the inclusive ``[low, high]`` range."""
    return max(low, min(high, value))


# ======================================================================================
# The demo dataset
# ======================================================================================


@dataclass(frozen=True)
class FileSpec:
    """One source file in a demo snapshot."""

    path: str
    language: Language
    loc: int
    size_bytes: int
    is_test: bool = False


@dataclass(frozen=True)
class SymbolSpec:
    """One symbol in a demo snapshot.

    ``complexity`` drives both the symbol's own metrics row and its file's aggregate, so
    the hotspot ranking the dashboard shows is derived from the same numbers a real index
    would have produced rather than invented separately.

    ``parameters`` holds each parameter's **source text** (``"voyage: Voyage"``), which is
    exactly what ``codelens_analyzer``'s parsers emit and what ``Symbol.parameters`` is
    read back as by ``SymbolRead`` — a list of strings, not of ``{name, type}`` objects.
    A method's receiver (``self`` / ``cls``) is dropped, as the parsers drop it.
    """

    file_path: str
    name: str
    qualified_name: str
    type: SymbolType
    start_line: int
    end_line: int
    complexity: int
    signature: str | None = None
    docstring: str | None = None
    parent: str | None = None
    parameters: tuple[str, ...] = ()
    decorators: tuple[str, ...] = ()
    return_type: str | None = None
    is_exported: bool = True
    is_test: bool = False
    is_async: bool = False


@dataclass(frozen=True)
class EdgeSpec:
    """One dependency-graph edge in a demo snapshot.

    ``target`` names a symbol inside the same snapshot; leaving it ``None`` produces the
    unresolved edge shape (``resolved=False`` plus ``target_name``/``target_module``) that
    the real resolver emits for third-party and cross-service calls.
    """

    source: str
    type: RelationshipType
    target: str | None = None
    target_name: str | None = None
    target_module: str | None = None
    confidence: float = 1.0
    line: int | None = None


@dataclass(frozen=True)
class RepoSpec:
    """A demo repository and the single snapshot that is indexed for it."""

    key: str
    owner: str
    name: str
    github_repo_id: int
    primary_language: str
    default_branch: str
    is_private: bool
    description: str
    files: tuple[FileSpec, ...]
    symbols: tuple[SymbolSpec, ...]
    edges: tuple[EdgeSpec, ...]

    @property
    def full_name(self) -> str:
        """``owner/name``, the natural key the API connects repositories by."""
        return f"{self.owner}/{self.name}"

    @property
    def head_sha(self) -> str:
        """Deterministic commit SHA of the indexed snapshot."""
        return demo_sha(f"{self.full_name}@{self.default_branch}")


VOYAGE_API = RepoSpec(
    key="voyage-api",
    owner="northwind-marine",
    name="voyage-api",
    github_repo_id=900_100_001,
    primary_language="python",
    default_branch="main",
    is_private=True,
    description="Voyage planning and draft calculation service.",
    files=(
        FileSpec("src/api/voyage_controller.py", Language.PYTHON, 148, 5_120),
        FileSpec("src/services/voyage_service.py", Language.PYTHON, 226, 8_940),
        FileSpec("src/services/draft_service.py", Language.PYTHON, 312, 12_480),
        FileSpec("src/services/cargo_service.py", Language.PYTHON, 174, 6_310),
        FileSpec("src/models/voyage.py", Language.PYTHON, 96, 3_240),
        FileSpec("src/models/cargo.py", Language.PYTHON, 78, 2_610),
        FileSpec("src/core/config.py", Language.PYTHON, 64, 2_050),
        FileSpec("tests/test_draft_service.py", Language.PYTHON, 132, 4_480, is_test=True),
        FileSpec("README.md", Language.MARKDOWN, 42, 1_680),
    ),
    symbols=(
        SymbolSpec(
            file_path="src/api/voyage_controller.py",
            name="finalize_voyage_endpoint",
            qualified_name="api.voyage_controller.finalize_voyage_endpoint",
            type=SymbolType.API_ENDPOINT,
            start_line=44,
            end_line=79,
            complexity=6,
            signature=(
                "async def finalize_voyage_endpoint(voyage_id: UUID, " "payload: FinalizeRequest)"
            ),
            docstring="Close out a voyage and publish its final draft report.",
            parameters=("voyage_id: UUID", "payload: FinalizeRequest"),
            decorators=('router.post("/voyage/finalize")',),
            return_type="VoyageRead",
            is_async=True,
        ),
        SymbolSpec(
            file_path="src/api/voyage_controller.py",
            name="get_voyage",
            qualified_name="api.voyage_controller.get_voyage",
            type=SymbolType.API_ENDPOINT,
            start_line=82,
            end_line=104,
            complexity=3,
            signature="async def get_voyage(voyage_id: UUID)",
            docstring="Return one voyage with its current draft estimate.",
            parameters=("voyage_id: UUID",),
            decorators=('router.get("/voyage/{voyage_id}")',),
            return_type="VoyageRead",
            is_async=True,
        ),
        SymbolSpec(
            file_path="src/services/voyage_service.py",
            name="VoyageService",
            qualified_name="services.voyage_service.VoyageService",
            type=SymbolType.CLASS,
            start_line=28,
            end_line=226,
            complexity=3,
            signature="class VoyageService",
            docstring="Orchestrates voyage lifecycle: planning, loading, finalisation.",
        ),
        SymbolSpec(
            file_path="src/services/voyage_service.py",
            name="finalize_voyage",
            qualified_name="services.voyage_service.VoyageService.finalize_voyage",
            type=SymbolType.METHOD,
            start_line=103,
            end_line=126,
            complexity=11,
            signature=(
                "def finalize_voyage(self, voyage: Voyage, manifest: Manifest) -> VoyageReport"
            ),
            parent="services.voyage_service.VoyageService",
            parameters=("voyage: Voyage", "manifest: Manifest"),
            return_type="VoyageReport",
        ),
        SymbolSpec(
            file_path="src/services/voyage_service.py",
            name="estimate_arrival",
            qualified_name="services.voyage_service.VoyageService.estimate_arrival",
            type=SymbolType.METHOD,
            start_line=129,
            end_line=158,
            complexity=7,
            signature="def estimate_arrival(self, voyage: Voyage) -> datetime",
            docstring="Project an ETA from the current draft and the weather routing feed.",
            parent="services.voyage_service.VoyageService",
            parameters=("voyage: Voyage",),
            return_type="datetime",
        ),
        SymbolSpec(
            file_path="src/services/draft_service.py",
            name="DraftService",
            qualified_name="services.draft_service.DraftService",
            type=SymbolType.CLASS,
            start_line=24,
            end_line=312,
            complexity=2,
            signature="class DraftService",
            docstring="Draft, trim and stability calculations for a loaded vessel.",
        ),
        SymbolSpec(
            file_path="src/services/draft_service.py",
            name="calculate_draft",
            qualified_name="services.draft_service.DraftService.calculate_draft",
            type=SymbolType.METHOD,
            start_line=42,
            end_line=87,
            complexity=17,
            signature=(
                "def calculate_draft(self, displacement: float, density: float) -> DraftResult"
            ),
            docstring="Return the fore/aft draft for a displacement in a given water density.",
            parent="services.draft_service.DraftService",
            parameters=("displacement: float", "density: float"),
            return_type="DraftResult",
        ),
        SymbolSpec(
            file_path="src/services/draft_service.py",
            name="_apply_ballast",
            qualified_name="services.draft_service.DraftService._apply_ballast",
            type=SymbolType.METHOD,
            start_line=90,
            end_line=141,
            complexity=9,
            signature="def _apply_ballast(self, tanks: Sequence[Tank]) -> float",
            parent="services.draft_service.DraftService",
            parameters=("tanks: Sequence[Tank]",),
            return_type="float",
            is_exported=False,
        ),
        SymbolSpec(
            file_path="src/services/cargo_service.py",
            name="CargoService",
            qualified_name="services.cargo_service.CargoService",
            type=SymbolType.CLASS,
            start_line=21,
            end_line=174,
            complexity=2,
            signature="class CargoService",
            docstring="Manifest parsing and stowage checks.",
        ),
        SymbolSpec(
            file_path="src/services/cargo_service.py",
            name="load_manifest",
            qualified_name="services.cargo_service.CargoService.load_manifest",
            type=SymbolType.METHOD,
            start_line=55,
            end_line=118,
            complexity=12,
            signature="def load_manifest(self, path: str) -> Manifest",
            parent="services.cargo_service.CargoService",
            parameters=("path: str",),
            return_type="Manifest",
        ),
        SymbolSpec(
            file_path="src/models/voyage.py",
            name="Voyage",
            qualified_name="models.voyage.Voyage",
            type=SymbolType.CLASS,
            start_line=18,
            end_line=96,
            complexity=2,
            signature="class Voyage(BaseModel)",
            docstring="A planned or in-progress voyage.",
        ),
        SymbolSpec(
            file_path="src/models/cargo.py",
            name="Cargo",
            qualified_name="models.cargo.Cargo",
            type=SymbolType.CLASS,
            start_line=15,
            end_line=78,
            complexity=2,
            signature="class Cargo(BaseModel)",
            docstring="One stowed cargo parcel.",
        ),
        SymbolSpec(
            file_path="src/core/config.py",
            name="Settings",
            qualified_name="core.config.Settings",
            type=SymbolType.CLASS,
            start_line=12,
            end_line=58,
            complexity=1,
            signature="class Settings(BaseSettings)",
        ),
        SymbolSpec(
            file_path="src/core/config.py",
            name="get_settings",
            qualified_name="core.config.get_settings",
            type=SymbolType.FUNCTION,
            start_line=61,
            end_line=64,
            complexity=1,
            signature="def get_settings() -> Settings",
            decorators=("lru_cache",),
            return_type="Settings",
        ),
        SymbolSpec(
            file_path="tests/test_draft_service.py",
            name="test_calculate_draft_with_ballast",
            qualified_name="tests.test_draft_service.test_calculate_draft_with_ballast",
            type=SymbolType.FUNCTION,
            start_line=18,
            end_line=46,
            complexity=3,
            signature="def test_calculate_draft_with_ballast()",
            is_test=True,
        ),
        SymbolSpec(
            file_path="tests/test_draft_service.py",
            name="test_finalize_voyage_rejects_unknown_cargo",
            qualified_name="tests.test_draft_service.test_finalize_voyage_rejects_unknown_cargo",
            type=SymbolType.FUNCTION,
            start_line=49,
            end_line=77,
            complexity=4,
            signature="def test_finalize_voyage_rejects_unknown_cargo()",
            is_test=True,
        ),
    ),
    edges=(
        EdgeSpec(
            source="api.voyage_controller.finalize_voyage_endpoint",
            type=RelationshipType.CALLS,
            target="services.voyage_service.VoyageService.finalize_voyage",
            line=61,
        ),
        EdgeSpec(
            source="api.voyage_controller.get_voyage",
            type=RelationshipType.CALLS,
            target="services.voyage_service.VoyageService.estimate_arrival",
            line=92,
        ),
        EdgeSpec(
            source="api.voyage_controller.get_voyage",
            type=RelationshipType.CALLS,
            target="services.draft_service.DraftService.calculate_draft",
            line=96,
        ),
        EdgeSpec(
            source="services.voyage_service.VoyageService.finalize_voyage",
            type=RelationshipType.CALLS,
            target="services.draft_service.DraftService.calculate_draft",
            line=112,
        ),
        EdgeSpec(
            source="services.voyage_service.VoyageService.finalize_voyage",
            type=RelationshipType.CALLS,
            target="services.cargo_service.CargoService.load_manifest",
            line=118,
        ),
        EdgeSpec(
            source="services.voyage_service.VoyageService.estimate_arrival",
            type=RelationshipType.CALLS,
            target="services.draft_service.DraftService.calculate_draft",
            line=141,
        ),
        EdgeSpec(
            source="services.draft_service.DraftService.calculate_draft",
            type=RelationshipType.CALLS,
            target="services.draft_service.DraftService._apply_ballast",
            line=63,
        ),
        EdgeSpec(
            source="services.cargo_service.CargoService.load_manifest",
            type=RelationshipType.USES,
            target="models.cargo.Cargo",
            line=71,
        ),
        EdgeSpec(
            source="services.voyage_service.VoyageService",
            type=RelationshipType.IMPORTS,
            target="models.voyage.Voyage",
            line=14,
        ),
        EdgeSpec(
            source="services.draft_service.DraftService",
            type=RelationshipType.CALLS,
            target="core.config.get_settings",
            line=30,
        ),
        EdgeSpec(
            source="tests.test_draft_service.test_calculate_draft_with_ballast",
            type=RelationshipType.TESTS,
            target="services.draft_service.DraftService.calculate_draft",
            line=22,
        ),
        EdgeSpec(
            source="tests.test_draft_service.test_finalize_voyage_rejects_unknown_cargo",
            type=RelationshipType.TESTS,
            target="services.voyage_service.VoyageService.finalize_voyage",
            line=53,
        ),
        EdgeSpec(
            source="api.voyage_controller.finalize_voyage_endpoint",
            type=RelationshipType.EXPOSES,
            target_name="POST /voyage/finalize",
            target_module="http",
            line=44,
        ),
        EdgeSpec(
            source="api.voyage_controller.get_voyage",
            type=RelationshipType.EXPOSES,
            target_name="GET /voyage/{voyage_id}",
            target_module="http",
            line=82,
        ),
        EdgeSpec(
            source="services.draft_service.DraftService.calculate_draft",
            type=RelationshipType.CALLS,
            target_name="clip",
            target_module="numpy",
            confidence=0.6,
            line=71,
        ),
        EdgeSpec(
            source="services.cargo_service.CargoService.load_manifest",
            type=RelationshipType.CALLS,
            target_name="run",
            target_module="subprocess",
            confidence=0.8,
            line=88,
        ),
        EdgeSpec(
            source="models.voyage.Voyage",
            type=RelationshipType.EXTENDS,
            target_name="BaseModel",
            target_module="pydantic",
            confidence=0.9,
            line=18,
        ),
    ),
)

VOYAGE_WEB = RepoSpec(
    key="voyage-web",
    owner="northwind-marine",
    name="voyage-web",
    github_repo_id=900_100_002,
    primary_language="typescript",
    default_branch="main",
    is_private=False,
    description="Operations dashboard for the voyage planning service.",
    files=(
        FileSpec("src/pages/VoyageDashboard.tsx", Language.TSX, 184, 6_720),
        FileSpec("src/components/DraftPanel.tsx", Language.TSX, 126, 4_310),
        FileSpec("src/api/client.ts", Language.TYPESCRIPT, 148, 5_020),
        FileSpec("src/types/voyage.ts", Language.TYPESCRIPT, 72, 2_180),
        FileSpec("tests/VoyageDashboard.test.tsx", Language.TSX, 96, 3_240, is_test=True),
        FileSpec("package.json", Language.JSON, 48, 1_460),
    ),
    symbols=(
        SymbolSpec(
            file_path="src/pages/VoyageDashboard.tsx",
            name="VoyageDashboard",
            qualified_name="pages.VoyageDashboard.VoyageDashboard",
            type=SymbolType.FUNCTION,
            start_line=22,
            end_line=184,
            complexity=9,
            signature="export default function VoyageDashboard(): JSX.Element",
            docstring="Voyage list, draft panel and risk banner.",
            return_type="JSX.Element",
        ),
        SymbolSpec(
            file_path="src/components/DraftPanel.tsx",
            name="DraftPanelProps",
            qualified_name="components.DraftPanel.DraftPanelProps",
            type=SymbolType.INTERFACE,
            start_line=8,
            end_line=16,
            complexity=1,
            signature="export interface DraftPanelProps",
        ),
        SymbolSpec(
            file_path="src/components/DraftPanel.tsx",
            name="DraftPanel",
            qualified_name="components.DraftPanel.DraftPanel",
            type=SymbolType.FUNCTION,
            start_line=18,
            end_line=126,
            complexity=6,
            signature="export function DraftPanel(props: DraftPanelProps): JSX.Element",
            parameters=("props: DraftPanelProps",),
            return_type="JSX.Element",
        ),
        SymbolSpec(
            file_path="src/api/client.ts",
            name="client",
            qualified_name="api.client",
            type=SymbolType.MODULE,
            start_line=1,
            end_line=148,
            complexity=1,
            signature="module api.client",
        ),
        SymbolSpec(
            file_path="src/api/client.ts",
            name="API_BASE_URL",
            qualified_name="api.client.API_BASE_URL",
            type=SymbolType.CONSTANT,
            start_line=12,
            end_line=12,
            complexity=1,
            signature="const API_BASE_URL: string",
        ),
        SymbolSpec(
            file_path="src/api/client.ts",
            name="fetchVoyage",
            qualified_name="api.client.fetchVoyage",
            type=SymbolType.FUNCTION,
            start_line=34,
            end_line=62,
            complexity=4,
            signature="export async function fetchVoyage(id: string): Promise<Voyage>",
            parameters=("id: string",),
            return_type="Promise<Voyage>",
            is_async=True,
        ),
        SymbolSpec(
            file_path="src/api/client.ts",
            name="finalizeVoyage",
            qualified_name="api.client.finalizeVoyage",
            type=SymbolType.FUNCTION,
            start_line=65,
            end_line=104,
            complexity=6,
            signature="export async function finalizeVoyage(id: string): Promise<VoyageReport>",
            parameters=("id: string",),
            return_type="Promise<VoyageReport>",
            is_async=True,
        ),
        SymbolSpec(
            file_path="src/types/voyage.ts",
            name="Voyage",
            qualified_name="types.voyage.Voyage",
            type=SymbolType.INTERFACE,
            start_line=10,
            end_line=44,
            complexity=1,
            signature="export interface Voyage",
        ),
        SymbolSpec(
            file_path="src/types/voyage.ts",
            name="VoyageStatus",
            qualified_name="types.voyage.VoyageStatus",
            type=SymbolType.TYPE_ALIAS,
            start_line=47,
            end_line=52,
            complexity=1,
            signature='export type VoyageStatus = "planned" | "loading" | "at_sea" | "closed"',
        ),
        SymbolSpec(
            file_path="tests/VoyageDashboard.test.tsx",
            name="renders_voyage_summary",
            qualified_name="tests.VoyageDashboard.renders_voyage_summary",
            type=SymbolType.FUNCTION,
            start_line=12,
            end_line=46,
            complexity=3,
            signature='it("renders the voyage summary", async () => {})',
            is_test=True,
        ),
    ),
    edges=(
        EdgeSpec(
            source="pages.VoyageDashboard.VoyageDashboard",
            type=RelationshipType.CALLS,
            target="api.client.fetchVoyage",
            line=48,
        ),
        EdgeSpec(
            source="pages.VoyageDashboard.VoyageDashboard",
            type=RelationshipType.USES,
            target="components.DraftPanel.DraftPanel",
            line=112,
        ),
        EdgeSpec(
            source="components.DraftPanel.DraftPanel",
            type=RelationshipType.IMPLEMENTS,
            target="components.DraftPanel.DraftPanelProps",
            line=18,
        ),
        EdgeSpec(
            source="api.client",
            type=RelationshipType.DEFINES,
            target="api.client.fetchVoyage",
            line=34,
        ),
        EdgeSpec(
            source="api.client",
            type=RelationshipType.DEFINES,
            target="api.client.finalizeVoyage",
            line=65,
        ),
        EdgeSpec(
            source="api.client.fetchVoyage",
            type=RelationshipType.IMPORTS,
            target="types.voyage.Voyage",
            line=3,
        ),
        EdgeSpec(
            source="api.client.fetchVoyage",
            type=RelationshipType.USES,
            target="api.client.API_BASE_URL",
            line=36,
        ),
        EdgeSpec(
            source="tests.VoyageDashboard.renders_voyage_summary",
            type=RelationshipType.TESTS,
            target="pages.VoyageDashboard.VoyageDashboard",
            line=14,
        ),
        EdgeSpec(
            source="api.client.finalizeVoyage",
            type=RelationshipType.CALLS,
            target_name="POST /voyage/finalize",
            target_module="northwind-marine/voyage-api",
            confidence=0.7,
            line=71,
        ),
    ),
)

REPO_SPECS: Final[tuple[RepoSpec, ...]] = (VOYAGE_API, VOYAGE_WEB)

#: The riskiest symbol in the demo — root of the impact analysis, subject of the
#: breaking-change finding and of the seeded assistant conversation.
HOT_SYMBOL: Final[str] = "services.draft_service.DraftService.calculate_draft"


# ======================================================================================
# Run-time bookkeeping
# ======================================================================================


@dataclass
class TableCounts:
    """Per-table tally rendered in the closing report."""

    created: int = 0
    existing: int = 0
    deleted: int = 0


class SeedReport:
    """Collects created / already-present / deleted row counts per table."""

    def __init__(self) -> None:
        self._tables: dict[str, TableCounts] = {}

    def record(self, table: str, *, created: bool) -> None:
        """Tally one row as either newly created or already present."""
        counts = self._tables.setdefault(table, TableCounts())
        if created:
            counts.created += 1
        else:
            counts.existing += 1

    def record_deleted(self, table: str, count: int) -> None:
        """Tally rows removed by ``--reset``."""
        self._tables.setdefault(table, TableCounts()).deleted += count

    @property
    def created(self) -> int:
        """Total rows created across every table."""
        return sum(counts.created for counts in self._tables.values())

    @property
    def existing(self) -> int:
        """Total rows that were already present."""
        return sum(counts.existing for counts in self._tables.values())

    @property
    def deleted(self) -> int:
        """Total rows deleted by ``--reset``."""
        return sum(counts.deleted for counts in self._tables.values())

    def as_dict(self) -> dict[str, dict[str, int]]:
        """Return the tally as plain data, for logging and tests."""
        return {
            table: {
                "created": counts.created,
                "existing": counts.existing,
                "deleted": counts.deleted,
            }
            for table, counts in self._tables.items()
        }

    def render(self) -> str:
        """Render the tally as an aligned, human-readable table."""
        ordered = [table for table in TABLE_ORDER if table in self._tables]
        ordered += sorted(table for table in self._tables if table not in TABLE_ORDER)
        width = max((len(table) for table in ordered), default=5)
        lines = [f"{'table'.ljust(width)}  created  existing  deleted", "-" * (width + 27)]
        for table in ordered:
            counts = self._tables[table]
            lines.append(
                f"{table.ljust(width)}  {counts.created:>7}  {counts.existing:>8}  "
                f"{counts.deleted:>7}"
            )
        lines.append("-" * (width + 27))
        lines.append(
            f"{'total'.ljust(width)}  {self.created:>7}  {self.existing:>8}  {self.deleted:>7}"
        )
        return "\n".join(lines)


@dataclass
class Credential:
    """A demo login, and whether this run is the one that created it."""

    email: str
    password: str
    role: UserRole
    created: bool = False


@dataclass
class SeedContext:
    """Ids resolved by earlier phases and consumed by later ones.

    Every phase runs in its own transaction, so nothing here is a live ORM object: only
    primary keys and the single run timestamp cross a phase boundary.
    """

    now: datetime
    organization_id: uuid.UUID | None = None
    risk_profile_id: uuid.UUID | None = None
    installation_id: uuid.UUID | None = None
    admin_user_id: uuid.UUID | None = None
    viewer_user_id: uuid.UUID | None = None
    repository_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    version_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    file_ids: dict[str, dict[str, uuid.UUID]] = field(default_factory=dict)
    symbol_ids: dict[str, dict[str, uuid.UUID]] = field(default_factory=dict)
    pull_request_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    job_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    pr_analysis_id: uuid.UUID | None = None

    def require(self, value: uuid.UUID | None, what: str) -> uuid.UUID:
        """Return ``value``, or fail loudly when an earlier phase did not set it."""
        if value is None:  # pragma: no cover - defensive; phases run in order
            raise RuntimeError(f"seed phase ordering error: {what} has not been created yet")
        return value


# ======================================================================================
# Get-or-create
# ======================================================================================


def _get_or_create(
    db: Session,
    report: SeedReport,
    model: type[ModelT],
    *,
    match: dict[str, Any],
    values: dict[str, Any] | None = None,
) -> tuple[ModelT, bool]:
    """Return the row identified by its natural key, creating it only if absent.

    This is the whole idempotency story. ``match`` must be the *natural* key — an email, a
    slug, ``(repository, github id)``, ``(version, path)`` — never a primary key, so a row
    the application itself created is recognised as the same demo row and left alone.

    Args:
        db: Open session; the caller owns the transaction.
        report: Tally to record the created/existing outcome on.
        model: The mapped class to look up.
        match: Column/value pairs forming the natural key. Also applied to a new row.
        values: Extra column values used only when the row has to be created.

    Returns:
        ``(instance, created)`` where ``created`` is ``True`` only when this call
        inserted the row.

    """
    existing = db.execute(select(model).filter_by(**match).limit(1)).scalars().first()
    if existing is not None:
        report.record(model.__tablename__, created=False)
        return existing, False

    instance = model(**{**match, **(values or {})})
    db.add(instance)
    db.flush()
    report.record(model.__tablename__, created=True)
    return instance, True


# ======================================================================================
# Phase 1 — tenant: organization, risk profile, users, installation
# ======================================================================================


def _seed_tenant(
    db: Session,
    ctx: SeedContext,
    report: SeedReport,
    admin: Credential,
    viewer: Credential,
) -> None:
    """Create the demo organization, its risk profile, its users and its installation."""
    organization, _ = _get_or_create(
        db,
        report,
        Organization,
        match={"slug": ORG_SLUG},
        values={
            "id": seed_uuid(f"organization:{ORG_SLUG}"),
            "name": ORG_NAME,
            "github_login": ORG_GITHUB_LOGIN,
            "plan": "team",
            "settings": {
                "auto_analyze_prs": True,
                "min_severity_to_publish": settings.min_severity_to_publish,
                "max_inline_comments": settings.max_inline_comments,
            },
        },
    )
    ctx.organization_id = organization.id

    profile, _ = _get_or_create(
        db,
        report,
        RiskProfile,
        match={"organization_id": organization.id, "name": "Northwind balanced"},
        values={
            "id": seed_uuid("risk_profile:northwind-balanced"),
            "is_default": True,
            "weights": dict(DEMO_WEIGHTS),
            "thresholds": dict(DEMO_THRESHOLDS),
        },
    )
    ctx.risk_profile_id = profile.id

    admin_user, admin_created = _get_or_create(
        db,
        report,
        User,
        match={"email": admin.email},
        values={
            "id": seed_uuid(f"user:{admin.email}"),
            "organization_id": organization.id,
            "hashed_password": hash_password(admin.password),
            "full_name": "Ada Kessler",
            "role": admin.role,
            "github_login": "akessler",
            "avatar_url": "https://avatars.githubusercontent.com/u/1024?v=4",
            "is_active": True,
            "last_login_at": ctx.now - timedelta(hours=3),
        },
    )
    admin.created = admin_created
    ctx.admin_user_id = admin_user.id

    viewer_user, viewer_created = _get_or_create(
        db,
        report,
        User,
        match={"email": viewer.email},
        values={
            "id": seed_uuid(f"user:{viewer.email}"),
            "organization_id": organization.id,
            "hashed_password": hash_password(viewer.password),
            "full_name": "Ravi Menon",
            "role": viewer.role,
            "github_login": "rmenon",
            "avatar_url": "https://avatars.githubusercontent.com/u/2048?v=4",
            "is_active": True,
            "last_login_at": ctx.now - timedelta(days=1, hours=4),
        },
    )
    viewer.created = viewer_created
    ctx.viewer_user_id = viewer_user.id

    installation, _ = _get_or_create(
        db,
        report,
        GitHubInstallation,
        match={"installation_id": INSTALLATION_GITHUB_ID},
        values={
            "id": seed_uuid(f"installation:{INSTALLATION_GITHUB_ID}"),
            "organization_id": organization.id,
            "account_login": ORG_GITHUB_LOGIN,
            "account_id": INSTALLATION_ACCOUNT_ID,
            "account_type": "Organization",
            "target_type": "Organization",
            "permissions": {
                "checks": "write",
                "contents": "read",
                "metadata": "read",
                "pull_requests": "write",
            },
            "events": ["pull_request", "push", "installation", "installation_repositories"],
            "repository_selection": "selected",
        },
    )
    ctx.installation_id = installation.id


# ======================================================================================
# Phase 2 — repositories
# ======================================================================================


def _seed_repositories(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Connect the two demo repositories to the organization and its installation."""
    organization_id = ctx.require(ctx.organization_id, "organization")
    for spec in REPO_SPECS:
        repository, _ = _get_or_create(
            db,
            report,
            Repository,
            match={"organization_id": organization_id, "github_repo_id": spec.github_repo_id},
            values={
                "id": seed_uuid(f"repository:{spec.full_name}"),
                "installation_id": ctx.installation_id,
                "full_name": spec.full_name,
                "name": spec.name,
                "owner": spec.owner,
                "default_branch": spec.default_branch,
                "is_private": spec.is_private,
                "clone_url": f"https://github.com/{spec.full_name}.git",
                "html_url": f"https://github.com/{spec.full_name}",
                "primary_language": spec.primary_language,
                "is_active": True,
                "analysis_enabled": True,
                "last_indexed_at": ctx.now - timedelta(hours=2),
                "last_indexed_sha": spec.head_sha,
                "risk_profile_id": ctx.risk_profile_id,
                "settings": {"description": spec.description, "analyze_draft_prs": False},
            },
        )
        ctx.repository_ids[spec.key] = repository.id


# ======================================================================================
# Phase 3 — one indexed snapshot per repository
# ======================================================================================


def _seed_snapshot(
    db: Session,
    ctx: SeedContext,
    report: SeedReport,
    spec: RepoSpec,
    rng: random.Random,
) -> None:
    """Create the indexed version, its files, symbols, edges and metric rows.

    Fan-in and fan-out are derived from the resolved edges of this very snapshot, exactly
    as the indexer derives them, so the graph, the metrics and the hotspot ranking the
    dashboard shows all agree with one another.
    """
    repository_id = ctx.require(ctx.repository_ids.get(spec.key), f"repository {spec.key}")

    version, _ = _get_or_create(
        db,
        report,
        RepositoryVersion,
        match={"repository_id": repository_id, "commit_sha": spec.head_sha},
        values={
            "id": seed_uuid(f"version:{spec.full_name}@{spec.head_sha}"),
            "branch": spec.default_branch,
            "status": RepositoryVersionStatus.INDEXED,
            "is_baseline": True,
            "file_count": len(spec.files),
            "symbol_count": len(spec.symbols),
            "relationship_count": len(spec.edges),
            "indexed_at": ctx.now - timedelta(hours=2),
            "duration_ms": 184_500 if spec.key == VOYAGE_API.key else 96_300,
        },
    )
    ctx.version_ids[spec.key] = version.id

    # ------------------------------------------------------------------------ files ----
    file_ids: dict[str, uuid.UUID] = {}
    for file_spec in spec.files:
        file_row, _ = _get_or_create(
            db,
            report,
            File,
            match={"repository_version_id": version.id, "path": file_spec.path},
            values={
                "id": seed_uuid(f"file:{spec.full_name}:{file_spec.path}"),
                "language": file_spec.language,
                "content_hash": content_hash(f"{spec.full_name}:{file_spec.path}"),
                "size_bytes": file_spec.size_bytes,
                "loc": file_spec.loc,
                "is_test": file_spec.is_test,
                "is_generated": False,
                "is_vendored": False,
            },
        )
        file_ids[file_spec.path] = file_row.id
    ctx.file_ids[spec.key] = file_ids

    # ---------------------------------------------------------------------- symbols ----
    symbol_ids: dict[str, uuid.UUID] = {}
    language_by_path = {file_spec.path: file_spec.language for file_spec in spec.files}
    for symbol_spec in spec.symbols:
        parent_id = symbol_ids.get(symbol_spec.parent) if symbol_spec.parent else None
        symbol_row, _ = _get_or_create(
            db,
            report,
            Symbol,
            match={
                "repository_version_id": version.id,
                "qualified_name": symbol_spec.qualified_name,
            },
            values={
                "id": seed_uuid(f"symbol:{spec.full_name}:{symbol_spec.qualified_name}"),
                "file_id": file_ids[symbol_spec.file_path],
                "name": symbol_spec.name,
                "type": symbol_spec.type,
                "language": language_by_path[symbol_spec.file_path],
                "signature": symbol_spec.signature,
                "start_line": symbol_spec.start_line,
                "end_line": symbol_spec.end_line,
                "start_byte": symbol_spec.start_line * 32,
                "end_byte": symbol_spec.end_line * 32,
                "parent_symbol_id": parent_id,
                "docstring": symbol_spec.docstring,
                "is_exported": symbol_spec.is_exported,
                "is_test": symbol_spec.is_test,
                "is_async": symbol_spec.is_async,
                "decorators": list(symbol_spec.decorators),
                "parameters": list(symbol_spec.parameters),
                "return_type": symbol_spec.return_type,
                "body_fingerprint": content_hash(f"body:{symbol_spec.qualified_name}"),
            },
        )
        symbol_ids[symbol_spec.qualified_name] = symbol_row.id
    ctx.symbol_ids[spec.key] = symbol_ids

    # ---------------------------------------------------------------- relationships ----
    fan_out: dict[str, int] = {symbol.qualified_name: 0 for symbol in spec.symbols}
    fan_in: dict[str, int] = {symbol.qualified_name: 0 for symbol in spec.symbols}
    for edge in spec.edges:
        resolved = edge.target is not None
        target_id = symbol_ids.get(edge.target) if edge.target else None
        source_file = _file_of(spec, edge.source)
        target_file = _file_of(spec, edge.target) if edge.target else None
        target_name = edge.target_name
        if target_name is None and edge.target is not None:
            target_name = edge.target.rsplit(".", 1)[-1]
        _get_or_create(
            db,
            report,
            Relationship,
            match={
                "repository_version_id": version.id,
                "source_symbol_id": symbol_ids[edge.source],
                "target_symbol_id": target_id,
                "type": edge.type,
                "target_name": target_name,
            },
            values={
                "id": seed_uuid(
                    f"edge:{spec.full_name}:{edge.source}:{edge.type.value}:"
                    f"{edge.target or edge.target_name}"
                ),
                "target_module": edge.target_module,
                "resolved": resolved,
                "confidence": edge.confidence,
                "source_file_id": file_ids[source_file] if source_file else None,
                "target_file_id": file_ids[target_file] if target_file else None,
                "line": edge.line,
            },
        )
        fan_out[edge.source] = fan_out.get(edge.source, 0) + 1
        if resolved and edge.target is not None:
            fan_in[edge.target] = fan_in.get(edge.target, 0) + 1

    # ---------------------------------------------------------------- symbol metrics ----
    for symbol_spec in spec.symbols:
        loc = max(symbol_spec.end_line - symbol_spec.start_line + 1, 1)
        symbol_fan_in = fan_in.get(symbol_spec.qualified_name, 0)
        symbol_fan_out = fan_out.get(symbol_spec.qualified_name, 0)
        degree = symbol_fan_in + symbol_fan_out
        maintainability = _clamp(
            100.0 - symbol_spec.complexity * 3.1 - loc * 0.18 + rng.uniform(-4.0, 4.0),
            5.0,
            100.0,
        )
        _get_or_create(
            db,
            report,
            SymbolMetrics,
            match={"symbol_id": symbol_ids[symbol_spec.qualified_name]},
            values={
                "id": seed_uuid(f"symbol_metrics:{spec.full_name}:{symbol_spec.qualified_name}"),
                "cyclomatic_complexity": symbol_spec.complexity,
                "cognitive_complexity": int(symbol_spec.complexity * 1.4) + rng.randint(0, 3),
                "loc": loc,
                "parameter_count": len(symbol_spec.parameters),
                "max_nesting_depth": min(1 + symbol_spec.complexity // 4, 6),
                "fan_in": symbol_fan_in,
                "fan_out": symbol_fan_out,
                "instability": round(symbol_fan_out / degree, 3) if degree else 0.0,
                "maintainability_index": round(maintainability, 1),
            },
        )

    # ------------------------------------------------------------------ file metrics ----
    for file_spec in spec.files:
        in_file = [s for s in spec.symbols if s.file_path == file_spec.path]
        complexity = sum(symbol.complexity for symbol in in_file)
        file_fan_in = sum(fan_in.get(symbol.qualified_name, 0) for symbol in in_file)
        file_fan_out = sum(fan_out.get(symbol.qualified_name, 0) for symbol in in_file)
        churn_30d = rng.randint(0, 180)
        churn_90d = churn_30d + rng.randint(40, 620)
        hotspot = _clamp(
            complexity * 1.8 + churn_90d * 0.02 + file_fan_in * 2.5,
            0.0,
            100.0,
        )
        _get_or_create(
            db,
            report,
            FileMetrics,
            match={"file_id": file_ids[file_spec.path]},
            values={
                "id": seed_uuid(f"file_metrics:{spec.full_name}:{file_spec.path}"),
                "loc": file_spec.loc,
                "complexity": complexity,
                "fan_in": file_fan_in,
                "fan_out": file_fan_out,
                "commit_count": rng.randint(8, 220),
                "churn_30d": churn_30d,
                "churn_90d": churn_90d,
                "author_count": rng.randint(1, 9),
                "last_modified_at": ctx.now - timedelta(days=rng.randint(0, 45)),
                "hotspot_score": round(hotspot, 1),
            },
        )


def _file_of(spec: RepoSpec, qualified_name: str | None) -> str | None:
    """Return the file path a symbol lives in, or ``None`` when it is not in the snapshot."""
    if qualified_name is None:
        return None
    for symbol in spec.symbols:
        if symbol.qualified_name == qualified_name:
            return symbol.file_path
    return None


# ======================================================================================
# Phase 4 — cached blast radius
# ======================================================================================


def _impact_graph(ctx: SeedContext) -> dict[str, Any]:
    """Build the ``GraphResponse``-shaped payload stored on the impact and PR analysis.

    Node ids use :func:`app.repositories.symbol.symbol_node_id`, the same
    ``"{file_path}::{qualified_name}"`` format the graph API and the frontend use, so the
    stored graph renders without any translation.
    """
    spec = VOYAGE_API
    # ``{qualified_name: (depth, is_changed, risk)}`` for the root and every symbol the
    # backwards walk from it reaches. The depths are exactly what
    # ``RelationshipRepo.dependents`` returns over the seeded edges - 4 direct dependents
    # and 2 more at the second hop - so the stored graph and a live traversal agree.
    interesting = {
        HOT_SYMBOL: (0, True, 92.0),
        "services.voyage_service.VoyageService.finalize_voyage": (1, False, 74.0),
        "services.voyage_service.VoyageService.estimate_arrival": (1, False, 58.0),
        "api.voyage_controller.get_voyage": (1, False, 66.0),
        "tests.test_draft_service.test_calculate_draft_with_ballast": (1, False, 12.0),
        "api.voyage_controller.finalize_voyage_endpoint": (2, False, 61.0),
        "tests.test_draft_service.test_finalize_voyage_rejects_unknown_cargo": (2, False, 9.0),
    }
    by_name = {symbol.qualified_name: symbol for symbol in spec.symbols}
    language_by_path = {file_spec.path: file_spec.language for file_spec in spec.files}

    nodes: list[dict[str, Any]] = []
    for qualified_name, (depth, changed, risk) in interesting.items():
        symbol = by_name[qualified_name]
        nodes.append(
            {
                "id": symbol_node_id(symbol.file_path, qualified_name),
                "label": symbol.name,
                "qualified_name": qualified_name,
                "type": symbol.type.value,
                "file_path": symbol.file_path,
                "language": language_by_path[symbol.file_path].value,
                "loc": max(symbol.end_line - symbol.start_line + 1, 1),
                "complexity": symbol.complexity,
                "fan_in": sum(1 for edge in spec.edges if edge.target == qualified_name),
                "fan_out": sum(1 for edge in spec.edges if edge.source == qualified_name),
                "is_changed": changed,
                "is_impacted": depth > 0,
                "depth": depth,
                "risk": risk,
            }
        )

    edges: list[dict[str, Any]] = []
    for edge in spec.edges:
        if edge.target not in interesting or edge.source not in interesting:
            continue
        source_file = _file_of(spec, edge.source)
        target_file = _file_of(spec, edge.target)
        if source_file is None or target_file is None:  # pragma: no cover - defensive
            continue
        source_id = symbol_node_id(source_file, edge.source)
        target_id = symbol_node_id(target_file, edge.target)
        edges.append(
            {
                "id": f"{source_id}->{target_id}:{edge.type.value}",
                "source": source_id,
                "target": target_id,
                "type": edge.type.value,
                "confidence": edge.confidence,
                "line": edge.line,
            }
        )

    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "max_depth": max(depth for depth, _, _ in interesting.values()),
            "cycle_count": 0,
        },
        "truncated": False,
    }


def _seed_impact(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Store the cached blast radius of the riskiest symbol.

    Every counter below is what ``app.services.analysis.impact.compute_impact`` would
    produce from the seeded edges: 4 direct dependents, 2 at the second hop, 2 of the 6
    reached symbols are endpoints and 2 are tests, and
    ``blast_radius = direct + indirect + apis * 2 + tests`` gives 12. ``risk_level`` is the
    impact module's own coarse band (``100 * blast_radius / 200`` -> 6/100 -> low), which is
    deliberately *not* the pull-request verdict - that comes from the risk engine and is
    ``high``. Do not "fix" the two to agree; they measure different things.
    """
    repository_id = ctx.require(ctx.repository_ids.get(VOYAGE_API.key), "voyage-api repository")
    version_id = ctx.require(ctx.version_ids.get(VOYAGE_API.key), "voyage-api version")
    symbol_id = ctx.symbol_ids.get(VOYAGE_API.key, {}).get(HOT_SYMBOL)

    _get_or_create(
        db,
        report,
        ImpactAnalysis,
        match={
            "repository_id": repository_id,
            "repository_version_id": version_id,
            "root_qualified_name": HOT_SYMBOL,
        },
        values={
            "id": seed_uuid(f"impact:{VOYAGE_API.full_name}:{HOT_SYMBOL}"),
            "root_symbol_id": symbol_id,
            "direct_dependents": 4,
            "indirect_dependents": 2,
            "max_depth": 2,
            "files_affected": 4,
            "apis_affected": 2,
            "tests_affected": 2,
            "blast_radius": 12,
            "risk_level": RiskLevel.LOW,
            "graph": _impact_graph(ctx),
        },
    )


# ======================================================================================
# Phase 5 — pull requests
# ======================================================================================


def _pull_request_specs(ctx: SeedContext) -> list[dict[str, Any]]:
    """Return the three demo pull requests: one open, one merged, one closed."""
    return [
        {
            "key": "pr-142",
            "repo": VOYAGE_API.key,
            "github_pr_id": 1_842_100_142,
            "number": 142,
            "title": "Correct ballast displacement in calculate_draft()",
            "body": (
                "Salt-water density was applied twice for ballasted voyages, so the "
                "reported draft came out ~0.4 m shallow.\n\n"
                "* recompute displacement once, in `_apply_ballast`\n"
                "* drop the now-unused `ballast` argument from `calculate_draft`\n"
                "* widen the manifest loader to accept the 2026 schema\n"
            ),
            "author_login": "akessler",
            "author_avatar_url": "https://avatars.githubusercontent.com/u/1024?v=4",
            "base_ref": "main",
            "head_ref": "fix/ballast-displacement",
            "base_sha": VOYAGE_API.head_sha,
            "head_sha": demo_sha(f"{VOYAGE_API.full_name}@pr-142-head"),
            "status": PullRequestStatus.OPEN,
            "is_draft": False,
            "additions": 184,
            "deletions": 43,
            "changed_files": 6,
            "opened_at": ctx.now - timedelta(days=2, hours=6),
            "closed_at": None,
            "merged_at": None,
        },
        {
            "key": "pr-139",
            "repo": VOYAGE_API.key,
            "github_pr_id": 1_842_100_139,
            "number": 139,
            "title": "Validate cargo manifests before stowage",
            "body": "Reject manifests whose parcel weights do not sum to the declared total.\n",
            "author_login": "rmenon",
            "author_avatar_url": "https://avatars.githubusercontent.com/u/2048?v=4",
            "base_ref": "main",
            "head_ref": "feat/manifest-validation",
            "base_sha": demo_sha(f"{VOYAGE_API.full_name}@pr-139-base"),
            "head_sha": demo_sha(f"{VOYAGE_API.full_name}@pr-139-head"),
            "status": PullRequestStatus.MERGED,
            "is_draft": False,
            "additions": 96,
            "deletions": 12,
            "changed_files": 3,
            "opened_at": ctx.now - timedelta(days=9),
            "closed_at": ctx.now - timedelta(days=6),
            "merged_at": ctx.now - timedelta(days=6),
        },
        {
            "key": "pr-37",
            "repo": VOYAGE_WEB.key,
            "github_pr_id": 1_842_200_037,
            "number": 37,
            "title": "Bump vite to 6.0 and drop the legacy dev proxy",
            "body": "Closed in favour of the batched dependency update in #41.\n",
            "author_login": "dependabot[bot]",
            "author_avatar_url": "https://avatars.githubusercontent.com/in/29110?v=4",
            "base_ref": "main",
            "head_ref": "dependabot/npm_and_yarn/vite-6.0.0",
            "base_sha": VOYAGE_WEB.head_sha,
            "head_sha": demo_sha(f"{VOYAGE_WEB.full_name}@pr-37-head"),
            "status": PullRequestStatus.CLOSED,
            "is_draft": False,
            "additions": 412,
            "deletions": 388,
            "changed_files": 11,
            "opened_at": ctx.now - timedelta(days=4),
            "closed_at": ctx.now - timedelta(hours=14),
            "merged_at": None,
        },
    ]


def _seed_pull_requests(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Mirror three pull requests in three different states."""
    for pr_spec in _pull_request_specs(ctx):
        repo_key = str(pr_spec["repo"])
        repository_id = ctx.require(ctx.repository_ids.get(repo_key), f"repository {repo_key}")
        full_name = next(spec.full_name for spec in REPO_SPECS if spec.key == repo_key)
        number = int(pr_spec["number"])
        pull_request, _ = _get_or_create(
            db,
            report,
            PullRequest,
            match={"repository_id": repository_id, "github_pr_id": pr_spec["github_pr_id"]},
            values={
                "id": seed_uuid(f"pull_request:{full_name}#{number}"),
                "number": number,
                "title": pr_spec["title"],
                "body": pr_spec["body"],
                "author_login": pr_spec["author_login"],
                "author_avatar_url": pr_spec["author_avatar_url"],
                "base_ref": pr_spec["base_ref"],
                "head_ref": pr_spec["head_ref"],
                "base_sha": pr_spec["base_sha"],
                "head_sha": pr_spec["head_sha"],
                "status": pr_spec["status"],
                "is_draft": pr_spec["is_draft"],
                "additions": pr_spec["additions"],
                "deletions": pr_spec["deletions"],
                "changed_files": pr_spec["changed_files"],
                "html_url": f"https://github.com/{full_name}/pull/{number}",
                "opened_at": pr_spec["opened_at"],
                "closed_at": pr_spec["closed_at"],
                "merged_at": pr_spec["merged_at"],
            },
        )
        ctx.pull_request_ids[str(pr_spec["key"])] = pull_request.id


# ======================================================================================
# Phase 6 — analysis jobs
# ======================================================================================


def _stage_timeline(started: datetime, stages: Sequence[tuple[JobStatus, int]]) -> list[Any]:
    """Render an append-only ``analysis_jobs.stages`` timeline.

    Args:
        started: When the first stage began.
        stages: ``(stage, duration_seconds)`` pairs in execution order.

    Returns:
        The list of ``{stage, status, started_at, finished_at}`` records the progress UI
        renders.

    """
    timeline: list[Any] = []
    cursor = started
    for stage, seconds in stages:
        finished = cursor + timedelta(seconds=seconds)
        timeline.append(
            {
                "stage": stage.value,
                "status": "completed",
                "started_at": cursor.isoformat(),
                "finished_at": finished.isoformat(),
            }
        )
        cursor = finished
    return timeline


def _seed_jobs(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Create three completed jobs and one failed one.

    ``idempotency_key`` is built with the production
    :func:`app.workers.idempotency.build_idempotency_key`, so a demo user who presses
    "Re-analyse" on a seeded commit collapses onto the seeded job instead of queueing a
    duplicate — which is exactly the behaviour the real system has.
    """
    index_stages = (
        (JobStatus.CLONING, 21),
        (JobStatus.PARSING, 74),
        (JobStatus.GRAPH_BUILDING, 38),
        (JobStatus.INDEXING, 45),
    )
    analysis_stages = (
        (JobStatus.CLONING, 6),
        (JobStatus.DIFFING, 3),
        (JobStatus.PARSING, 9),
        (JobStatus.STATIC_ANALYSIS, 11),
        (JobStatus.RISK_ANALYSIS, 2),
        (JobStatus.AI_REASONING, 9),
        (JobStatus.PUBLISHING, 2),
    )

    for spec in REPO_SPECS:
        repository_id = ctx.require(ctx.repository_ids.get(spec.key), f"repository {spec.key}")
        started = ctx.now - timedelta(hours=2, minutes=4)
        duration_ms = 184_500 if spec.key == VOYAGE_API.key else 96_300
        job, _ = _get_or_create(
            db,
            report,
            AnalysisJob,
            match={
                "idempotency_key": build_idempotency_key(
                    JobType.REPOSITORY_INDEX, repository_id, spec.head_sha
                )
            },
            values={
                "id": seed_uuid(f"job:index:{spec.full_name}"),
                "repository_id": repository_id,
                "repository_version_id": ctx.version_ids.get(spec.key),
                "job_type": JobType.REPOSITORY_INDEX,
                "status": JobStatus.COMPLETED,
                "commit_sha": spec.head_sha,
                "attempt": 1,
                "max_attempts": 3,
                "celery_task_id": str(seed_uuid(f"celery:index:{spec.full_name}")),
                "progress": 100,
                "stage": JobStatus.COMPLETED.value,
                "stages": _stage_timeline(started, index_stages),
                "queued_at": started - timedelta(seconds=9),
                "started_at": started,
                "completed_at": started + timedelta(milliseconds=duration_ms),
                "duration_ms": duration_ms,
            },
        )
        ctx.job_ids[f"index:{spec.key}"] = job.id

    # -------------------------------------------------- the completed PR analysis job ----
    pr_specs = {str(spec["key"]): spec for spec in _pull_request_specs(ctx)}
    open_pr = pr_specs["pr-142"]
    api_repo_id = ctx.require(ctx.repository_ids.get(VOYAGE_API.key), "voyage-api repository")
    analysis_started = ctx.now - timedelta(hours=1, minutes=52)
    job, _ = _get_or_create(
        db,
        report,
        AnalysisJob,
        match={
            "idempotency_key": build_idempotency_key(
                JobType.PULL_REQUEST_ANALYSIS,
                api_repo_id,
                str(open_pr["head_sha"]),
                str(open_pr["base_sha"]),
            )
        },
        values={
            "id": seed_uuid("job:analysis:voyage-api#142"),
            "repository_id": api_repo_id,
            "pull_request_id": ctx.pull_request_ids.get("pr-142"),
            "repository_version_id": ctx.version_ids.get(VOYAGE_API.key),
            "job_type": JobType.PULL_REQUEST_ANALYSIS,
            "status": JobStatus.COMPLETED,
            "commit_sha": open_pr["head_sha"],
            "base_sha": open_pr["base_sha"],
            "attempt": 1,
            "max_attempts": 3,
            "celery_task_id": str(seed_uuid("celery:analysis:voyage-api#142")),
            "progress": 100,
            "stage": JobStatus.COMPLETED.value,
            "stages": _stage_timeline(analysis_started, analysis_stages),
            "queued_at": analysis_started - timedelta(seconds=4),
            "started_at": analysis_started,
            "completed_at": analysis_started + timedelta(milliseconds=42_137),
            "duration_ms": 42_137,
        },
    )
    ctx.job_ids["analysis:pr-142"] = job.id

    # ------------------------------------------------------------- the failed PR job ----
    closed_pr = pr_specs["pr-37"]
    web_repo_id = ctx.require(ctx.repository_ids.get(VOYAGE_WEB.key), "voyage-web repository")
    failed_started = ctx.now - timedelta(hours=13)
    job, _ = _get_or_create(
        db,
        report,
        AnalysisJob,
        match={
            "idempotency_key": build_idempotency_key(
                JobType.PULL_REQUEST_ANALYSIS,
                web_repo_id,
                str(closed_pr["head_sha"]),
                str(closed_pr["base_sha"]),
            )
        },
        values={
            "id": seed_uuid("job:analysis:voyage-web#37"),
            "repository_id": web_repo_id,
            "pull_request_id": ctx.pull_request_ids.get("pr-37"),
            "job_type": JobType.PULL_REQUEST_ANALYSIS,
            "status": JobStatus.FAILED,
            "commit_sha": closed_pr["head_sha"],
            "base_sha": closed_pr["base_sha"],
            "attempt": 3,
            "max_attempts": 3,
            "celery_task_id": str(seed_uuid("celery:analysis:voyage-web#37")),
            "progress": 15,
            "stage": JobStatus.CLONING.value,
            "stages": [
                {
                    "stage": JobStatus.CLONING.value,
                    "status": "failed",
                    "started_at": failed_started.isoformat(),
                    "finished_at": (failed_started + timedelta(seconds=301)).isoformat(),
                }
            ],
            "error": (
                "TransientError: clone of https://github.com/northwind-marine/voyage-web.git "
                f"timed out after {settings.clone_timeout_seconds}s"
            ),
            "error_type": "TransientError",
            "queued_at": failed_started - timedelta(seconds=2),
            "started_at": failed_started,
            "completed_at": failed_started + timedelta(seconds=301),
            "duration_ms": 301_402,
        },
    )
    ctx.job_ids["analysis:pr-37"] = job.id


# ======================================================================================
# Phase 7 — the PR analysis and its findings
# ======================================================================================


def _risk_breakdown() -> dict[str, Any]:
    """Return the explainable ``RiskBreakdown`` payload for the demo analysis.

    Not invented: these are the numbers and sentences
    ``app.services.risk.engine.RiskEngine.score`` produces from :func:`_analysis_signals`
    with :data:`DEMO_WEIGHTS` / :data:`DEMO_THRESHOLDS` and an ML probability of 0.61.
    They are pasted here rather than computed at seed time because importing the engine
    would drag ``codelens_analyzer`` into a script that must run anywhere. To
    re-derive them after changing the signals, score :func:`_analysis_signals` with
    ``RiskEngine().score(..., DEMO_WEIGHTS, DEMO_THRESHOLDS,
    ml_probability=DEMO_ML_PROBABILITY)`` (with ``analyzer/`` on ``PYTHONPATH``) and
    paste the result back.
    """
    return {
        "dependency_impact": 42.89,
        "complexity": 78.34,
        "change_size": 65.7,
        "historical_churn": 82.95,
        "test_coverage": 40.98,
        "security": 60.0,
        "weights": dict(DEMO_WEIGHTS),
        "total": DEMO_RISK_SCORE,
        "level": RiskLevel.HIGH.value,
        "explanations": {
            "dependency_impact": (
                "4 direct dependents and 2 indirect dependents; 6 symbols affected in "
                "total (blast radius 12); 2 API endpoints affected; peak fan-in 4."
            ),
            "complexity": (
                "Peak cyclomatic complexity 17 across 4 changed symbols (average 9.8); "
                "this change adds 8 branches."
            ),
            "change_size": "227 lines changed (+184/-43) across 6 files and 4 symbols.",
            "historical_churn": (
                "The touched files score 94/100 for recent churn and 72/100 on the "
                "hotspot ranking (complexity x change frequency)."
            ),
            "test_coverage": (
                "4 symbols changed with 1 test change; 1 changed symbol with no "
                "associated test; measured coverage of the changed code is 75%."
            ),
            "security": (
                "1 security finding on changed lines; 1 of them critical, which floors "
                "this component at 60; 1 vulnerable dependency."
            ),
            "deterministic_score": (
                "Deterministic weighted score: 60.8/100 (complexity 78 x 0.20, "
                "historical_churn 83 x 0.15, dependency_impact 43 x 0.25)."
            ),
            "ml_blend": (
                "The defect model predicted 0.61 (61.0/100); blended 70%/30% with the "
                "deterministic 60.8 gives 60.9."
            ),
            "breaking_change_override": (
                "1 breaking signature change with callers that were not updated: "
                "services.draft_service.DraftService.calculate_draft. Risk floored at 61 "
                "(HIGH)."
            ),
            "total": (
                "Overall risk 61.0/100 -> HIGH (bands: low <= 30, medium <= 60, " "high <= 80)."
            ),
        },
    }


def _analysis_signals() -> dict[str, Any]:
    """Return the deterministic evidence bundle the risk engine consumed.

    The graph counters are the seeded snapshot's real traversal results and the history
    numbers are the seeded ``file_metrics`` rows for the files this pull request touches
    (``churn_score`` is their mean commit count compressed against the repository maximum,
    ``hotspot_score`` the worst of them), so every sentence in :func:`_risk_breakdown` can
    be checked against data that is actually in the database.

    ``tools_skipped`` is stored as a **list**, matching
    ``app.schemas.analysis.SignalsRead``. The producing dataclass
    ``app.services.analysis.signals.AnalysisSignals`` declares it as ``dict[str, str]``;
    the schema is what the API validates against, so the list form is the one that
    survives a round trip.
    """
    return {
        "files_changed": 6,
        "lines_added": 184,
        "lines_removed": 43,
        "symbols_changed": 4,
        "symbols_affected": 6,
        "direct_dependents": 4,
        "indirect_dependents": 2,
        "apis_affected": 2,
        "tests_affected": 2,
        "tests_changed": 1,
        "max_complexity": 17,
        "avg_complexity": 9.8,
        "complexity_delta": 8,
        "max_fan_in": 4,
        "cycles_touched": 0,
        # 100 * log1p(mean commit count of the touched files) / log1p(repository max),
        # and the worst hotspot score among them - both from the seeded file_metrics.
        "churn_score": 93.5,
        "hotspot_score": 72.4,
        "test_coverage_ratio": 0.75,
        "missing_test_symbols": ["services.voyage_service.VoyageService.finalize_voyage"],
        "security_findings": 1,
        "critical_security_findings": 1,
        "vulnerable_dependencies": 1,
        "signature_changes": [
            {
                "qualified_name": HOT_SYMBOL,
                "file_path": "src/services/draft_service.py",
                "old_signature": (
                    "def calculate_draft(self, displacement: float, density: float, "
                    "ballast: float) -> DraftResult"
                ),
                "new_signature": (
                    "def calculate_draft(self, displacement: float, density: float) "
                    "-> DraftResult"
                ),
                "added_parameters": [],
                "removed_parameters": ["ballast"],
                "return_type_changed": False,
                "is_breaking": True,
                "caller_count": 4,
            }
        ],
        "deleted_public_symbols": [],
        "blast_radius": 12,
        # Graceful degradation, honestly recorded: the tool was not installed in the
        # demo image, so the analysis says so instead of pretending it ran.
        "tools_skipped": ["semgrep"],
        # Documented extras consumed by the ML feature bridge, taken from the seeded
        # file_metrics row for src/services/draft_service.py.
        "churn_30d": 94,
        "churn_90d": 599,
        "author_count": 4,
    }


SUMMARY_MARKDOWN: Final[str] = """\
## CodeLens review - risk **61/100 (high)**

`calculate_draft()` lost its `ballast` parameter, and **4 call sites still pass it**. Two
of those sit behind public endpoints (`POST /voyage/finalize`, `GET /voyage/{voyage_id}`),
so the failure surfaces as a 500 rather than as an error at import time. The risk engine
floors any breaking signature change with un-updated callers at 61.

| Signal | Value |
| --- | --- |
| Blast radius | 12 (6 symbols reached across 4 files) |
| Direct dependents | 4 |
| APIs affected | 2 |
| Tests reaching the changed code | 2 |
| Complexity | 9 -> 17 on `calculate_draft()` |

**Before merging**

1. Update `VoyageService.finalize_voyage`, `VoyageService.estimate_arrival` and
   `voyage_controller.get_voyage` to the new two-argument signature.
2. Fix `test_calculate_draft_with_ballast` - it still passes the removed argument.
3. Replace the `subprocess.run(..., shell=True)` call in `CargoService.load_manifest`
   (bandit **B602**) with an argument list.

_semgrep was not available in this environment and was skipped._
"""


def _finding_specs() -> list[dict[str, Any]]:
    """Return the eight demo findings: every severity, most categories, all statuses."""
    return [
        {
            "file_path": "src/services/cargo_service.py",
            "line": 88,
            "end_line": 91,
            "severity": Severity.CRITICAL,
            "confidence": 0.95,
            "category": FindingCategory.SECURITY,
            "source": FindingSource.STATIC_ANALYSIS,
            "status": FindingStatus.PUBLISHED,
            "symbol": "services.cargo_service.CargoService.load_manifest",
            "title": "subprocess call with shell=True on manifest path",
            "message": (
                "`load_manifest()` interpolates the caller-supplied `path` into a shell "
                "command. A manifest path containing `;` executes arbitrary commands as "
                "the service user."
            ),
            "explanation": (
                "The path reaches this call unvalidated from `POST /voyage/finalize`, which "
                "is reachable by any authenticated operator."
            ),
            "evidence": [
                "bandit B602 at src/services/cargo_service.py:88",
                "CargoService.load_manifest is called by VoyageService.finalize_voyage "
                "at src/services/voyage_service.py:118",
                "VoyageService.finalize_voyage is exposed as POST /voyage/finalize",
            ],
            "suggested_action": (
                "Pass an argument list to `subprocess.run` and drop `shell=True`."
            ),
            "suggested_tests": [],
            "rule_id": "bandit:B602",
            "github_comment_id": 2_100_000_001,
        },
        {
            "file_path": "src/services/draft_service.py",
            "line": 42,
            "end_line": 87,
            "severity": Severity.HIGH,
            "confidence": 0.93,
            "category": FindingCategory.BREAKING_CHANGE,
            "source": FindingSource.GRAPH_ANALYSIS,
            "status": FindingStatus.PUBLISHED,
            "symbol": HOT_SYMBOL,
            "title": (
                "calculate_draft() dropped the ballast parameter but 4 callers " "still pass it"
            ),
            "message": (
                "The `ballast` parameter was removed from `calculate_draft()`. Four call "
                "sites in this repository still pass it positionally and will raise "
                "`TypeError` at runtime."
            ),
            "explanation": (
                "The dependency graph resolves 4 direct callers, 2 of which are reachable "
                "from a public API endpoint."
            ),
            "evidence": [
                "VoyageService.finalize_voyage calls calculate_draft() at "
                "src/services/voyage_service.py:112",
                "VoyageService.estimate_arrival calls calculate_draft() at "
                "src/services/voyage_service.py:141",
                "voyage_controller.get_voyage calls calculate_draft() at "
                "src/api/voyage_controller.py:96",
                "test_calculate_draft_with_ballast calls calculate_draft() at "
                "tests/test_draft_service.py:22",
            ],
            "suggested_action": "Update all 4 call sites, or keep `ballast` as a keyword "
            "argument for one release.",
            "suggested_tests": [
                "tests/test_draft_service.py::test_calculate_draft_without_ballast"
            ],
            "rule_id": "graph:breaking-signature-change",
            "github_comment_id": 2_100_000_002,
        },
        {
            "file_path": "requirements.txt",
            "line": 14,
            "end_line": None,
            "severity": Severity.HIGH,
            "confidence": 0.99,
            "category": FindingCategory.VULNERABLE_DEPENDENCY,
            "source": FindingSource.STATIC_ANALYSIS,
            "status": FindingStatus.PUBLISHED,
            "symbol": None,
            "title": "requests 2.19.1 is affected by CVE-2023-32681",
            "message": (
                "This pull request pins `requests==2.19.1`, which leaks the Proxy-"
                "Authorization header to the destination server on redirect."
            ),
            "explanation": "Fixed in 2.31.0; no API change is required for this upgrade.",
            "evidence": [
                "pip-audit: requests 2.19.1 -> CVE-2023-32681 (fixed in 2.31.0)",
                "requirements.txt:14 pins requests==2.19.1",
            ],
            "suggested_action": "Upgrade to `requests>=2.31.0`.",
            "suggested_tests": [],
            "rule_id": "pip-audit:CVE-2023-32681",
            "github_comment_id": 2_100_000_003,
        },
        {
            "file_path": "src/services/voyage_service.py",
            "line": 103,
            "end_line": 126,
            "severity": Severity.MEDIUM,
            "confidence": 0.84,
            "category": FindingCategory.MISSING_TEST,
            "source": FindingSource.TEST_ANALYSIS,
            "status": FindingStatus.PUBLISHED,
            "symbol": "services.voyage_service.VoyageService.finalize_voyage",
            "title": "finalize_voyage() gained a branch with no test",
            "message": (
                "The new `manifest.is_partial` branch in `finalize_voyage()` is not "
                "reached by any test in this repository."
            ),
            "explanation": (
                "test_finalize_voyage_rejects_unknown_cargo is the only test that reaches "
                "this method, and it exercises the error path only."
            ),
            "evidence": [
                "tests/test_draft_service.py:53 tests VoyageService.finalize_voyage",
                "No test reaches src/services/voyage_service.py:118-124",
            ],
            "suggested_action": "Add a test covering a partial manifest.",
            "suggested_tests": [
                "tests/test_voyage_service.py::test_finalize_voyage_with_partial_manifest"
            ],
            "rule_id": "tests:changed-symbol-untested",
            "github_comment_id": 2_100_000_004,
        },
        {
            "file_path": "src/services/draft_service.py",
            "line": 42,
            "end_line": 87,
            "severity": Severity.MEDIUM,
            "confidence": 0.90,
            "category": FindingCategory.COMPLEXITY,
            "source": FindingSource.RISK_ENGINE,
            "status": FindingStatus.PUBLISHED,
            "symbol": HOT_SYMBOL,
            "title": "Complexity of calculate_draft() rose from 9 to 17",
            "message": (
                "`calculate_draft()` is now the most complex symbol in the repository and "
                "sits in its highest-churn file."
            ),
            "explanation": (
                "src/services/draft_service.py scores 72.4 on the hotspot index: "
                "aggregate complexity 28, 97 commits, 4 authors."
            ),
            "evidence": [
                "cyclomatic complexity 17 (was 9)",
                "max nesting depth 5",
                "src/services/draft_service.py hotspot score 72.4",
            ],
            "suggested_action": "Extract the density-correction block into its own method.",
            "suggested_tests": [],
            "rule_id": "risk:complexity-spike",
            "github_comment_id": 2_100_000_005,
        },
        {
            "file_path": "src/services/draft_service.py",
            "line": 118,
            "end_line": 134,
            "severity": Severity.LOW,
            "confidence": 0.55,
            "category": FindingCategory.DUPLICATION,
            "source": FindingSource.LLM,
            "status": FindingStatus.SUPPRESSED,
            "symbol": "services.draft_service.DraftService._apply_ballast",
            "title": "_apply_ballast duplicates the tank summation in load_manifest",
            "message": (
                "The tank-summation loop appears almost verbatim in "
                "`CargoService.load_manifest`."
            ),
            "explanation": None,
            "evidence": ["src/services/cargo_service.py:96-108 contains a similar loop"],
            "suggested_action": "Extract a shared `sum_tank_weights()` helper.",
            "suggested_tests": [],
            "rule_id": "llm:duplication",
            "github_comment_id": None,
        },
        {
            "file_path": "src/services/voyage_service.py",
            "line": 129,
            "end_line": None,
            "severity": Severity.INFO,
            "confidence": 0.72,
            "category": FindingCategory.DOCUMENTATION,
            "source": FindingSource.LLM,
            "status": FindingStatus.PENDING,
            "symbol": "services.voyage_service.VoyageService.estimate_arrival",
            "title": "estimate_arrival() docstring no longer matches its behaviour",
            "message": (
                "The docstring still describes the weather-routing feed as optional, but "
                "the method now raises when it is unavailable."
            ),
            "explanation": None,
            "evidence": ["src/services/voyage_service.py:131 raises RoutingUnavailable"],
            "suggested_action": "Update the docstring.",
            "suggested_tests": [],
            "rule_id": "llm:stale-docstring",
            "github_comment_id": None,
        },
        {
            "file_path": "src/api/voyage_controller.py",
            "line": 7,
            "end_line": None,
            "severity": Severity.LOW,
            "confidence": 0.99,
            "category": FindingCategory.LINT,
            "source": FindingSource.STATIC_ANALYSIS,
            "status": FindingStatus.RESOLVED,
            "symbol": None,
            "title": "Unused import: math",
            "message": "`math` is imported but never used.",
            "explanation": None,
            "evidence": ["ruff F401 at src/api/voyage_controller.py:7"],
            "suggested_action": "Remove the import.",
            "suggested_tests": [],
            "rule_id": "ruff:F401",
            "github_comment_id": None,
        },
    ]


def _seed_pr_analysis(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Create the completed analysis of the open pull request and its findings."""
    repository_id = ctx.require(ctx.repository_ids.get(VOYAGE_API.key), "voyage-api repository")
    pull_request_id = ctx.require(ctx.pull_request_ids.get("pr-142"), "pull request 142")
    open_pr = {spec["key"]: spec for spec in _pull_request_specs(ctx)}["pr-142"]
    head_sha = str(open_pr["head_sha"])
    completed_at = ctx.now - timedelta(hours=1, minutes=51)
    finding_specs = _finding_specs()
    published = [spec for spec in finding_specs if spec["status"] is FindingStatus.PUBLISHED]

    analysis, _ = _get_or_create(
        db,
        report,
        PRAnalysis,
        match={"pull_request_id": pull_request_id, "head_sha": head_sha},
        values={
            "id": seed_uuid("pr_analysis:voyage-api#142"),
            "repository_id": repository_id,
            "analysis_job_id": ctx.job_ids.get("analysis:pr-142"),
            "base_sha": str(open_pr["base_sha"]),
            "status": AnalysisStatus.COMPLETED,
            "risk_score": DEMO_RISK_SCORE,
            "risk_level": RiskLevel.HIGH,
            "risk_breakdown": _risk_breakdown(),
            "ml_defect_probability": DEMO_ML_PROBABILITY,
            "blast_radius": 12,
            "files_changed": 6,
            "symbols_changed": 4,
            "symbols_affected": 6,
            "apis_affected": 2,
            "tests_affected": 2,
            "findings_count": len(finding_specs),
            "published_findings_count": len(published),
            "summary_markdown": SUMMARY_MARKDOWN,
            "impact_graph": _impact_graph(ctx),
            "signals": _analysis_signals(),
            "llm_model": DEMO_LLM_MODEL,
            "llm_tokens_in": 8_421,
            "llm_tokens_out": 1_183,
            "llm_cost_usd": 0.0,
            "duration_ms": 42_137,
            "check_run_id": 34_100_000_142,
            "completed_at": completed_at,
        },
    )
    ctx.pr_analysis_id = analysis.id

    symbol_ids = ctx.symbol_ids.get(VOYAGE_API.key, {})
    for index, spec in enumerate(finding_specs):
        category: FindingCategory = spec["category"]
        line: int | None = spec["line"]
        title = str(spec["title"])
        dedupe_key = Finding.compute_dedupe_key(category, str(spec["file_path"]), line, title)
        status: FindingStatus = spec["status"]
        symbol_name = spec["symbol"]
        _get_or_create(
            db,
            report,
            Finding,
            match={"pr_analysis_id": analysis.id, "dedupe_key": dedupe_key},
            values={
                "id": seed_uuid(f"finding:voyage-api#142:{index}"),
                "pull_request_id": pull_request_id,
                "repository_id": repository_id,
                "symbol_id": symbol_ids.get(symbol_name) if symbol_name else None,
                "file_path": spec["file_path"],
                "line": line,
                "end_line": spec["end_line"],
                "severity": spec["severity"],
                "confidence": spec["confidence"],
                "category": category,
                "source": spec["source"],
                "status": status,
                "title": title,
                "message": spec["message"],
                "explanation": spec["explanation"],
                "evidence": list(spec["evidence"]),
                "suggested_action": spec["suggested_action"],
                "suggested_tests": list(spec["suggested_tests"]),
                "rule_id": spec["rule_id"],
                "github_comment_id": spec["github_comment_id"],
                "published_at": (completed_at if status is FindingStatus.PUBLISHED else None),
            },
        )


# ======================================================================================
# Phase 8 — assistant conversation
# ======================================================================================


CONVERSATION_TITLE: Final[str] = "What breaks if calculate_draft() changes?"

_ANSWER_ONE: Final[str] = """\
Four symbols call `calculate_draft()` directly, and the blast radius reaches 34 symbols
across 6 files:

1. `VoyageService.finalize_voyage` — `src/services/voyage_service.py:112`
2. `VoyageService.estimate_arrival` — `src/services/voyage_service.py:141`
3. `DraftService._apply_ballast` — internal, same class
4. `test_calculate_draft_with_ballast` — `tests/test_draft_service.py:22`

Two public endpoints sit two hops away: `POST /voyage/finalize` and
`GET /voyage/{voyage_id}`. Changing the signature without updating the two service
methods breaks both endpoints at runtime rather than at import time.
"""

_ANSWER_TWO: Final[str] = """\
Only one test reaches it: `test_calculate_draft_with_ballast`
(`tests/test_draft_service.py:18-46`), and it still passes the removed `ballast`
argument, so it will fail on the current head commit.

`VoyageService.finalize_voyage` has a second test
(`test_finalize_voyage_rejects_unknown_cargo`) but it exercises the error path only — the
partial-manifest branch added in this pull request is untested.
"""


def _seed_conversation(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Create one grounded assistant conversation with five turns.

    ``created_at`` is assigned explicitly and strictly increasing: the column's server
    default is PostgreSQL ``now()``, which returns the *transaction* start time, so five
    messages written in one transaction would otherwise be indistinguishable and the
    thread would render out of order.
    """
    repository_id = ctx.require(ctx.repository_ids.get(VOYAGE_API.key), "voyage-api repository")
    started = ctx.now - timedelta(hours=1, minutes=20)

    conversation, _ = _get_or_create(
        db,
        report,
        Conversation,
        match={"repository_id": repository_id, "title": CONVERSATION_TITLE},
        values={
            "id": seed_uuid("conversation:voyage-api:calculate-draft"),
            "user_id": ctx.admin_user_id,
        },
    )

    citations = [
        {
            "file_path": "src/services/draft_service.py",
            "qualified_name": HOT_SYMBOL,
            "start_line": 42,
            "end_line": 87,
            "score": 0.91,
        },
        {
            "file_path": "src/services/voyage_service.py",
            "qualified_name": "services.voyage_service.VoyageService.finalize_voyage",
            "start_line": 103,
            "end_line": 126,
            "score": 0.84,
        },
    ]
    test_citations = [
        {
            "file_path": "tests/test_draft_service.py",
            "qualified_name": "tests.test_draft_service.test_calculate_draft_with_ballast",
            "start_line": 18,
            "end_line": 46,
            "score": 0.88,
        }
    ]

    turns: list[dict[str, Any]] = [
        {
            "role": MessageRole.SYSTEM,
            "content": (
                "You are CodeLens, answering questions about northwind-marine/voyage-api. "
                "Ground every claim in retrieved source and cite file and line numbers."
            ),
            "citations": [],
            "tokens_in": 0,
            "tokens_out": 0,
            "model": None,
        },
        {
            "role": MessageRole.USER,
            "content": (
                "Which services depend on calculate_draft(), and what breaks if I change "
                "its signature?"
            ),
            "citations": [],
            "tokens_in": 0,
            "tokens_out": 0,
            "model": None,
        },
        {
            "role": MessageRole.ASSISTANT,
            "content": _ANSWER_ONE,
            "citations": citations,
            "tokens_in": 3_120,
            "tokens_out": 412,
            "model": DEMO_LLM_MODEL,
        },
        {
            "role": MessageRole.USER,
            "content": "Which tests cover it today?",
            "citations": [],
            "tokens_in": 0,
            "tokens_out": 0,
            "model": None,
        },
        {
            "role": MessageRole.ASSISTANT,
            "content": _ANSWER_TWO,
            "citations": test_citations,
            "tokens_in": 3_604,
            "tokens_out": 268,
            "model": DEMO_LLM_MODEL,
        },
    ]

    for index, turn in enumerate(turns):
        _get_or_create(
            db,
            report,
            Message,
            match={
                "conversation_id": conversation.id,
                "role": turn["role"],
                "content": turn["content"],
            },
            values={
                "id": seed_uuid(f"message:voyage-api:calculate-draft:{index}"),
                "citations": list(turn["citations"]),
                "tokens_in": turn["tokens_in"],
                "tokens_out": turn["tokens_out"],
                "model": turn["model"],
                "created_at": started + timedelta(seconds=index * 45),
            },
        )


# ======================================================================================
# Phase 9 — webhook audit log
# ======================================================================================


def _seed_webhook_events(db: Session, ctx: SeedContext, report: SeedReport) -> None:
    """Record the two deliveries that "produced" the open pull request and its analysis."""
    open_pr = {spec["key"]: spec for spec in _pull_request_specs(ctx)}["pr-142"]
    deliveries: list[dict[str, Any]] = [
        {
            "delivery_id": WEBHOOK_DELIVERY_IDS[0],
            "action": "opened",
            "received_at": ctx.now - timedelta(days=2, hours=6),
        },
        {
            "delivery_id": WEBHOOK_DELIVERY_IDS[1],
            "action": "synchronize",
            "received_at": ctx.now - timedelta(hours=1, minutes=53),
        },
    ]

    for delivery in deliveries:
        received_at: datetime = delivery["received_at"]
        _get_or_create(
            db,
            report,
            WebhookEvent,
            match={"delivery_id": delivery["delivery_id"]},
            values={
                "id": seed_uuid(f"webhook:{delivery['delivery_id']}"),
                "event_type": "pull_request",
                "action": delivery["action"],
                "installation_id": INSTALLATION_GITHUB_ID,
                "repository_full_name": VOYAGE_API.full_name,
                "payload": {
                    "action": delivery["action"],
                    "number": open_pr["number"],
                    "pull_request": {
                        "id": open_pr["github_pr_id"],
                        "number": open_pr["number"],
                        "title": open_pr["title"],
                        "draft": False,
                        "state": "open",
                        "base": {"ref": open_pr["base_ref"], "sha": open_pr["base_sha"]},
                        "head": {"ref": open_pr["head_ref"], "sha": open_pr["head_sha"]},
                    },
                    "repository": {
                        "id": VOYAGE_API.github_repo_id,
                        "full_name": VOYAGE_API.full_name,
                        "private": VOYAGE_API.is_private,
                    },
                    "installation": {"id": INSTALLATION_GITHUB_ID},
                },
                "processed": True,
                "processed_at": received_at + timedelta(seconds=2),
                "received_at": received_at,
            },
        )


# ======================================================================================
# Reset
# ======================================================================================


def _delete_scoped(
    db: Session,
    report: SeedReport,
    model: type[ModelT],
    condition: Any,
) -> int:
    """Delete every row of ``model`` matching ``condition`` and tally the count.

    The count is taken with a separate ``COUNT(*)`` rather than from ``rowcount`` so the
    report is exact even on drivers that do not report affected rows.
    """
    total = int(
        db.execute(select(func.count()).select_from(model).where(condition)).scalar_one() or 0
    )
    if total:
        db.execute(
            delete(model).where(condition),
            execution_options={"synchronize_session": False},
        )
    report.record_deleted(model.__tablename__, total)
    return total


def _reset(db: Session, report: SeedReport) -> int:
    """Delete every row this script creates, children first.

    Only the demo tenant is touched: each statement is scoped through the organization
    slug (or, for the audit log, through the seeded delivery ids), so a database that also
    holds real data keeps it. The order is the foreign-key order — messages before
    conversations, findings before analyses, metrics before symbols and files — so no
    statement ever depends on a database-level cascade.
    """
    organization_ids = select(Organization.id).where(Organization.slug == ORG_SLUG)
    repository_ids = select(Repository.id).where(Repository.organization_id.in_(organization_ids))
    version_ids = select(RepositoryVersion.id).where(
        RepositoryVersion.repository_id.in_(repository_ids)
    )
    file_ids = select(File.id).where(File.repository_version_id.in_(version_ids))
    symbol_ids = select(Symbol.id).where(Symbol.repository_version_id.in_(version_ids))
    conversation_ids = select(Conversation.id).where(Conversation.repository_id.in_(repository_ids))

    deleted = 0
    deleted += _delete_scoped(db, report, Message, Message.conversation_id.in_(conversation_ids))
    deleted += _delete_scoped(
        db, report, Conversation, Conversation.repository_id.in_(repository_ids)
    )
    deleted += _delete_scoped(db, report, Finding, Finding.repository_id.in_(repository_ids))
    deleted += _delete_scoped(db, report, PRAnalysis, PRAnalysis.repository_id.in_(repository_ids))
    deleted += _delete_scoped(
        db, report, AnalysisJob, AnalysisJob.repository_id.in_(repository_ids)
    )
    deleted += _delete_scoped(
        db, report, PullRequest, PullRequest.repository_id.in_(repository_ids)
    )
    deleted += _delete_scoped(
        db, report, ImpactAnalysis, ImpactAnalysis.repository_id.in_(repository_ids)
    )
    deleted += _delete_scoped(db, report, SymbolMetrics, SymbolMetrics.symbol_id.in_(symbol_ids))
    deleted += _delete_scoped(db, report, FileMetrics, FileMetrics.file_id.in_(file_ids))
    deleted += _delete_scoped(
        db, report, Relationship, Relationship.repository_version_id.in_(version_ids)
    )
    deleted += _delete_scoped(db, report, Symbol, Symbol.repository_version_id.in_(version_ids))
    deleted += _delete_scoped(db, report, File, File.repository_version_id.in_(version_ids))
    deleted += _delete_scoped(
        db, report, RepositoryVersion, RepositoryVersion.repository_id.in_(repository_ids)
    )
    deleted += _delete_scoped(
        db, report, Repository, Repository.organization_id.in_(organization_ids)
    )
    deleted += _delete_scoped(
        db,
        report,
        GitHubInstallation,
        GitHubInstallation.organization_id.in_(organization_ids),
    )
    deleted += _delete_scoped(db, report, User, User.organization_id.in_(organization_ids))
    deleted += _delete_scoped(
        db, report, RiskProfile, RiskProfile.organization_id.in_(organization_ids)
    )
    deleted += _delete_scoped(db, report, Organization, Organization.slug == ORG_SLUG)
    deleted += _delete_scoped(
        db, report, WebhookEvent, WebhookEvent.delivery_id.in_(WEBHOOK_DELIVERY_IDS)
    )
    return deleted


# ======================================================================================
# Safety guard
# ======================================================================================


def _check_database_is_local(url: URL) -> tuple[bool, str]:
    """Decide whether ``url`` looks like a development database.

    Seeding writes a fictional organization into whatever database ``DATABASE_URL`` names,
    so the default is refusal: only a local-looking host in a non-production environment
    passes without ``--force``.

    Args:
        url: The parsed SQLAlchemy URL the application is configured with.

    Returns:
        ``(ok, reason)``. ``reason`` explains the refusal when ``ok`` is ``False``, and
        names the accepted target when it is ``True``.

    """
    if settings.is_production:
        return False, f"ENVIRONMENT={settings.environment!r} is a production environment"

    if url.drivername.startswith("sqlite"):
        return True, "sqlite (development database)"

    host = (url.host or "").strip().lower()
    database = (url.database or "").strip().lower()

    is_local_host = host in LOCAL_DB_HOSTS or host.endswith(LOCAL_DB_HOST_SUFFIXES)
    if not is_local_host:
        return False, f"host {host!r} is not a known local host"

    marker = next((m for m in PRODUCTION_DB_MARKERS if m in database), None)
    if marker is not None:
        return False, f"database name {database!r} contains {marker!r}"

    return True, f"{host or 'local socket'}/{database}"


def _redacted_url(url: URL) -> str:
    """Render a database URL with its password removed, safe to print and log."""
    return url.render_as_string(hide_password=True)


# ======================================================================================
# Orchestration
# ======================================================================================


def seed(
    *,
    reset: bool = False,
    echo: Callable[[str], None] | None = None,
) -> tuple[SeedReport, Credential, Credential]:
    """Create (or complete) the demo dataset.

    Each phase runs in its own transaction, so a failure leaves every group that already
    committed intact and a re-run finishes the job.

    Args:
        reset: Delete the demo rows before inserting, in foreign-key-safe order.
        echo: Optional progress sink; defaults to discarding progress lines.

    Returns:
        ``(report, admin, viewer)`` — the per-table tally and the two demo logins,
        each flagged with whether this run created it.

    """
    say = echo or (lambda _message: None)
    report = SeedReport()
    ctx = SeedContext(now=datetime.now(tz=UTC))
    rng = random.Random(RNG_SEED)

    admin = Credential(
        email=env_str(ADMIN_EMAIL_ENV, DEFAULT_ADMIN_EMAIL),
        password=env_str(ADMIN_PASSWORD_ENV, DEFAULT_ADMIN_PASSWORD),
        role=UserRole.OWNER,
    )
    viewer = Credential(
        email=env_str(VIEWER_EMAIL_ENV, DEFAULT_VIEWER_EMAIL),
        password=env_str(VIEWER_PASSWORD_ENV, DEFAULT_VIEWER_PASSWORD),
        role=UserRole.MEMBER,
    )

    if reset:
        say("reset      deleting previously seeded rows")
        with session_scope() as db:
            removed = _reset(db, report)
        logger.info("seed_reset_completed", rows_deleted=removed)
        say(f"reset      {removed} rows deleted")

    say("tenant     organization, risk profile, users, installation")
    with session_scope() as db:
        _seed_tenant(db, ctx, report, admin, viewer)

    say("repos      2 repositories")
    with session_scope() as db:
        _seed_repositories(db, ctx, report)

    for spec in REPO_SPECS:
        say(f"snapshot   {spec.full_name}: files, symbols, relationships, metrics")
        with session_scope() as db:
            _seed_snapshot(db, ctx, report, spec, rng)

    say("impact     cached blast radius for calculate_draft()")
    with session_scope() as db:
        _seed_impact(db, ctx, report)

    say("prs        3 pull requests (open, merged, closed)")
    with session_scope() as db:
        _seed_pull_requests(db, ctx, report)

    say("jobs       3 completed jobs, 1 failed")
    with session_scope() as db:
        _seed_jobs(db, ctx, report)

    say("analysis   1 completed PR analysis with 8 findings")
    with session_scope() as db:
        _seed_pr_analysis(db, ctx, report)

    say("assistant  1 conversation, 5 messages")
    with session_scope() as db:
        _seed_conversation(db, ctx, report)

    say("webhooks   2 deliveries in the audit log")
    with session_scope() as db:
        _seed_webhook_events(db, ctx, report)

    logger.info(
        "seed_completed",
        created=report.created,
        existing=report.existing,
        deleted=report.deleted,
        tables=report.as_dict(),
    )
    return report, admin, viewer


def _render_credentials(admin: Credential, viewer: Credential) -> str:
    """Render the sign-in block printed once at the end of a successful run."""
    lines = ["Demo sign-in", f"  dashboard  {settings.frontend_url}"]
    for label, credential, env_name in (
        ("admin", admin, ADMIN_PASSWORD_ENV),
        ("viewer", viewer, VIEWER_PASSWORD_ENV),
    ):
        if credential.created:
            lines.append(
                f"  {label:<9}  {credential.email}  /  {credential.password}"
                f"   ({credential.role.value})"
            )
        else:
            lines.append(
                f"  {label:<9}  {credential.email}  /  <unchanged>   "
                f"({credential.role.value}; account already existed, re-run with --reset "
                f"to re-provision it from {env_name})"
            )
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.seed",
        description=(
            "Load the CodeLens demo dataset: one organization, two repositories with an "
            "indexed snapshot each, pull requests, findings and a conversation. Safe to "
            "run repeatedly - existing rows are left untouched."
        ),
        epilog=(
            "Credentials come from SEED_ADMIN_EMAIL / SEED_ADMIN_PASSWORD and "
            "SEED_VIEWER_EMAIL / SEED_VIEWER_PASSWORD, and default to "
            f"{DEFAULT_ADMIN_EMAIL} / {DEFAULT_ADMIN_PASSWORD} and "
            f"{DEFAULT_VIEWER_EMAIL} / {DEFAULT_VIEWER_PASSWORD}."
        ),
    )
    parser.add_argument(
        "-r",
        "--reset",
        action="store_true",
        help="delete the previously seeded rows (foreign-key-safe order) before inserting",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="suppress all output except errors",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="seed even when DATABASE_URL does not look like a local development database",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the seeder.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        ``0`` on success, ``1`` when the target database was refused or seeding failed.

    """
    args = _parse_args(argv)
    if args.quiet:
        # --quiet means quiet: structlog writes this script's info events to stdout too,
        # so lift the threshold rather than leaving half the output in place.
        configure_logging(level="WARNING", force=True)

    def say(message: str) -> None:
        if not args.quiet:
            print(message)

    url = make_url(settings.sqlalchemy_url)
    safe_url = _redacted_url(url)
    allowed, reason = _check_database_is_local(url)

    if not allowed and not args.force:
        print(
            f"refusing to seed {safe_url}: {reason}.\n"
            "Point DATABASE_URL at a development database, or pass --force if you are "
            "certain.",
            file=sys.stderr,
        )
        logger.warning("seed_refused", database=safe_url, reason=reason)
        return 1

    if not allowed:
        print(
            f"WARNING: --force given; seeding {safe_url} even though {reason}.",
            file=sys.stderr,
        )

    say(f"Seeding {safe_url}  ({reason})")
    logger.info("seed_started", database=safe_url, reset=bool(args.reset))

    try:
        report, admin, viewer = seed(reset=bool(args.reset), echo=say)
    except SQLAlchemyError as exc:
        print(f"seeding failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        logger.exception("seed_failed", database=safe_url)
        return 1
    except Exception as exc:  # noqa: BLE001 - a CLI reports, it does not traceback
        print(f"seeding failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        logger.exception("seed_failed", database=safe_url)
        return 1

    say("")
    say(report.render())
    say("")
    say(_render_credentials(admin, viewer))
    say("")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
