from __future__ import annotations

# Language detection and path classification for the CodeLens analyzer.
#
# Every language string produced here is a value of `app.models.enums.Language`
# ("python", "javascript", "typescript", "tsx", "jsx", "json", "yaml", "markdown",
# "html", "css", "shell", "sql", "unknown"). The analyzer never imports the backend
# enum — the strings are the contract.
#
# All predicates accept either POSIX or Windows separators and are pure functions of the
# path: they never touch the filesystem, so they can be applied to git tree listings and
# to diff paths that no longer exist on disk.
import fnmatch
import os
import re

__all__ = [
    "CONFIG_EXTENSIONS",
    "CONFIG_FILENAMES",
    "DEFAULT_IGNORE_DIRS",
    "DEFAULT_IGNORE_GLOBS",
    "DOCUMENTATION_EXTENSIONS",
    "DOCUMENTATION_STEMS",
    "INDEXABLE_LANGUAGES",
    "LANGUAGE_EXTENSIONS",
    "PARSEABLE_LANGUAGES",
    "SPECIAL_FILENAMES",
    "TEST_FRAMEWORK_HINTS",
    "detect_language",
    "is_config_path",
    "is_documentation_path",
    "is_generated_path",
    "is_test_path",
    "is_vendored_path",
    "normalize_path",
    "path_parts",
    "should_index",
]

# ---------------------------------------------------------------------------
# Language values (mirrors app.models.enums.Language)
# ---------------------------------------------------------------------------

PYTHON = "python"
JAVASCRIPT = "javascript"
TYPESCRIPT = "typescript"
TSX = "tsx"
JSX = "jsx"
JSON = "json"
YAML = "yaml"
MARKDOWN = "markdown"
HTML = "html"
CSS = "css"
SHELL = "shell"
SQL = "sql"
UNKNOWN = "unknown"

#: File extension (lowercase, leading dot) -> language value.
LANGUAGE_EXTENSIONS: dict[str, str] = {
    # Python
    ".py": PYTHON,
    ".pyi": PYTHON,
    ".pyw": PYTHON,
    # JavaScript
    ".js": JAVASCRIPT,
    ".mjs": JAVASCRIPT,
    ".cjs": JAVASCRIPT,
    ".jsx": JSX,
    # TypeScript
    ".ts": TYPESCRIPT,
    ".mts": TYPESCRIPT,
    ".cts": TYPESCRIPT,
    ".tsx": TSX,
    # Data / config
    ".json": JSON,
    ".jsonc": JSON,
    ".json5": JSON,
    ".yaml": YAML,
    ".yml": YAML,
    # Docs
    ".md": MARKDOWN,
    ".markdown": MARKDOWN,
    ".mdx": MARKDOWN,
    # Web
    ".html": HTML,
    ".htm": HTML,
    ".vue": HTML,
    ".svelte": HTML,
    ".css": CSS,
    ".scss": CSS,
    ".sass": CSS,
    ".less": CSS,
    # Shell
    ".sh": SHELL,
    ".bash": SHELL,
    ".zsh": SHELL,
    ".ksh": SHELL,
    ".fish": SHELL,
    # SQL
    ".sql": SQL,
    ".ddl": SQL,
    ".psql": SQL,
}

#: Exact (lowercased) file names that carry no useful extension.
SPECIAL_FILENAMES: dict[str, str] = {
    "dockerfile": UNKNOWN,
    "containerfile": UNKNOWN,
    "makefile": UNKNOWN,
    "gnumakefile": UNKNOWN,
    "justfile": UNKNOWN,
    "rakefile": UNKNOWN,
    "gemfile": UNKNOWN,
    "procfile": UNKNOWN,
    "jenkinsfile": UNKNOWN,
    "vagrantfile": UNKNOWN,
    "codeowners": UNKNOWN,
    ".gitignore": UNKNOWN,
    ".gitattributes": UNKNOWN,
    ".gitmodules": UNKNOWN,
    ".dockerignore": UNKNOWN,
    ".editorconfig": UNKNOWN,
    ".env": UNKNOWN,
    ".npmrc": UNKNOWN,
    ".nvmrc": UNKNOWN,
    ".python-version": UNKNOWN,
    ".bashrc": SHELL,
    ".bash_profile": SHELL,
    ".zshrc": SHELL,
    ".profile": SHELL,
}

