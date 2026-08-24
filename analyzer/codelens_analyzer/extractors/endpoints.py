from __future__ import annotations

# HTTP endpoint detection for the CodeLens analyzer.
#
# Knowing which symbols sit behind a public route is what turns "this function changed"
# into "this PR can break `POST /api/v1/drafts`", so endpoint detection feeds both the risk
# engine (`apis_affected`) and the PR summary.
#
# Six frameworks are recognised, from two kinds of evidence:
#
#   * **Decorators already captured on `ParsedFile.symbols`** — FastAPI/Starlette
#     (`@router.post("/x")`), Flask (`@app.route("/x", methods=[...])`) and NestJS
#     (`@Controller('users')` + `@Get(':id')`). These need nothing but the ParsedFile.
#   * **Registration calls** — Express (`app.get("/x", handler)`) and Django URLconfs
#     (`path("x/", view)`). `ParsedCall` records the callee but not its arguments, so the
#     route string can only be recovered from the file's text: pass `source` (the indexer
#     already holds the bytes) to enable those two frameworks and to pick up router
#     prefixes such as `APIRouter(prefix="/api/v1")`.
#
# Next.js app-router routes need neither: the method is the exported function name and the
# path is the directory (`app/users/[id]/route.ts` -> `/users/{id}`).
#
# Detection is pure text and AST metadata — no repository code is ever imported or
# executed — and every detector is individually guarded, so a malformed decorator costs
# one framework, never the file.
import logging
import re

from ..languages import normalize_path as _normalize_fs_path
from ..models import ParsedEndpoint, ParsedFile, ParsedSymbol
from .symbols import language_family

logger = logging.getLogger(__name__)

__all__ = [
    "ANY_METHOD",
    "FRAMEWORK_DJANGO",
    "FRAMEWORK_EXPRESS",
    "FRAMEWORK_FASTAPI",
    "FRAMEWORK_FLASK",
    "FRAMEWORK_NESTJS",
    "FRAMEWORK_NEXT",
    "HTTP_METHODS",
    "WEBSOCKET_METHOD",
    "detect_endpoints",
    "endpoint_key",
    "join_paths",
    "normalize_path",
]

#: Framework identifiers written to ``ParsedEndpoint.framework`` (build contract §10).
FRAMEWORK_FASTAPI = "fastapi"
FRAMEWORK_FLASK = "flask"
FRAMEWORK_DJANGO = "django-urls"
FRAMEWORK_EXPRESS = "express"
FRAMEWORK_NESTJS = "nestjs"
FRAMEWORK_NEXT = "next-app-router"

#: Uppercase HTTP verbs a route may declare.
HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"}
)

#: Sentinel for routes that accept any verb (Django URLconfs, ``app.use``, ``@All()``).
ANY_METHOD = "ANY"

#: Sentinel for FastAPI/Starlette websocket routes.
WEBSOCKET_METHOD = "WEBSOCKET"

_VERB_ATTRIBUTES: frozenset[str] = frozenset(method.lower() for method in HTTP_METHODS)

#: NestJS method decorator -> HTTP method.
_NEST_METHODS: dict[str, str] = {
    "Get": "GET",
    "Post": "POST",
    "Put": "PUT",
    "Patch": "PATCH",
    "Delete": "DELETE",
    "Options": "OPTIONS",
    "Head": "HEAD",
    "All": ANY_METHOD,
    "Sse": "GET",
}

#: Express router methods (``all``/``use`` mount every verb).
_EXPRESS_METHODS: dict[str, str] = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
    "head": "HEAD",
    "options": "OPTIONS",
    "all": ANY_METHOD,
    "use": ANY_METHOD,
}

#: File names that make a directory a Next.js app-router route handler.
_NEXT_ROUTE_FILES: frozenset[str] = frozenset(
    {"route.ts", "route.tsx", "route.js", "route.jsx", "route.mjs"}
)

_PAIRS: dict[str, str] = {"(": ")", "[": "]", "{": "}"}
_CLOSERS: frozenset[str] = frozenset(")]}")

