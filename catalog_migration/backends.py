"""Execution adapters for JMESPath and the two optional JSONPath backends.

The JSONPath adapters mirror exactly how Parsel wires its optional backends
(``parsel.selector._jsonpath_backend``): ``jsonpath-rfc9535`` is preferred and
uses its default environment; ``python-jsonpath`` is used in strict RFC 9535
mode. Every run reports the concrete engine, backend and version that produced
the values, so replay records never claim a backend that did not execute.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from importlib import metadata as importlib_metadata
from typing import Any

JMESPATH_BACKEND = "jmespath"
RFC9535_BACKEND = "jsonpath-rfc9535"
PYTHON_JSONPATH_BACKEND = "python-jsonpath"

_JSONPATH_BACKEND_SPECS: tuple[dict[str, str], ...] = (
    {
        "name": RFC9535_BACKEND,
        "module": "jsonpath_rfc9535",
        "distribution": "jsonpath-rfc9535",
        "mode": "rfc9535",
    },
    {
        "name": PYTHON_JSONPATH_BACKEND,
        "module": "jsonpath",
        "distribution": "python-jsonpath",
        "mode": "strict-rfc9535",
    },
)


@dataclass
class EngineOutput:
    """Raw extraction result plus provenance for one query execution."""

    engine: str
    backend: str
    query: str
    values: list[Any] = field(default_factory=list)
    node_count: int = 0
    error: str | None = None
    version: str | None = None
    transport: str = "direct-library"

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class BackendInfo:
    name: str
    module: str
    mode: str
    available: bool
    version: str | None = None

    def as_record(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "module": self.module,
            "mode": self.mode,
            "available": self.available,
            "version": self.version,
        }


def _distribution_version(distribution: str, module: Any) -> str | None:
    try:
        return importlib_metadata.version(distribution)
    except importlib_metadata.PackageNotFoundError:
        return getattr(module, "__version__", None)


def jmespath_version() -> str | None:
    try:
        import jmespath  # noqa: PLC0415

        return getattr(jmespath, "__version__", None)
    except ImportError:
        return None


def jmespath_available() -> bool:
    return importlib.util.find_spec("jmespath") is not None


def available_jsonpath_backends() -> list[BackendInfo]:
    """Return the two Parsel-supported JSONPath backends with availability."""
    infos: list[BackendInfo] = []
    for spec in _JSONPATH_BACKEND_SPECS:
        module_name = spec["module"]
        spec_module = importlib.util.find_spec(module_name)
        version = None
        if spec_module is not None:
            try:
                module = __import__(module_name)
            except ImportError:
                module = None
            if module is not None:
                version = _distribution_version(spec["distribution"], module)
        infos.append(
            BackendInfo(
                name=spec["name"],
                module=module_name,
                mode=spec["mode"],
                available=spec_module is not None,
                version=version,
            )
        )
    return infos


def select_jsonpath_backend(preferred: str = "auto") -> BackendInfo | None:
    """Select a backend honoring Parsel's precedence (RFC 9535 first)."""
    infos = {info.name: info for info in available_jsonpath_backends()}
    if preferred != "auto":
        return infos.get(preferred) if infos[preferred].available else None
    for spec in _JSONPATH_BACKEND_SPECS:
        info = infos[spec["name"]]
        if info.available:
            return info
    return None


def run_jmespath(query: str, data: Any) -> EngineOutput:
    """Run a JMESPath query exactly as ``Selector.jmespath`` calls it."""
    try:
        import jmespath  # noqa: PLC0415
    except ImportError as error:
        return EngineOutput(
            engine=JMESPATH_BACKEND,
            backend=JMESPATH_BACKEND,
            query=query,
            error=f"jmespath is not installed: {error}",
        )
    try:
        result = jmespath.search(query, data)
    except Exception as error:
        return EngineOutput(
            engine=JMESPATH_BACKEND,
            backend=JMESPATH_BACKEND,
            query=query,
            error=f"{type(error).__name__}: {error}",
            version=getattr(jmespath, "__version__", None),
        )
    values = (
        [] if result is None else (result if isinstance(result, list) else [result])
    )
    return EngineOutput(
        engine=JMESPATH_BACKEND,
        backend=JMESPATH_BACKEND,
        query=query,
        values=values,
        node_count=len(values),
        version=getattr(jmespath, "__version__", None),
    )


_compiled_cache: dict[tuple[str, str], Any] = {}


def _compile_python_jsonpath(query: str) -> tuple[Any, type[Exception]]:
    import jsonpath  # noqa: PLC0415
    from jsonpath import JSONPathEnvironment  # noqa: PLC0415

    cache_key = (PYTHON_JSONPATH_BACKEND, query)
    if cache_key not in _compiled_cache:
        environment = JSONPathEnvironment(strict=True)
        _compiled_cache[cache_key] = environment.compile(query)
    return _compiled_cache[cache_key], jsonpath.JSONPathError


def _compile_rfc9535(query: str) -> tuple[Any, type[Exception]]:
    import jsonpath_rfc9535  # noqa: PLC0415

    cache_key = (RFC9535_BACKEND, query)
    if cache_key not in _compiled_cache:
        environment = jsonpath_rfc9535.JSONPathEnvironment()
        _compiled_cache[cache_key] = environment.compile(query)
    return _compiled_cache[cache_key], jsonpath_rfc9535.JSONPathError


def _values_from_rfc9535(compiled: Any, data: Any) -> list[Any]:
    matches = compiled.find(data)
    values = getattr(matches, "values", None)
    if callable(values):
        return list(values())
    if isinstance(matches, list):
        return [match.value if hasattr(match, "value") else match for match in matches]
    return list(matches)