#: Filename prefixes for variant names such as ``Dockerfile.dev`` or ``Makefile.am``.
_FILENAME_PREFIXES: tuple[tuple[str, str], ...] = (
    ("dockerfile", UNKNOWN),
    ("makefile", UNKNOWN),
    (".env", UNKNOWN),
)

#: Languages the tree-sitter parser registry can build an AST for.
PARSEABLE_LANGUAGES: frozenset[str] = frozenset({PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, JSX})

#: Languages worth recording in the ``files`` table (everything except ``unknown``).
INDEXABLE_LANGUAGES: frozenset[str] = frozenset(
    {PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, JSX, JSON, YAML, MARKDOWN, HTML, CSS, SHELL, SQL}
)

#: Import / global identifier hints used to decide which test framework a file uses.
#: Keyed by language value; consumed by ``extractors.tests``.
TEST_FRAMEWORK_HINTS: dict[str, tuple[str, ...]] = {
    PYTHON: (
        "pytest",
        "unittest",
        "unittest.mock",
        "nose",
        "nose2",
        "hypothesis",
        "mock",
        "freezegun",
        "responses",
        "httpx.MockTransport",
        "fastapi.testclient",
        "django.test",
    ),
    JAVASCRIPT: (
        "jest",
        "vitest",
        "mocha",
        "chai",
        "sinon",
        "jasmine",
        "ava",
        "tape",
        "supertest",
        "cypress",
        "@playwright/test",
        "@testing-library/react",
        "@testing-library/jest-dom",
        "describe",
        "it",
        "test",
        "expect",
    ),
    JSX: (
        "jest",
        "vitest",
        "@testing-library/react",
        "enzyme",
        "react-test-renderer",
        "describe",
        "it",
        "expect",
    ),
    TYPESCRIPT: (
        "jest",
        "vitest",
        "mocha",
        "chai",
        "sinon",
        "supertest",
        "cypress",
        "@playwright/test",
        "@testing-library/react",
        "@nestjs/testing",
        "describe",
        "it",
        "test",
        "expect",
    ),
    TSX: (
        "jest",
        "vitest",
        "@testing-library/react",
        "@testing-library/user-event",
        "react-test-renderer",
        "describe",
        "it",
        "expect",
    ),
}

# ---------------------------------------------------------------------------
# Path classification tables
# ---------------------------------------------------------------------------

#: Directory names that are never walked during discovery.
DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".bzr",
        "node_modules",
        "bower_components",
        "jspm_packages",
        "vendor",
        "third_party",
        "thirdparty",
        "site-packages",
        ".venv",
        "venv",
        "virtualenv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        "dist",
        "build",
        "out",
        "target",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".parcel-cache",
        ".serverless",
        "storybook-static",
        "coverage",
        "htmlcov",
        ".idea",
        ".vscode",
        ".gradle",
        ".terraform",
        ".cache",
        ".DS_Store",
    }
)