_DOTTED_HEAD_RE = re.compile(r"^([A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*)")
_KWARG_RE = re.compile(r"^([A-Za-z_$][\w$]*)\s*=(?!=)\s*(.+)$", re.DOTALL)
_IDENTIFIER_PATH_RE = re.compile(r"^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*$")
_PY_ROUTER_FACTORY_RE = re.compile(
    r"(?<![\w.])([A-Za-z_]\w*)\s*=\s*(?:[\w.]*\.)?(APIRouter|Blueprint|Router)\s*\("
)
_DJANGO_ROUTE_RE = re.compile(r"(?<![\w.])(?:path|re_path|url)\s*\(")
_EXPRESS_APP_RE = re.compile(
    r"(?<![\w.])([A-Za-z_$][\w$]*)\s*=\s*(?:express\s*\(\s*\)|"
    r"(?:express\s*\.\s*)?Router\s*\(|require\s*\(\s*['\"]express['\"]\s*\)\s*\(\s*\))"
)
_EXPRESS_ROUTE_RE = re.compile(
    r"(?<![\w.])([A-Za-z_$][\w$]*)\s*\.\s*"
    r"(get|post|put|patch|delete|head|options|all|use)\s*\("
)
_DJANGO_NAMED_GROUP_RE = re.compile(r"\(\?P<(\w+)>[^)]*\)")
_DJANGO_CONVERTER_RE = re.compile(r"<(?:\w+:)?(\w+)>")

#: Fallback Express receiver names accepted when the file imports express but no
#: ``const app = express()`` assignment is visible (re-exported routers, TS classes ...).
_DEFAULT_EXPRESS_RECEIVERS: frozenset[str] = frozenset({"app", "router", "api", "server"})

#: Upper bound on endpoints returned for one file; a generated URLconf can be enormous.
_MAX_ENDPOINTS_PER_FILE = 500


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def normalize_path(p: str) -> str:
    """Normalise an HTTP route path.

    Query strings and fragments are dropped, duplicate slashes collapse, exactly one
    leading slash is guaranteed and a trailing slash is removed (except for the root path),
    so ``"users/"``, ``"/users"`` and ``"//users//"`` all become ``"/users"``.

    Args:
        p: A raw route path from a decorator, a URLconf or a directory name.

    Returns:
        The normalised path; ``"/"`` for empty input.
    """
    text = str(p or "").strip().replace("\\", "/")
    for separator in ("?", "#"):
        if separator in text:
            text = text.split(separator, 1)[0]
    text = text.strip()
    if not text:
        return "/"
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    if len(text) > 1:
        text = text.rstrip("/") or "/"
    return text


def join_paths(*parts: str) -> str:
    """Join a router prefix and a route into one normalised path.

    ``join_paths("/api/v1", "users/{id}")`` -> ``"/api/v1/users/{id}"``. Empty parts are
    ignored, so a missing prefix is harmless.
    """
    segments: list[str] = []
    for part in parts:
        cleaned = str(part or "").strip().replace("\\", "/").strip("/")
        if cleaned:
            segments.append(cleaned)
    return normalize_path("/" + "/".join(segments))


def endpoint_key(method: str, path: str) -> str:
    """Return the canonical ``"METHOD /path"`` identity of an endpoint.

    Used to de-duplicate endpoints across files and to match a changed handler against the
    routes recorded on a previous commit.
    """
    return f"{str(method or '').strip().upper() or ANY_METHOD} {normalize_path(path)}"


# ---------------------------------------------------------------------------
# Tiny expression scanners (no repository code is ever executed)
# ---------------------------------------------------------------------------


def _skip_string(text: str, index: int) -> int:
    """Return the index just past the string literal starting at ``index``."""
    length = len(text)
    quote = text[index]
    if text.startswith(quote * 3, index):
        end = text.find(quote * 3, index + 3)
        return length if end == -1 else end + 3
    cursor = index + 1
    while cursor < length:
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == quote:
            return cursor + 1
        cursor += 1
    return length