def run_jsonpath(backend_name: str, query: str, data: Any) -> EngineOutput:
    """Run a JSONPath query on the named backend with Parsel-matching settings."""
    info = next(
        (info for info in available_jsonpath_backends() if info.name == backend_name),
        None,
    )
    if info is None:
        return EngineOutput(
            engine="jsonpath",
            backend=backend_name,
            query=query,
            error=f"unknown JSONPath backend {backend_name!r}",
        )
    if not info.available:
        return EngineOutput(
            engine="jsonpath",
            backend=backend_name,
            query=query,
            error=f"{backend_name} ({info.module}) is not installed in this replay runner",
            version=info.version,
        )
    try:
        if backend_name == PYTHON_JSONPATH_BACKEND:
            compiled, error_cls = _compile_python_jsonpath(query)
            try:
                values = list(compiled.findall(data))
            except error_cls as error:
                return EngineOutput(
                    engine="jsonpath",
                    backend=backend_name,
                    query=query,
                    error=f"{type(error).__name__}: {error}",
                    version=info.version,
                )
        elif backend_name == RFC9535_BACKEND:
            compiled, error_cls = _compile_rfc9535(query)
            try:
                values = _values_from_rfc9535(compiled, data)
            except error_cls as error:
                return EngineOutput(
                    engine="jsonpath",
                    backend=backend_name,
                    query=query,
                    error=f"{type(error).__name__}: {error}",
                    version=info.version,
                )
        else:
            return EngineOutput(
                engine="jsonpath",
                backend=backend_name,
                query=query,
                error=f"unsupported JSONPath backend {backend_name!r}",
            )
    except Exception as error:
        return EngineOutput(
            engine="jsonpath",
            backend=backend_name,
            query=query,
            error=f"{type(error).__name__}: {error}",
            version=info.version,
        )
    return EngineOutput(
        engine="jsonpath",
        backend=backend_name,
        query=query,
        values=values,
        node_count=len(values),
        version=info.version,
    )


def run_parsel_jsonpath(query: str, data: Any) -> EngineOutput:
    """Run JSONPath through Parsel's own ``Selector.jsonpath`` integration.

    This is the production-faithful path: Parsel resolves the backend with its
    own precedence and wraps matches as Selectors; ``Selector.get`` returns the
    raw matched root for JSON selectors.
    """
    try:
        from parsel import Selector  # noqa: PLC0415
        from parsel.selector import _jsonpath_backend  # noqa: PLC0415
    except ImportError as error:
        return EngineOutput(
            engine="jsonpath",
            backend="parsel",
            query=query,
            error=f"parsel is not importable: {error}",
        )
    try:
        backend_module = _jsonpath_backend()[2].__module__.split(".")[0]
        backend_name = (
            RFC9535_BACKEND
            if backend_module == "jsonpath_rfc9535"
            else PYTHON_JSONPATH_BACKEND
        )
        selector = Selector(text=json.dumps(data, ensure_ascii=False, default=str))
        selector_list = selector.jsonpath(query)
        values = [item.get() for item in selector_list]
    except Exception as error:
        return EngineOutput(
            engine="jsonpath",
            backend="parsel",
            query=query,
            error=f"{type(error).__name__}: {error}",
            transport="parsel.Selector.jsonpath",
        )
    info = next(
        (info for info in available_jsonpath_backends() if info.name == backend_name),
        None,
    )
    return EngineOutput(
        engine="jsonpath",
        backend=backend_name,
        query=query,
        values=values,
        node_count=len(values),
        version=info.version if info else None,
        transport="parsel.Selector.jsonpath",
    )


def parsel_available() -> bool:
    return importlib.util.find_spec("parsel") is not None


def run_query(engine: str, backend: str, query: str, data: Any) -> EngineOutput:
    """Dispatch a query by engine/backend label used in replay records."""
    if engine == JMESPATH_BACKEND:
        return run_jmespath(query, data)
    if backend == "parsel":
        return run_parsel_jsonpath(query, data)
    return run_jsonpath(backend, query, data)


def environment_summary() -> dict[str, Any]:
    """Collect the concrete execution environment for a replay record."""
    parsel_version: str | None = None
    parsel_file: str | None = None
    if parsel_available():
        try:
            import parsel  # noqa: PLC0415
        except ImportError:
            parsel_module = None
        else:
            parsel_module = parsel
        if parsel_module is not None:
            parsel_version = getattr(parsel_module, "__version__", None)
            parsel_file = parsel_module.__file__
    return {
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "parsel_version": parsel_version,
        "parsel_file": parsel_file,
        "jmespath": jmespath_version(),
        "jsonpath_backends": [
            info.as_record() for info in available_jsonpath_backends()
        ],
    }


def common_subset_features(query: str) -> list[str]:
    """Best-effort feature audit for the RFC 9535 common subset.

    Queries in this manifest use only dot members, bracket wildcard ``[*]`` and
    simple paths, which behave identically in both Parsel JSONPath backends.
    Filters, slices, recursive descent and extensions are flagged here so the
    gate does not assume cross-backend equivalence without a real run.
    """
    features: list[str] = []
    if "?" in query:
        features.append("filter")
    if ".." in query:
        features.append("recursive-descent")
    if "[" in query and "*" not in query:
        features.append("bracket-index-or-slice")
    if "~" in query or "|" in query or "#" in query:
        features.append("python-jsonpath-extension")
    if not features:
        features.append("core-dot-wildcard")
    return features


def is_common_subset_equivalent(query: str) -> bool:
    features = common_subset_features(query)
    return features == ["core-dot-wildcard"]