#: ``fnmatch`` patterns (matched against the full path and the base name) that are
#: excluded from indexing: build artefacts, lockfiles, binaries and media.
DEFAULT_IGNORE_GLOBS: frozenset[str] = frozenset(
    {
        "*.min.js",
        "*.min.css",
        "*.bundle.js",
        "*.chunk.js",
        "*.map",
        "*.snap",
        "*.lock",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "Pipfile.lock",
        "*.egg-info/*",
        "*.pyc",
        "*.pyo",
        "*.pyd",
        "*.so",
        "*.dll",
        "*.dylib",
        "*.a",
        "*.o",
        "*.class",
        "*.jar",
        "*.war",
        "*.exe",
        "*.bin",
        "*.wasm",
        "*.zip",
        "*.tar",
        "*.tar.gz",
        "*.tgz",
        "*.gz",
        "*.bz2",
        "*.7z",
        "*.rar",
        "*.png",
        "*.jpg",
        "*.jpeg",
        "*.gif",
        "*.bmp",
        "*.ico",
        "*.webp",
        "*.avif",
        "*.svg",
        "*.pdf",
        "*.psd",
        "*.woff",
        "*.woff2",
        "*.ttf",
        "*.otf",
        "*.eot",
        "*.mp3",
        "*.wav",
        "*.ogg",
        "*.mp4",
        "*.mov",
        "*.avi",
        "*.webm",
        "*.db",
        "*.sqlite",
        "*.sqlite3",
        "*.parquet",
        "*.pkl",
        "*.joblib",
        "*.h5",
        "*.onnx",
        "*.pt",
        "*.csv",
        "*.tsv",
        "*.log",
        ".DS_Store",
    }
)

_VENDOR_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "vendor",
        "third_party",
        "thirdparty",
        "site-packages",
        ".venv",
        "venv",
        "bower_components",
        "jspm_packages",
        ".git",
    }
)

_TEST_DIRS: frozenset[str] = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "__test__",
        "spec",
        "specs",
        "e2e",
        "cypress",
        "playwright",
        "testing",
        "integration-tests",
        "integration_tests",
    }
)

_GENERATED_DIRS: frozenset[str] = frozenset(
    {
        "generated",
        "__generated__",
        "autogen",
        ".next",
        "dist",
        "build",
        "coverage",
    }
)

#: Parents of a ``versions/`` directory that holds auto-generated schema revisions.
_MIGRATION_PARENT_DIRS: frozenset[str] = frozenset({"migrations", "alembic"})

_GENERATED_GLOBS: tuple[str, ...] = (
    "*.min.js",
    "*.min.css",
    "*.bundle.js",
    "*.chunk.js",
    "*.map",
    "*.snap",
    "*_pb2.py",
    "*_pb2_grpc.py",
    "*_pb.js",
    "*.pb.go",
    "*.g.ts",
    "*.gen.go",
    "*_generated.py",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
)

#: Extensions that indicate configuration rather than program logic.
CONFIG_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".json",
        ".jsonc",
        ".json5",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".properties",
        ".env",
        ".tf",
        ".tfvars",
        ".hcl",
    }
)

#: Exact (lowercased) configuration file names without a meaningful extension.
CONFIG_FILENAMES: frozenset[str] = frozenset(
    {
        "dockerfile",
        "containerfile",
        "makefile",
        "gnumakefile",
        "justfile",
        "procfile",
        "jenkinsfile",
        "vagrantfile",
        "codeowners",
        "gemfile",
        "rakefile",
        ".env",
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        ".dockerignore",
        ".editorconfig",
        ".npmrc",
        ".nvmrc",
        ".python-version",
        "requirements.txt",
        "requirements-dev.txt",
        "constraints.txt",
        "pipfile",
    }
)

#: Extensions that indicate prose documentation.
DOCUMENTATION_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".asciidoc"}
)

#: Base names (without extension, lowercased) that are documentation by convention.
DOCUMENTATION_STEMS: frozenset[str] = frozenset(
    {
        "readme",
        "license",
        "licence",
        "copying",
        "notice",
        "authors",
        "changelog",
        "changes",
        "history",
        "contributing",
        "code_of_conduct",
        "security",
        "support",
        "maintainers",
    }
)

_DOC_DIRS: frozenset[str] = frozenset({"docs", "doc", "documentation"})

_RC_FILE_RE = re.compile(r"^\.[a-z0-9_.-]+rc(\.(json|ya?ml|js|cjs|mjs|ts|toml))?$")
_CONFIG_SUFFIX_RE = re.compile(r"\.config\.(js|cjs|mjs|ts|mts|cts|json|ya?ml)$")