def _balanced(text: str, start: int, *, hash_comments: bool = False) -> int | None:
    """Return the index of the bracket closing the one at ``start``, or ``None``."""
    opener = text[start] if start < len(text) else ""
    if opener not in _PAIRS:
        return None
    depth = 0
    index = start
    length = len(text)
    while index < length:
        char = text[index]
        if char in "\"'`":
            index = _skip_string(text, index)
            continue
        if hash_comments and char == "#":
            newline = text.find("\n", index)
            index = length if newline == -1 else newline + 1
            continue
        if not hash_comments and char == "/" and index + 1 < length:
            if text[index + 1] == "/":
                newline = text.find("\n", index)
                index = length if newline == -1 else newline + 1
                continue
            if text[index + 1] == "*":
                closing = text.find("*/", index + 2)
                index = length if closing == -1 else closing + 2
                continue
        if char in _PAIRS:
            depth += 1
        elif char in _CLOSERS:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _split_args(text: str) -> list[str]:
    """Split a call's argument text on top-level commas."""
    args: list[str] = []
    depth = 0
    start = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in "\"'`":
            index = _skip_string(text, index)
            continue
        if char in _PAIRS:
            depth += 1
        elif char in _CLOSERS:
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            args.append(text[start:index])
            start = index + 1
        index += 1
    args.append(text[start:])
    return [arg.strip() for arg in args if arg.strip()]


def _string_literal(token: str) -> str | None:
    """Return the value of a leading string literal in ``token``, or ``None``.

    Handles Python prefixes (``r"..."``, ``f"..."``), triple quotes and JavaScript template
    literals without substitutions. Escapes are only unescaped for quotes and backslashes,
    which is all a route path can contain.
    """
    text = (token or "").strip()
    if not text:
        return None
    index = 0
    while index < len(text) and index < 3 and text[index].isalpha():
        index += 1
    if index >= len(text) or text[index] not in "\"'`":
        return None
    quote = text[index]
    if text.startswith(quote * 3, index):
        body_start = index + 3
        end = text.find(quote * 3, body_start)
        body = text[body_start:] if end == -1 else text[body_start:end]
    else:
        body_start = index + 1
        cursor = body_start
        body = text[body_start:]
        while cursor < len(text):
            if text[cursor] == "\\":
                cursor += 2
                continue
            if text[cursor] == quote:
                body = text[body_start:cursor]
                break
            cursor += 1
    if quote == "`" and "${" in body:
        return None
    return body.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")


def _parse_call_expression(text: str, *, hash_comments: bool = False) -> tuple[str, str] | None:
    """Split ``@app.get("/x", ...)`` into ``("app.get", '"/x", ...')``.

    A leading ``@`` is optional and a decorator used without parentheses (``@Get``) yields
    an empty argument string.

    Returns:
        ``(dotted_name, argument_text)`` or ``None`` when the text is not a call-like
        expression.
    """
    raw = str(text or "").strip()
    if raw.startswith("@"):
        raw = raw[1:].lstrip()
    match = _DOTTED_HEAD_RE.match(raw)
    if not match:
        return None
    name = re.sub(r"\s+", "", match.group(1))
    rest = raw[match.end() :].lstrip()
    if not rest.startswith("("):
        return name, ""
    end = _balanced(rest, 0, hash_comments=hash_comments)
    return name, rest[1:end] if end is not None else rest[1:]


def _kwarg_value(args_text: str, name: str) -> str | None:
    """Return the raw expression assigned to keyword argument ``name``."""
    for arg in _split_args(args_text):
        match = _KWARG_RE.match(arg)
        if match and match.group(1) == name:
            return match.group(2).strip()
    return None


def _first_string_arg(args_text: str, keywords: tuple[str, ...] = ()) -> str | None:
    """Return the first positional string argument, falling back to named ones."""
    args = _split_args(args_text)
    for arg in args:
        if _KWARG_RE.match(arg):
            break
        value = _string_literal(arg)
        if value is not None:
            return value
        break
    for keyword in keywords:
        raw = _kwarg_value(args_text, keyword)
        if raw is not None:
            value = _string_literal(raw)
            if value is not None:
                return value
    return None


def _string_list(raw: str | None) -> list[str]:
    """Parse ``["GET", "POST"]`` / ``("GET",)`` / ``"GET"`` into a list of strings."""
    if not raw:
        return []
    text = raw.strip()
    single = _string_literal(text)
    if single is not None:
        return [single]
    if text[:1] in "([{" and len(text) > 1:
        end = _balanced(text, 0)
        inner = text[1:end] if end is not None else text[1:]
        values = [_string_literal(item) for item in _split_args(inner)]
        return [value for value in values if value]
    return []


