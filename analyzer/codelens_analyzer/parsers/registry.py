from __future__ import annotations

# Language -> parser resolution for the CodeLens analyzer.
#
# Concrete parser modules are imported lazily and cached per language, so that:
#
#   * importing `codelens_analyzer.parsers` stays cheap (no grammar loading at import
#     time), and
#   * a broken or missing parser module for one language degrades that language only —
#     a repository containing Python and TypeScript still gets its Python symbols when
#     the TypeScript grammar wheel is absent.
#
# `get_parser` returns a parser even when its tree-sitter grammar cannot be loaded: the
# parser then produces a `ParsedFile` carrying `parse_errors` (see `LanguageParser`),
# which is strictly more useful to the indexer than losing the file entirely. `None` is
# reserved for "this analyzer has no parser for that language at all".
import importlib
import logging
import threading
from typing import Any

from ..languages import detect_language
from ..models import ParsedFile
from .base import TS_LANGUAGE_NAMES, LanguageParser

logger = logging.getLogger(__name__)

__all__ = [
    "SUPPORTED_LANGUAGES",
    "clear_parser_cache",
    "get_parser",
    "parse_source",
    "register_parser",
    "supported_languages",
]

#: Analyzer language values (``app.models.enums.Language``) that have a parser.
SUPPORTED_LANGUAGES: frozenset[str] = frozenset(
    {"python", "javascript", "typescript", "tsx", "jsx"}
)

#: Convenience spellings accepted by :func:`get_parser`, mapped to canonical values.
_ALIASES: dict[str, str] = {
    "py": "python",
    "python3": "python",
    "js": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "node": "javascript",
    "ecmascript": "javascript",
    "ts": "typescript",
    "mts": "typescript",
    "cts": "typescript",
    "javascriptreact": "jsx",
    "typescriptreact": "tsx",
}

#: language -> (module, class name, constructor keyword arguments).
#:
#: ``jsx`` reuses :class:`JavaScriptParser` (the JavaScript grammar already accepts JSX)
#: and ``tsx`` uses ``TypeScriptParser(tsx=True)`` because TypeScript ships a separate
#: grammar in which ``<T>`` is JSX rather than a type assertion.
_PARSER_SPECS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "python": ("codelens_analyzer.parsers.python_parser", "PythonParser", {}),
    "javascript": ("codelens_analyzer.parsers.javascript_parser", "JavaScriptParser", {}),
    "jsx": ("codelens_analyzer.parsers.javascript_parser", "JavaScriptParser", {}),
    "typescript": ("codelens_analyzer.parsers.typescript_parser", "TypeScriptParser", {}),
    "tsx": ("codelens_analyzer.parsers.typescript_parser", "TypeScriptParser", {"tsx": True}),
}

#: Parser classes installed at runtime through :func:`register_parser`.
_REGISTERED: dict[str, type[LanguageParser]] = {}

#: Cached instances; a stored ``None`` is a negative result that is not retried.
_INSTANCES: dict[str, LanguageParser | None] = {}

_LOCK = threading.RLock()


def _canonical(language: str | None) -> str:
    """Normalise a user-supplied language string to a canonical analyzer value."""
    if not language:
        return ""
    key = str(language).strip().lower().lstrip(".")
    return _ALIASES.get(key, key)


def supported_languages() -> frozenset[str]:
    """Return every language that currently resolves to a parser.

    This is :data:`SUPPORTED_LANGUAGES` plus anything added via :func:`register_parser`.
    """
    with _LOCK:
        return SUPPORTED_LANGUAGES | frozenset(_REGISTERED)


def _load_class(language: str) -> type[LanguageParser] | None:
    """Return the parser class for ``language``, importing its module on first use."""
    registered = _REGISTERED.get(language)
    if registered is not None:
        return registered

    spec = _PARSER_SPECS.get(language)
    if spec is None:
        return None

    module_name, class_name, _kwargs = spec
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name == module_name:
            # Expected when the analyzer ships without a given language parser.
            logger.warning(
                "parser module '%s' for language '%s' is not installed", module_name, language
            )
        else:
            logger.exception(
                "parser module '%s' has an unsatisfied import for language '%s'",
                module_name,
                language,
            )
        return None
    except Exception:
        logger.exception(
            "could not import parser module '%s' for language '%s'", module_name, language
        )
        return None

    parser_cls = getattr(module, class_name, None)
    if parser_cls is None:
        logger.error("module '%s' does not define '%s'", module_name, class_name)
        return None
    if not (isinstance(parser_cls, type) and issubclass(parser_cls, LanguageParser)):
        logger.error("%s.%s is not a LanguageParser subclass", module_name, class_name)
        return None
    return parser_cls