_TEST_FILE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^test_.+\.py$"),
    re.compile(r"^.+_test\.py$"),
    re.compile(r"^conftest\.py$"),
    re.compile(r"^.+\.(test|spec)\.(js|jsx|mjs|cjs|ts|tsx|mts|cts)$"),
    re.compile(r"^.+[._-]test\.(js|jsx|ts|tsx)$"),
    re.compile(r"^test[._-].+\.(js|jsx|ts|tsx)$"),
    re.compile(r"^.+\.(cy|e2e)\.(js|jsx|ts|tsx)$"),
)


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def normalize_path(path: str) -> str:
    """Return ``path`` as a clean relative POSIX path.

    Backslashes become forward slashes, duplicate and leading ``./`` segments are dropped
    and a leading ``/`` is removed, so Windows checkouts and git tree listings classify
    identically.
    """
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def path_parts(path: str) -> tuple[str, ...]:
    """Split ``path`` into its non-empty, lowercased directory/file segments."""
    return tuple(part.lower() for part in normalize_path(path).split("/") if part not in ("", "."))


def _basename(path: str) -> str:
    return normalize_path(path).rsplit("/", 1)[-1]


def _extension(name: str) -> str:
    """Return the lowercase extension of a base name, including the leading dot."""
    return os.path.splitext(name.lower())[1]


def _stem(name: str) -> str:
    """Return the lowercase base name without its extension."""
    return os.path.splitext(name.lower())[0]


def _matches_any(path: str, patterns: frozenset[str] | tuple[str, ...]) -> bool:
    """True when the full path or the base name matches any ``fnmatch`` pattern.

    ``fnmatchcase`` is used on pre-lowercased input so results are identical on POSIX and
    Windows (plain ``fnmatch`` would rewrite ``/`` as ``\\`` on Windows).
    """
    normalized = normalize_path(path).lower()
    base = normalized.rsplit("/", 1)[-1]
    for pattern in patterns:
        lowered = pattern.lower()
        if fnmatch.fnmatchcase(normalized, lowered) or fnmatch.fnmatchcase(base, lowered):
            return True
    return False


def _language_from_shebang(source: bytes) -> str | None:
    """Return a language value derived from a ``#!`` interpreter line, if present."""
    if not source.startswith(b"#!"):
        return None
    first_line = source.split(b"\n", 1)[0].decode("utf-8", "ignore").lower()
    tokens = re.split(r"[\s/=]+", first_line)
    for token in tokens:
        if token.startswith("python"):
            return PYTHON
        if token in ("node", "nodejs", "bun", "deno", "ts-node", "tsx"):
            return JAVASCRIPT
        if token in ("sh", "bash", "zsh", "ksh", "dash", "ash", "fish"):
            return SHELL
    return None


# ---------------------------------------------------------------------------
# Public predicates
# ---------------------------------------------------------------------------


def detect_language(path: str, source: bytes | None = None) -> str:
    """Detect the language of a file from its path (and optionally its content).

    Resolution order: file extension, then well-known bare file names
    (``Dockerfile``, ``Makefile``, ``.gitignore`` ... which map to ``"unknown"``), then a
    ``#!`` shebang when ``source`` is supplied.

    Args:
        path: Repository-relative or absolute path; separators may be ``/`` or ``\\``.
        source: Optional first bytes of the file, used only for shebang detection.

    Returns:
        A ``Language`` enum value such as ``"python"``, or ``"unknown"``.
    """
    name = _basename(path).lower()
    if not name:
        return UNKNOWN

    extension = _extension(name)
    if extension:
        language = LANGUAGE_EXTENSIONS.get(extension)
        if language is not None:
            return language

    special = SPECIAL_FILENAMES.get(name)
    if special is not None:
        return special

    for prefix, language in _FILENAME_PREFIXES:
        if name.startswith(prefix):
            return language

    if source:
        from_shebang = _language_from_shebang(source)
        if from_shebang is not None:
            return from_shebang

    return UNKNOWN