def _line_of(text: str, index: int) -> int:
    """Return the 1-based line number of ``index`` inside ``text``."""
    return text.count("\n", 0, index) + 1


def _as_text(source: str | bytes | None) -> str:
    """Coerce optional source input to ``str`` without ever raising."""
    if source is None:
        return ""
    if isinstance(source, str):
        return source
    try:
        return bytes(source).decode("utf-8", "replace")
    except Exception:  # pragma: no cover - exotic buffer types
        return ""


# ---------------------------------------------------------------------------
# Shared ParsedFile helpers
# ---------------------------------------------------------------------------


def _imports_any(parsed: ParsedFile, prefixes: tuple[str, ...]) -> bool:
    """True when the file imports a module starting with any of ``prefixes``."""
    for statement in parsed.imports or ():
        if statement is None:
            continue
        module = (statement.module or "").strip().lower()
        if module.startswith(prefixes):
            return True
    return False


def _symbol_at_line(parsed: ParsedFile, line: int) -> ParsedSymbol | None:
    """Return the innermost symbol whose span contains ``line``."""
    best: ParsedSymbol | None = None
    best_size = -1
    for symbol in parsed.symbols or ():
        if symbol is None:
            continue
        span = symbol.span
        if span.start_line <= line <= span.end_line:
            size = span.end_line - span.start_line
            if best is None or size <= best_size:
                best = symbol
                best_size = size
    return best


def _endpoint(
    *, method: str, path: str, handler: str, framework: str, line: int
) -> ParsedEndpoint:
    """Build a normalised :class:`ParsedEndpoint`."""
    return ParsedEndpoint(
        method=(method or ANY_METHOD).strip().upper(),
        path=normalize_path(path),
        handler_qualified_name=(handler or "").strip(),
        framework=(framework or "").strip().lower(),
        line=max(0, int(line or 0)),
    )


# ---------------------------------------------------------------------------
# Python: FastAPI / Starlette / Flask decorators
# ---------------------------------------------------------------------------


def _python_framework_hint(parsed: ParsedFile) -> str | None:
    """Guess the web framework a Python module uses from its imports."""
    fastapi = _imports_any(parsed, ("fastapi", "starlette"))
    flask = _imports_any(parsed, ("flask",))
    if fastapi and not flask:
        return FRAMEWORK_FASTAPI
    if flask and not fastapi:
        return FRAMEWORK_FLASK
    return None


def _python_framework_for(attribute: str, hint: str | None) -> str:
    """Pick the framework for a decorator attribute.

    ``@app.route`` is Flask unless the file clearly imports FastAPI/Starlette; the verb
    shortcuts (``@app.get``) are FastAPI unless the file clearly imports Flask (Flask 2.0
    added the same shortcuts).
    """
    if attribute == "route":
        return hint or FRAMEWORK_FLASK
    return hint or FRAMEWORK_FASTAPI


def _python_router_prefixes(source_text: str) -> dict[str, str]:
    """Map router variable names to the prefix they were constructed with.

    Recognises ``router = APIRouter(prefix="/api/v1")`` and
    ``bp = Blueprint("bp", __name__, url_prefix="/admin")``.
    """
    prefixes: dict[str, str] = {}
    if not source_text:
        return prefixes
    for match in _PY_ROUTER_FACTORY_RE.finditer(source_text):
        variable = match.group(1)
        open_index = match.end() - 1
        end = _balanced(source_text, open_index, hash_comments=True)
        if end is None:
            continue
        args = source_text[open_index + 1 : end]
        raw = _kwarg_value(args, "prefix") or _kwarg_value(args, "url_prefix")
        value = _string_literal(raw) if raw else None
        prefixes[variable] = value or ""
    return prefixes


def _lookup_prefix(prefixes: dict[str, str], receiver: str) -> str:
    """Resolve the prefix registered for a decorator receiver such as ``api_router``."""
    if not prefixes or not receiver:
        return ""
    if receiver in prefixes:
        return prefixes[receiver]
    head = receiver.split(".", 1)[0]
    return prefixes.get(head, "")


