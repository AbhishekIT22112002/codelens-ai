"""Tuning knobs for the deterministic risk engine: weights, saturation, thresholds.

Everything in this module is a *number a human chose*, kept in one place so the engine
itself contains only arithmetic. Three groups of knobs live here:

:data:`DEFAULT_WEIGHTS`
    How much each of the six components contributes to the final ``0..100`` score. The
    weights are normative (build-contract section 8) and are validated at import time.

:data:`SATURATION`
    The value of each *raw* signal that maps to a component sub-score of ``100``. These
    are the knobs to turn when the scale feels wrong: raising a saturation point makes
    that signal count for less, lowering it makes the signal saturate sooner.

:data:`DEFAULT_THRESHOLDS`
    Where the ``0..100`` score is cut into :class:`~app.models.enums.RiskLevel` bands.

**Per-tenant overrides.** :func:`load_weights` resolves the weights and thresholds a
particular repository should be scored with: the profile pinned on the repository, then
the organization's default profile, then the global built-in profile, then the constants
here. A custom profile is never trusted verbatim — weights are re-normalised to sum to
1.0 and thresholds are forced into a strictly increasing ``0 < low < medium < high < 100``
ordering, because a mis-configured profile must degrade the *tuning*, never the engine.

**Tenant isolation.** A repository may only be scored with a profile its own organization
owns, or a global one. :func:`load_weights` re-checks that even though the pin lives on
the repository row itself (ADR-0014, defence in depth).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.models.enums import RiskLevel
from app.repositories.risk_profile import RiskProfileRepo

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.repository import Repository
    from app.models.risk_profile import RiskProfile

__all__ = [
    "COMPONENTS",
    "DEFAULT_THRESHOLDS",
    "DEFAULT_WEIGHTS",
    "LINEAR_SIGNALS",
    "SATURATION",
    "level_for_score",
    "load_weights",
    "normalise_thresholds",
    "normalise_weights",
    "saturate",
]

logger = get_logger(__name__)


#: The six risk components, in presentation order. Also the exact key set of
#: :data:`DEFAULT_WEIGHTS`, of ``RiskBreakdown.weights`` and of a profile's ``weights``.
COMPONENTS: tuple[str, ...] = (
    "dependency_impact",
    "complexity",
    "change_size",
    "historical_churn",
    "test_coverage",
    "security",
)

#: Normative component weights (build-contract section 8). They **must** sum to 1.0;
#: :func:`_validate_defaults` enforces that at import time.
#:
#: The ordering encodes the product's opinion: *what a change reaches* matters more than
#: *how big it is*. A three-line edit to a function forty modules depend on outranks a
#: 600-line change to a leaf file, which is precisely the judgement a human reviewer
#: makes and a line-count-based tool cannot.
DEFAULT_WEIGHTS: dict[str, float] = {
    "dependency_impact": 0.25,
    "complexity": 0.20,
    "change_size": 0.15,
    "historical_churn": 0.15,
    "test_coverage": 0.15,
    "security": 0.10,
}

#: Inclusive upper bound of each risk band on the ``0..100`` score:
#: ``0-30`` LOW, ``31-60`` MEDIUM, ``61-80`` HIGH, ``81-100`` CRITICAL.
DEFAULT_THRESHOLDS: dict[str, int] = {"low": 30, "medium": 60, "high": 80}

#: Absolute tolerance used when comparing a weight total against 1.0.
WEIGHT_SUM_TOLERANCE: float = 1e-6

#: Below this total a weight mapping is treated as empty rather than re-normalised —
#: dividing by a near-zero sum would turn rounding noise into a 100 % weight.
_MIN_WEIGHT_SUM: float = 1e-9


# ======================================================================================
# Saturation points — the primary tuning surface
# ======================================================================================
#
# Every count-like signal is converted to a 0..100 sub-score with
#
#     100 * log1p(x) / log1p(SATURATION[x])
#
# so the value below is "the number at which this signal alone is as bad as it gets".
# The log curve means the first few units of a signal move the score a lot and the
# hundredth moves it barely at all; see `RiskEngine` for why that shape was chosen.
#
# Each number below is a deliberate judgement, not a fitted constant. They were picked so
# that a *typical bad* pull request lands near the middle of each component's range,
# leaving headroom for genuinely alarming ones.

SATURATION: dict[str, float] = {
    # ---------------------------------------------------------------- dependency_impact
    # 20 direct dependents is already "this is a shared utility"; past that the change is
    # maximally scary regardless of whether it is 20 or 200.
    "direct_dependents": 20.0,
    # Transitive reach fans out fast, so it saturates later than the direct count. 60 is
    # roughly "a tenth of a medium service", the point where nobody can review the reach.
    "indirect_dependents": 60.0,
    # API endpoints are the blast radius that leaves the building. Six affected endpoints
    # is a very low bar on purpose: anything user-visible should dominate this component.
    "apis_affected": 6.0,
    # Blast radius counts every reachable node, so it is the largest of these numbers.
    "blast_radius": 120.0,
    # Fan-in of the single most-depended-upon changed symbol. 40 incoming edges marks a
    # genuine architectural hub.
    "max_fan_in": 40.0,
    # Touching even one dependency cycle is notable; four is pathological.
    "cycles_touched": 4.0,
    # --------------------------------------------------------------------- complexity
    # Cyclomatic complexity 40 in a single function is unreviewable by any standard;
    # McCabe's own guidance puts 10 as "consider refactoring" and 20 as "high risk".
    "max_complexity": 40.0,
    # An *average* of 20 across every changed symbol means the whole PR is dense.
    "avg_complexity": 20.0,
    # Complexity added by this PR. +15 branches in one change is a large step up.
    "complexity_delta": 15.0,
    # -------------------------------------------------------------------- change_size
    # 800 changed lines is the point past which review quality is known to collapse;
    # published review-effectiveness studies put the useful ceiling near 400 lines, so
    # 800 is "twice as long as anyone can actually review".
    "lines_changed": 800.0,
    # 40 files is a cross-cutting refactor.
    "files_changed": 40.0,
    # 30 changed symbols is a lot of distinct behaviour moving at once.
    "symbols_changed": 30.0,
    # --------------------------------------------------------------- historical_churn
    # Already-normalised 0..100 inputs (see LINEAR_SIGNALS) — listed here so that every
    # signal the engine reads has an entry and the table doubles as documentation.
    "churn_score": 100.0,
    "hotspot_score": 100.0,
    # ----------------------------------------------------------------- test_coverage
    # Ten changed-but-untested symbols is a wholly untested pull request in practice.
    "missing_test_symbols": 10.0,
    # Already-normalised 0..100 gaps (see LINEAR_SIGNALS).
    "coverage_gap": 100.0,
    "test_gap_ratio": 100.0,
    # ------------------------------------------------------------------------ security
    # Severity-weighted count of security findings on changed lines. A dozen is a lot.
    "weighted_security_findings": 12.0,
    # Critical findings are counted separately and saturate almost immediately.
    "critical_security_findings": 3.0,
    # Vulnerable dependencies pulled in or updated by this PR.
    "vulnerable_dependencies": 8.0,
}

#: Signals that are **already** expressed on a ``0..100`` scale and therefore pass
#: straight through :func:`saturate` instead of being log-compressed.
#:
#: Log-scaling an already-normalised score would distort it badly — ``log1p(50)/log1p(100)``
#: is ``0.85``, so a mid-ranked hotspot would be reported as near-worst. Compression is
#: the right shape for *unbounded counts*, not for scores somebody already normalised.
LINEAR_SIGNALS: frozenset[str] = frozenset(
    {
        "churn_score",
        "hotspot_score",
        "coverage_gap",
        "test_gap_ratio",
    }
)


def _validate_defaults() -> None:
    """Fail fast at import time if the normative constants have drifted.

    Raises:
        RuntimeError: If :data:`DEFAULT_WEIGHTS` does not cover exactly
            :data:`COMPONENTS`, if the weights do not sum to 1.0, or if
            :data:`DEFAULT_THRESHOLDS` is not a strictly increasing band split.

    """
    if set(DEFAULT_WEIGHTS) != set(COMPONENTS):
        raise RuntimeError(
            f"DEFAULT_WEIGHTS keys {sorted(DEFAULT_WEIGHTS)} != COMPONENTS {sorted(COMPONENTS)}"
        )
    total = math.fsum(DEFAULT_WEIGHTS.values())
    if not math.isclose(total, 1.0, abs_tol=WEIGHT_SUM_TOLERANCE):
        raise RuntimeError(f"DEFAULT_WEIGHTS must sum to 1.0, got {total!r}")
    low, medium, high = (
        DEFAULT_THRESHOLDS["low"],
        DEFAULT_THRESHOLDS["medium"],
        DEFAULT_THRESHOLDS["high"],
    )
    if not 0 < low < medium < high < 100:
        raise RuntimeError(
            f"DEFAULT_THRESHOLDS must be strictly increasing, got {DEFAULT_THRESHOLDS!r}"
        )
    missing = [name for name in SATURATION if SATURATION[name] <= 0]
    if missing:
        raise RuntimeError(f"SATURATION points must be positive; offenders: {missing}")


_validate_defaults()


# ======================================================================================
# Numeric helpers
# ======================================================================================


def _finite(value: Any, default: float = 0.0) -> float:
    """Coerce ``value`` to a finite float, returning ``default`` when impossible."""
    if value is None or isinstance(value, bool):
        return float(value) if isinstance(value, bool) else default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def saturate(value: float, signal: str, *, saturation: Mapping[str, float] | None = None) -> float:
    """Convert one raw signal into a ``0..100`` sub-score.

    Count-like signals use log-scaled saturation, ``100 * log1p(x) / log1p(S)``; signals
    listed in :data:`LINEAR_SIGNALS` are already normalised and are only clamped.

    Args:
        value: The raw signal value. Negatives are clamped to zero.
        signal: Key into ``saturation`` — one of the documented :data:`SATURATION` names.
        saturation: Override table; defaults to :data:`SATURATION`. An unknown key
            degrades to a linear clamp rather than raising, so a new signal added
            upstream cannot break scoring.

    Returns:
        A float in ``0.0..100.0``.

    """
    table = saturation if saturation is not None else SATURATION
    number = max(_finite(value), 0.0)
    if signal in LINEAR_SIGNALS:
        return min(number, 100.0)
    point = _finite(table.get(signal), 0.0)
    if point <= 0.0:
        logger.debug("risk.saturation.unknown_signal", signal=signal)
        return min(number, 100.0)
    return min(100.0 * math.log1p(number) / math.log1p(point), 100.0)


# ======================================================================================
# Weight / threshold normalisation
# ======================================================================================


def normalise_weights(
    raw: Mapping[str, Any] | None,
    *,
    source: str = "custom",
) -> dict[str, float]:
    """Coerce an arbitrary weight mapping into a valid, 1.0-summing weight set.

    A profile stored in JSONB is untrusted input: it may name components that no longer
    exist, omit ones that do, hold strings, or sum to anything at all. This function
    always returns a usable weight set and logs whenever it had to intervene, so a
    mis-configured profile shows up in the logs instead of silently skewing every score.

    Args:
        raw: The candidate mapping (typically ``risk_profiles.weights``).
        source: Label used in log lines to identify where ``raw`` came from.

    Returns:
        A mapping over exactly :data:`COMPONENTS` whose values are non-negative and sum
        to 1.0. :data:`DEFAULT_WEIGHTS` when ``raw`` carries nothing usable.

    """
    if not raw:
        return dict(DEFAULT_WEIGHTS)

    cleaned: dict[str, float] = {}
    unknown: list[str] = []
    for key, value in raw.items():
        name = str(key).strip().lower()
        if name not in DEFAULT_WEIGHTS:
            unknown.append(name)
            continue
        weight = _finite(value, default=-1.0)
        if weight < 0.0:
            logger.warning("risk.weights.invalid_value", source=source, component=name, value=value)
            continue
        cleaned[name] = weight

    if unknown:
        logger.warning("risk.weights.unknown_components", source=source, components=sorted(unknown))

    missing = [name for name in COMPONENTS if name not in cleaned]
    if missing:
        logger.warning("risk.weights.missing_components", source=source, components=missing)
        for name in missing:
            cleaned[name] = 0.0

    total = math.fsum(cleaned.values())
    if total <= _MIN_WEIGHT_SUM:
        logger.warning("risk.weights.degenerate", source=source, total=total)
        return dict(DEFAULT_WEIGHTS)

    if not math.isclose(total, 1.0, abs_tol=WEIGHT_SUM_TOLERANCE):
        logger.warning("risk.weights.renormalised", source=source, original_total=round(total, 6))
        cleaned = {name: weight / total for name, weight in cleaned.items()}

    return {name: cleaned[name] for name in COMPONENTS}


def normalise_thresholds(
    raw: Mapping[str, Any] | None,
    *,
    source: str = "custom",
) -> dict[str, int]:
    """Coerce an arbitrary threshold mapping into a valid band split.

    Accepts both the canonical ``{"low", "medium", "high"}`` keys and the
    :class:`~app.models.enums.RiskLevel` spelling a profile might use (a ``"critical"``
    key is ignored — it is implicitly "everything above ``high``").

    Args:
        raw: The candidate mapping (typically ``risk_profiles.thresholds``).
        source: Label used in log lines to identify where ``raw`` came from.

    Returns:
        ``{"low", "medium", "high"}`` integers satisfying ``0 < low < medium < high < 100``.
        :data:`DEFAULT_THRESHOLDS` when ``raw`` carries nothing usable.

    """
    if not raw:
        return dict(DEFAULT_THRESHOLDS)

    candidate: dict[str, int] = dict(DEFAULT_THRESHOLDS)
    for key, value in raw.items():
        name = str(key).strip().lower()
        if name not in candidate:
            continue
        bound = _finite(value, default=-1.0)
        if bound < 0.0:
            logger.warning("risk.thresholds.invalid_value", source=source, band=name, value=value)
            continue
        candidate[name] = int(round(min(max(bound, 1.0), 99.0)))

    low, medium, high = candidate["low"], candidate["medium"], candidate["high"]
    if not low < medium < high:
        logger.warning(
            "risk.thresholds.not_increasing",
            source=source,
            thresholds=candidate,
            fallback=DEFAULT_THRESHOLDS,
        )
        return dict(DEFAULT_THRESHOLDS)
    return candidate


def level_for_score(
    score: float,
    thresholds: Mapping[str, Any] | None = None,
) -> RiskLevel:
    """Bucket a ``0..100`` risk score into a :class:`~app.models.enums.RiskLevel`.

    With the default thresholds: ``0-30`` LOW, ``31-60`` MEDIUM, ``61-80`` HIGH,
    ``81-100`` CRITICAL. Each bound is inclusive, so a score of exactly ``60`` is MEDIUM.

    Args:
        score: The score to bucket. Non-finite values and values outside ``0..100`` are
            clamped rather than rejected.
        thresholds: Optional band split; normalised through :func:`normalise_thresholds`.

    Returns:
        The matching risk level.

    """
    bands = normalise_thresholds(thresholds) if thresholds else DEFAULT_THRESHOLDS
    value = min(max(_finite(score), 0.0), 100.0)
    if value <= bands["low"]:
        return RiskLevel.LOW
    if value <= bands["medium"]:
        return RiskLevel.MEDIUM
    if value <= bands["high"]:
        return RiskLevel.HIGH
    return RiskLevel.CRITICAL


# ======================================================================================
# Per-repository resolution
# ======================================================================================


def _profile_for_repository(db: Session, repository: Repository) -> RiskProfile | None:
    """Resolve the risk profile a repository should be scored with.

    Order: the profile pinned on the repository, then the organization's default, then
    the global built-in profile, then ``None``.

    Tenant isolation: the pinned profile is re-resolved through
    :meth:`~app.repositories.risk_profile.RiskProfileRepo.get_for_org` so a pin that
    points at another organization's profile is ignored instead of honoured (ADR-0014).
    """
    repo = RiskProfileRepo(db)
    organization_id = getattr(repository, "organization_id", None)
    profile_id = getattr(repository, "risk_profile_id", None)

    if profile_id is not None and organization_id is not None:
        pinned = repo.get_for_org(profile_id, organization_id)
        if pinned is not None:
            return pinned
        logger.warning(
            "risk.profile.pin_not_visible",
            repository_id=str(getattr(repository, "id", "")),
            risk_profile_id=str(profile_id),
        )

    return repo.default_for_organization(organization_id)


def load_weights(
    db: Session,
    repository: Repository,
) -> tuple[dict[str, float], dict[str, int]]:
    """Resolve the weights and thresholds to score ``repository`` with.

    Resolution order is repository pin -> organization default -> global default ->
    built-in constants. Whatever is found is passed through :func:`normalise_weights` and
    :func:`normalise_thresholds`, so the caller always receives a valid configuration.

    This function never raises. A database error while reading the profile degrades to
    the built-in defaults and is logged, because a configuration lookup must not be able
    to fail a pull-request analysis.

    Args:
        db: An open SQLAlchemy session.
        repository: The Git repository being analysed. Its ``organization_id`` scopes the
            lookup (ADR-0014).

    Returns:
        ``(weights, thresholds)`` — weights over exactly :data:`COMPONENTS` summing to
        1.0, and a strictly increasing ``{"low", "medium", "high"}`` band split.

    """
    try:
        profile = _profile_for_repository(db, repository)
    except Exception:  # noqa: BLE001 - configuration lookup must never fail an analysis
        logger.warning(
            "risk.weights.lookup_failed",
            repository_id=str(getattr(repository, "id", "")),
            exc_info=True,
        )
        return dict(DEFAULT_WEIGHTS), dict(DEFAULT_THRESHOLDS)

    if profile is None:
        return dict(DEFAULT_WEIGHTS), dict(DEFAULT_THRESHOLDS)

    source = f"risk_profile:{profile.name}"
    weights = normalise_weights(profile.weights, source=source)
    thresholds = normalise_thresholds(profile.thresholds, source=source)
    logger.debug(
        "risk.weights.resolved",
        repository_id=str(getattr(repository, "id", "")),
        profile=profile.name,
        profile_id=str(profile.id),
    )
    return weights, thresholds