def is_test_path(path: str) -> bool:
    """True when the path looks like automated test code.

    Recognises ``test_*.py``, ``*_test.py``, ``conftest.py``, ``*.test.ts(x)``,
    ``*.spec.ts(x)``, ``*.test.js`` and anything under ``tests/``, ``__tests__/``,
    ``spec/``, ``e2e/`` or ``cypress/``.
    """
    normalized = normalize_path(path)
    if not normalized:
        return False

    parts = path_parts(normalized)
    if any(part in _TEST_DIRS for part in parts[:-1]):
        return True

    name = _basename(normalized).lower()
    return any(pattern.match(name) for pattern in _TEST_FILE_RES)


def is_generated_path(path: str) -> bool:
    """True when the file is machine-generated.

    Covers minified/bundled assets, protobuf stubs, lockfiles, ``generated/`` and
    ``__generated__/`` trees, build output (``dist/``, ``build/``, ``.next/``,
    ``coverage/``), ``*.d.ts`` shipped inside ``node_modules`` and Alembic revisions under
    ``migrations/versions/``. Alembic revisions stay parseable — they are only *flagged*.
    """
    normalized = normalize_path(path)
    if not normalized:
        return False

    parts = path_parts(normalized)
    if any(part in _GENERATED_DIRS for part in parts[:-1]):
        return True

    for index in range(len(parts) - 1):
        if parts[index] in _MIGRATION_PARENT_DIRS and parts[index + 1] == "versions":
            return True

    lowered = normalized.lower()
    if lowered.endswith(".d.ts") and "node_modules" in parts:
        return True

    return _matches_any(normalized, _GENERATED_GLOBS)


def is_vendored_path(path: str) -> bool:
    """True when the file belongs to third-party code checked into the repository."""
    parts = path_parts(path)
    return any(part in _VENDOR_DIRS for part in parts)


def is_config_path(path: str) -> bool:
    """True when the file is configuration rather than application logic."""
    normalized = normalize_path(path)
    if not normalized:
        return False

    name = _basename(normalized).lower()
    if name in CONFIG_FILENAMES:
        return True
    if _extension(name) in CONFIG_EXTENSIONS:
        return True
    if _RC_FILE_RE.match(name) or _CONFIG_SUFFIX_RE.search(name):
        return True

    for prefix, _language in _FILENAME_PREFIXES:
        if name.startswith(prefix):
            return True

    return name.startswith("requirements") and name.endswith(".txt")


def is_documentation_path(path: str) -> bool:
    """True when the file is prose documentation (Markdown, reST, README, LICENSE ...)."""
    normalized = normalize_path(path)
    if not normalized:
        return False

    parts = path_parts(normalized)
    name = _basename(normalized).lower()
    extension = _extension(name)

    if extension in DOCUMENTATION_EXTENSIONS:
        return True
    # Extension-less conventions only: `security.py` is source, `SECURITY` is a policy doc.
    if not extension and _stem(name) in DOCUMENTATION_STEMS:
        return True
    return any(part in _DOC_DIRS for part in parts[:-1])


def should_index(path: str) -> bool:
    """True when a discovered file should be recorded in the repository index.

    A file is indexed when it is not vendored, not inside an ignored directory, does not
    match :data:`DEFAULT_IGNORE_GLOBS`, and either has a recognised language or is
    configuration/documentation. Generated-but-parseable files (Alembic revisions, for
    example) are still indexed; they carry ``is_generated=True`` so the risk engine can
    discount them.
    """
    normalized = normalize_path(path)
    if not normalized:
        return False

    if is_vendored_path(normalized):
        return False

    parts = path_parts(normalized)
    if any(part in DEFAULT_IGNORE_DIRS for part in parts[:-1]):
        return False

    if _matches_any(normalized, DEFAULT_IGNORE_GLOBS):
        return False

    if detect_language(normalized) in INDEXABLE_LANGUAGES:
        return True

    return is_config_path(normalized) or is_documentation_path(normalized)