def _python_decorator_endpoints(parsed: ParsedFile, source_text: str) -> list[ParsedEndpoint]:
    """Detect FastAPI/Starlette and Flask routes from symbol decorators."""
    if language_family(parsed.language) != "python":
        return []
    prefixes = _python_router_prefixes(source_text)
    hint = _python_framework_hint(parsed)
    found: list[ParsedEndpoint] = []

    for symbol in parsed.symbols or ():
        if symbol is None or not symbol.decorators:
            continue
        for decorator in symbol.decorators:
            expression = _parse_call_expression(decorator, hash_comments=True)
            if expression is None:
                continue
            dotted, args = expression
            if "." not in dotted:
                continue
            receiver, _, attribute = dotted.rpartition(".")
            attribute = attribute.lower()

            if attribute in _VERB_ATTRIBUTES:
                methods = [attribute.upper()]
            elif attribute == "websocket":
                methods = [WEBSOCKET_METHOD]
            elif attribute in ("route", "api_route"):
                methods = [
                    method.strip().upper()
                    for method in _string_list(_kwarg_value(args, "methods"))
                    if method.strip()
                ] or ["GET"]
            else:
                continue

            route = _first_string_arg(args, ("path", "rule"))
            if route is None:
                continue

            framework = _python_framework_for(attribute, hint)
            path = join_paths(_lookup_prefix(prefixes, receiver), route)
            for method in methods:
                found.append(
                    _endpoint(
                        method=method,
                        path=path,
                        handler=symbol.qualified_name,
                        framework=framework,
                        line=symbol.span.start_line,
                    )
                )
    return found


# ---------------------------------------------------------------------------
# Python: Django URLconfs
# ---------------------------------------------------------------------------


def _django_route_to_path(route: str) -> str:
    """Convert a Django route pattern into a readable path.

    ``r"^users/(?P<pk>\\d+)/$"`` -> ``/users/{pk}`` and ``"users/<int:pk>/"`` ->
    ``/users/{pk}``.
    """
    text = (route or "").strip()
    text = text.lstrip("^")
    if text.endswith("$"):
        text = text[:-1]
    text = _DJANGO_NAMED_GROUP_RE.sub(r"{\1}", text)
    text = _DJANGO_CONVERTER_RE.sub(r"{\1}", text)
    return normalize_path(text)


def _handler_identifier(expression: str) -> str:
    """Extract the view name from a URLconf handler expression."""
    text = (expression or "").strip()
    if not text:
        return ""
    text = text.split("(", 1)[0].strip()
    if text.endswith(".as_view"):
        text = text[: -len(".as_view")]
    return text if _IDENTIFIER_PATH_RE.match(text) else ""


def _django_endpoints(parsed: ParsedFile, source_text: str) -> list[ParsedEndpoint]:
    """Detect Django URLconf routes (``path`` / ``re_path`` / ``url``)."""
    if language_family(parsed.language) != "python" or not source_text:
        return []
    basename = _normalize_fs_path(parsed.path).rsplit("/", 1)[-1].lower()
    if not basename.endswith("urls.py") and "urlpatterns" not in source_text:
        return []

    found: list[ParsedEndpoint] = []
    for match in _DJANGO_ROUTE_RE.finditer(source_text):
        open_index = match.end() - 1
        end = _balanced(source_text, open_index, hash_comments=True)
        if end is None:
            continue
        args = _split_args(source_text[open_index + 1 : end])
        if len(args) < 2:
            continue
        route = _string_literal(args[0])
        if route is None:
            continue
        handler_expression = args[1]
        if handler_expression.startswith("include"):
            continue
        handler = _handler_identifier(handler_expression)
        if not handler:
            continue
        found.append(
            _endpoint(
                method=ANY_METHOD,
                path=_django_route_to_path(route),
                handler=handler,
                framework=FRAMEWORK_DJANGO,
                line=_line_of(source_text, match.start()),
            )
        )
    return found


# ---------------------------------------------------------------------------
# JavaScript: Express
# ---------------------------------------------------------------------------


def _express_receivers(parsed: ParsedFile, source_text: str) -> set[str]:
    """Collect the variable names that hold an Express app or router."""
    receivers = {match.group(1) for match in _EXPRESS_APP_RE.finditer(source_text)}
    if _imports_any(parsed, ("express",)):
        receivers |= _DEFAULT_EXPRESS_RECEIVERS
    return receivers