def _instantiate(language: str, parser_cls: type[LanguageParser]) -> LanguageParser | None:
    """Instantiate ``parser_cls``, tolerating constructors without the spec kwargs."""
    _module, _name, kwargs = _PARSER_SPECS.get(language, ("", "", {}))
    if language in _REGISTERED:
        kwargs = {}

    instance: LanguageParser | None = None
    if kwargs:
        try:
            instance = parser_cls(**kwargs)
        except TypeError as exc:
            logger.debug(
                "%s(**%r) rejected (%s); retrying without arguments",
                parser_cls.__name__,
                kwargs,
                exc,
            )
        except Exception:
            logger.exception("constructing %s with %r failed", parser_cls.__name__, kwargs)

    if instance is None:
        try:
            instance = parser_cls()
        except Exception:
            logger.exception(
                "could not instantiate parser %s for '%s'", parser_cls.__name__, language
            )
            return None

    # `jsx`/`tsx` share a class with their base language; make the instance report the
    # requested Language enum value so `ParsedFile.language` matches the files table, and
    # pin the matching grammar in case the class ignored the constructor keyword.
    if getattr(instance, "language", None) != language and language in _PARSER_SPECS:
        try:
            instance.language = language
            instance.ts_language = TS_LANGUAGE_NAMES.get(language, instance.ts_language)
        except Exception as exc:
            logger.debug("could not set language=%r on %r: %s", language, instance, exc)
    return instance


def get_parser(language: str) -> LanguageParser | None:
    """Return a cached parser instance for ``language``, or ``None``.

    Parser modules are imported on first use and the resulting instance (or the negative
    result) is cached, so repeated calls during a repository scan are free.

    Args:
        language: An analyzer language value such as ``"python"``, ``"typescript"`` or
            ``"tsx"``. Common aliases (``"py"``, ``"js"``, ``"ts"``, ``".tsx"``) and any
            casing are accepted.

    Returns:
        A :class:`LanguageParser`, or ``None`` when no parser exists for the language or
        its module could not be imported. A parser whose tree-sitter grammar is missing is
        still returned — it yields files with populated ``parse_errors``.
    """
    key = _canonical(language)
    if not key:
        return None

    with _LOCK:
        if key in _INSTANCES:
            return _INSTANCES[key]
        if key not in SUPPORTED_LANGUAGES and key not in _REGISTERED:
            logger.debug("no parser registered for language '%s'", language)
            _INSTANCES[key] = None
            return None

        parser_cls = _load_class(key)
        instance = _instantiate(key, parser_cls) if parser_cls is not None else None
        _INSTANCES[key] = instance
        if instance is not None:
            logger.debug("resolved parser %r for language '%s'", instance, key)
        return instance


def register_parser(language: str, cls: type[LanguageParser]) -> None:
    """Register (or replace) the parser class used for ``language``.

    Lets a host application add a language — or swap in a test double — without editing
    the analyzer. Any cached instance for that language is discarded.

    Args:
        language: Analyzer language value the class should handle.
        cls: A concrete :class:`LanguageParser` subclass constructible with no arguments.

    Raises:
        TypeError: If ``cls`` is not a :class:`LanguageParser` subclass.
        ValueError: If ``language`` is empty.
    """
    key = _canonical(language)
    if not key:
        raise ValueError("language must be a non-empty string")
    if not (isinstance(cls, type) and issubclass(cls, LanguageParser)):
        raise TypeError(f"{cls!r} is not a LanguageParser subclass")
    with _LOCK:
        _REGISTERED[key] = cls
        _INSTANCES.pop(key, None)
    logger.debug("registered parser %s for language '%s'", cls.__name__, key)


def clear_parser_cache() -> None:
    """Discard every cached parser instance (keeps :func:`register_parser` entries)."""
    with _LOCK:
        _INSTANCES.clear()


def parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile | None:
    """Parse a single in-memory source file.

    Args:
        source: Raw file bytes (never a ``str`` — encoding is handled by the parser).
        path: Repository-relative path, used for language detection, ``is_test``
            classification and the resulting ``ParsedFile.path``.
        language: Optional override; detected from ``path`` (and a ``#!`` line) when
            omitted.

    Returns:
        A :class:`ParsedFile`, or ``None`` when the file's language has no parser
        (JSON, Markdown, an unknown extension, ...). Parse failures are reported through
        ``ParsedFile.parse_errors``, not by returning ``None``.
    """
    data = bytes(source or b"")
    resolved = _canonical(language) or _canonical(detect_language(path, data))
    parser = get_parser(resolved)
    if parser is None:
        logger.debug("no parser for %s (language=%s)", path, resolved or "unknown")
        return None
    return parser.parse(data, path)
