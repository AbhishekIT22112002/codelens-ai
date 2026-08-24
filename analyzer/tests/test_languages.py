"""Tests for :mod:`codelens_analyzer.languages` — detection and path classification."""

from __future__ import annotations

import pytest

from codelens_analyzer.languages import (
    INDEXABLE_LANGUAGES,
    PARSEABLE_LANGUAGES,
    detect_language,
    is_config_path,
    is_documentation_path,
    is_generated_path,
    is_test_path,
    is_vendored_path,
    normalize_path,
    path_parts,
    should_index,
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("app/main.py", "python"),
        ("app/types.pyi", "python"),
        ("src/index.js", "javascript"),
        ("src/worker.mjs", "javascript"),
        ("src/legacy.cjs", "javascript"),
        ("src/App.jsx", "jsx"),
        ("src/api/client.ts", "typescript"),
        ("src/components/Card.tsx", "tsx"),
        ("package.json", "json"),
        ("docker-compose.yml", "yaml"),
        ("ci/pipeline.yaml", "yaml"),
        ("README.md", "markdown"),
        ("docs/page.mdx", "markdown"),
        ("public/index.html", "html"),
        ("src/app.css", "css"),
        ("src/theme.scss", "css"),
        ("scripts/deploy.sh", "shell"),
        ("db/schema.sql", "sql"),
        ("Dockerfile", "unknown"),
        ("Makefile", "unknown"),
        ("assets/logo.svg", "unknown"),
    ],
)
def test_detect_language_by_extension(path: str, expected: str) -> None:
    """Extensions and well-known bare names map to the contract's Language values."""
    assert detect_language(path) == expected


def test_detect_language_accepts_windows_separators() -> None:
    """A Windows checkout classifies identically to a POSIX one."""
    assert detect_language(r"app\services\draft.py") == "python"
    assert detect_language(r"C:\repo\src\App.tsx") == "tsx"


def test_detect_language_falls_back_to_shebang() -> None:
    """An extension-less script is classified from its interpreter line."""
    assert detect_language("bin/run-report", b"#!/usr/bin/env python3\nprint(1)\n") == "python"
    assert detect_language("bin/build", b"#!/usr/bin/env node\n") == "javascript"
    assert detect_language("bin/setup", b"#!/bin/bash\nset -e\n") == "shell"
    assert detect_language("bin/mystery", b"binary\x00blob") == "unknown"


def test_detect_language_handles_empty_and_odd_input() -> None:
    """Detection never raises on degenerate paths."""
    assert detect_language("") == "unknown"
    assert detect_language("/") == "unknown"
    assert detect_language("no-extension") == "unknown"


def test_parseable_languages_are_a_subset_of_indexable() -> None:
    """Every language with a parser is also worth recording in the files table."""
    assert PARSEABLE_LANGUAGES <= INDEXABLE_LANGUAGES
    assert "python" in PARSEABLE_LANGUAGES
    assert "tsx" in PARSEABLE_LANGUAGES
    assert "json" not in PARSEABLE_LANGUAGES


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_draft.py",
        "app/services/draft_test.py",
        "conftest.py",
        "src/components/__tests__/Card.test.tsx",
        "src/api/client.spec.ts",
        "e2e/checkout.cy.ts",
        "cypress/support/commands.js",
        "spec/models/user.spec.js",
    ],
)
def test_is_test_path_positive(path: str) -> None:
    """Common test-file and test-directory conventions are recognised."""
    assert is_test_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "app/services/draft.py",
        "src/components/Card.tsx",
        "app/models/latest.py",
        "src/contest.py",
    ],
)
def test_is_test_path_negative(path: str) -> None:
    """Production sources are not mistaken for tests."""
    assert is_test_path(path) is False


@pytest.mark.parametrize(
    "path",
    [
        "static/app.min.js",
        "static/app.bundle.js",
        "dist/index.js",
        "build/main.css",
        "coverage/lcov-report/index.html",
        "proto/service_pb2.py",
        "src/generated/schema.ts",
        "alembic/versions/0001_initial.py",
        "migrations/versions/abc123_add_table.py",
        "package-lock.json",
    ],
)
def test_is_generated_path_positive(path: str) -> None:
    """Build output, protobuf stubs, lockfiles and migrations are flagged as generated."""
    assert is_generated_path(path) is True


def test_is_generated_path_negative() -> None:
    """Hand-written sources are never flagged as generated."""
    assert is_generated_path("app/services/draft.py") is False
    assert is_generated_path("src/components/Card.tsx") is False


@pytest.mark.parametrize(
    "path",
    ["node_modules/react/index.js", "vendor/github.com/pkg/errors.go", ".venv/lib/site.py"],
)
def test_is_vendored_path_positive(path: str) -> None:
    """Third-party trees are excluded from analysis."""
    assert is_vendored_path(path) is True


def test_is_vendored_path_negative() -> None:
    """A directory that merely mentions a vendor name is not vendored."""
    assert is_vendored_path("app/vendors/stripe.py") is False


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "package.json",
        ".env",
        ".eslintrc.json",
        "vite.config.ts",
        "Dockerfile",
        "requirements.txt",
        "infrastructure/main.tf",
    ],
)
def test_is_config_path_positive(path: str) -> None:
    """Configuration is distinguished from application logic."""
    assert is_config_path(path) is True


def test_is_config_path_negative() -> None:
    """A Python module is not configuration, even when it is named `config`."""
    assert is_config_path("app/core/config.py") is False


@pytest.mark.parametrize(
    "path",
    ["README.md", "LICENSE", "docs/architecture.md", "CHANGELOG", "docs/adr/0001.rst"],
)
def test_is_documentation_path_positive(path: str) -> None:
    """Prose files and anything under docs/ are documentation."""
    assert is_documentation_path(path) is True


def test_is_documentation_path_negative() -> None:
    """`security.py` is source; a bare `SECURITY` file is a policy document."""
    assert is_documentation_path("app/core/security.py") is False
    assert is_documentation_path("SECURITY") is True


@pytest.mark.parametrize(
    "path",
    [
        "app/main.py",
        "src/components/Card.tsx",
        "package.json",
        "README.md",
        "alembic/versions/0001_initial.py",
    ],
)
def test_should_index_positive(path: str) -> None:
    """Source, config, docs and generated-but-parseable files are all indexed."""
    assert should_index(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "node_modules/react/index.js",
        "dist/app.min.js",
        "yarn.lock",
        "assets/logo.png",
        "build/output.o",
        "__pycache__/main.cpython-311.pyc",
        "",
    ],
)
def test_should_index_negative(path: str) -> None:
    """Vendored trees, build output, lockfiles and binaries are skipped."""
    assert should_index(path) is False


def test_normalize_path_and_parts() -> None:
    """Paths are normalised to clean relative POSIX form before classification."""
    assert normalize_path(r".\app\services\draft.py") == "app/services/draft.py"
    assert normalize_path("/app/main.py") == "app/main.py"
    assert normalize_path("./././x.py") == "x.py"
    assert path_parts("App/Services/Draft.py") == ("app", "services", "draft.py")