def _express_endpoints(parsed: ParsedFile, source_text: str) -> list[ParsedEndpoint]:
    """Detect Express routes and router mounts from registration calls."""
    if language_family(parsed.language) != "js" or not source_text:
        return []
    if "express" not in source_text and "Router" not in source_text:
        return []

    receivers = _express_receivers(parsed, source_text)
    if not receivers:
        return []

    matches: list[tuple[str, str, list[str], int]] = []
    mounts: dict[str, str] = {}
    for match in _EXPRESS_ROUTE_RE.finditer(source_text):
        receiver, verb = match.group(1), match.group(2)
        if receiver not in receivers:
            continue
        open_index = match.end() - 1
        end = _balanced(source_text, open_index)
        if end is None:
            continue
        args = _split_args(source_text[open_index + 1 : end])
        if not args:
            continue
        route = _string_literal(args[0])
        if route is None:
            continue
        line = _line_of(source_text, match.start())
        matches.append((receiver, verb, args, line))
        if verb == "use" and len(args) > 1:
            mounted = _handler_identifier(args[1])
            if mounted and mounted in receivers:
                mounts[mounted] = route

    found: list[ParsedEndpoint] = []
    for receiver, verb, args, line in matches:
        route = _string_literal(args[0]) or "/"
        handler_expression = args[1] if len(args) > 1 else ""
        handler = _handler_identifier(handler_expression)
        if not handler:
            owner = _symbol_at_line(parsed, line)
            handler = owner.qualified_name if owner is not None else ""
        found.append(
            _endpoint(
                method=_EXPRESS_METHODS.get(verb, ANY_METHOD),
                path=join_paths(mounts.get(receiver, ""), route),
                handler=handler,
                framework=FRAMEWORK_EXPRESS,
                line=line,
            )
        )
    return found


# ---------------------------------------------------------------------------
# TypeScript: NestJS controllers
# ---------------------------------------------------------------------------


def _nest_endpoints(parsed: ParsedFile, source_text: str) -> list[ParsedEndpoint]:
    """Detect NestJS routes by pairing ``@Controller`` classes with method decorators."""
    del source_text  # NestJS routes are fully described by the captured decorators.
    if language_family(parsed.language) != "js":
        return []

    controllers: dict[str, str] = {}
    for symbol in parsed.symbols or ():
        if symbol is None or symbol.symbol_type != "class" or not symbol.decorators:
            continue
        for decorator in symbol.decorators:
            expression = _parse_call_expression(decorator)
            if expression is None or expression[0] != "Controller":
                continue
            controllers[symbol.qualified_name] = _first_string_arg(
                expression[1], ("path",)
            ) or ""
            break
    if not controllers:
        return []

    found: list[ParsedEndpoint] = []
    for symbol in parsed.symbols or ():
        if symbol is None or not symbol.decorators:
            continue
        prefix = controllers.get(symbol.parent_qualified_name or "")
        if prefix is None:
            continue
        for decorator in symbol.decorators:
            expression = _parse_call_expression(decorator)
            if expression is None:
                continue
            method = _NEST_METHODS.get(expression[0])
            if method is None:
                continue
            route = _first_string_arg(expression[1], ("path",)) or ""
            found.append(
                _endpoint(
                    method=method,
                    path=join_paths(prefix, route),
                    handler=symbol.qualified_name,
                    framework=FRAMEWORK_NESTJS,
                    line=symbol.span.start_line,
                )
            )
    return found


# ---------------------------------------------------------------------------
# Next.js app router
# ---------------------------------------------------------------------------


def _next_segment(part: str) -> str:
    """Convert one Next.js path segment into a template segment.

    ``[id]`` -> ``{id}``, ``[...slug]`` -> ``{slug}``, ``[[...slug]]`` -> ``{slug}``.
    """
    text = part.strip()
    while text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    if text != part.strip():
        text = text.lstrip(".")
        return "{" + text + "}" if text else ""
    return text


def _next_endpoints(parsed: ParsedFile, source_text: str) -> list[ParsedEndpoint]:
    """Detect Next.js app-router handlers (``app/**/route.ts`` exporting ``GET`` ...)."""
    del source_text  # The path comes from the directory and the method from the export.
    if language_family(parsed.language) != "js":
        return []
    path = _normalize_fs_path(parsed.path)
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2 or parts[-1].lower() not in _NEXT_ROUTE_FILES:
        return []

    directories = parts[:-1]
    lowered = [part.lower() for part in directories]
    if "app" not in lowered:
        return []
    app_index = len(lowered) - 1 - lowered[::-1].index("app")

    segments: list[str] = []
    for part in directories[app_index + 1 :]:
        if part.startswith("@") or part.startswith("_"):
            continue
        if part.startswith("(") and part.endswith(")"):
            continue
        segment = _next_segment(part)
        if segment:
            segments.append(segment)
    route = join_paths(*segments)

    found: list[ParsedEndpoint] = []
    for symbol in parsed.symbols or ():
        if symbol is None or not symbol.is_exported:
            continue
        name = (symbol.name or "").strip()
        if name not in HTTP_METHODS:
            continue
        found.append(
            _endpoint(
                method=name,
                path=route,
                handler=symbol.qualified_name,
                framework=FRAMEWORK_NEXT,
                line=symbol.span.start_line,
            )
        )
    return found


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _existing_endpoints(parsed: ParsedFile, source_text: str) -> list[ParsedEndpoint]:
    """Re-normalise endpoints a parser already attached to the file."""
    del source_text
    return [
        _endpoint(
            method=endpoint.method,
            path=endpoint.path,
            handler=endpoint.handler_qualified_name,
            framework=endpoint.framework or "unknown",
            line=endpoint.line,
        )
        for endpoint in parsed.endpoints or ()
        if endpoint is not None
    ]


def detect_endpoints(
    parsed: ParsedFile, source: str | bytes | None = None
) -> list[ParsedEndpoint]:
    """Detect the HTTP routes a parsed file exposes.

    Supported frameworks and the evidence each one needs:

    ==================  ==========================================================
    ``fastapi``         ``@app.get("/x")`` / ``@router.api_route(..., methods=[..])``
    ``flask``           ``@app.route("/x", methods=["POST"])`` (one endpoint per verb)
    ``django-urls``     ``path("x/", view)`` in a ``urls.py`` — needs ``source``
    ``express``         ``app.get("/x", handler)`` / ``app.use("/x", router)`` — needs
                        ``source``
    ``nestjs``          ``@Controller('users')`` + ``@Get(':id')``
    ``next-app-router`` ``app/users/[id]/route.ts`` exporting ``GET`` / ``POST`` / ...
    ==================  ==========================================================

    Args:
        parsed: The parsed file. Endpoints already present on it are re-normalised and
            merged into the result, so calling this twice is idempotent.
        source: Optional file text. ``ParsedCall`` records a callee but not its arguments,
            so Express routes, Django URLconfs and router prefixes
            (``APIRouter(prefix=...)``, ``Blueprint(url_prefix=...)``) can only be
            recovered when the source is supplied. Everything else works without it.

    Returns:
        De-duplicated endpoints with uppercase methods, normalised paths and lowercase
        framework names, ordered by path then method. Never raises: a detector that fails
        is logged and skipped.
    """
    source_text = _as_text(source)
    detectors = (
        _existing_endpoints,
        _python_decorator_endpoints,
        _django_endpoints,
        _nest_endpoints,
        _express_endpoints,
        _next_endpoints,
    )

    collected: list[ParsedEndpoint] = []
    for detector in detectors:
        try:
            collected.extend(detector(parsed, source_text))
        except Exception:
            logger.exception(
                "endpoint detector %s failed for %s", detector.__name__, parsed.path
            )

    seen: set[tuple[str, str, str, str]] = set()
    unique: list[ParsedEndpoint] = []
    for endpoint in collected:
        if not endpoint.method or not endpoint.framework:
            continue
        key = (
            endpoint.method,
            endpoint.path,
            endpoint.handler_qualified_name,
            endpoint.framework,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(endpoint)
        if len(unique) >= _MAX_ENDPOINTS_PER_FILE:
            logger.warning(
                "endpoint cap reached for %s; %d additional routes ignored",
                parsed.path,
                len(collected) - len(unique),
            )
            break

    unique.sort(key=lambda item: (item.path, item.method, item.line))
    return unique
