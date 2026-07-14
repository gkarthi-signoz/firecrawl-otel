"""OpenTelemetry instrumentation for the Firecrawl Python SDK.

Patches the Firecrawl v2 client so every scrape / crawl / search / map / extract
/ batch_scrape call emits an OpenTelemetry span and metrics, with no change to
your Firecrawl call sites:

    from firecrawl import Firecrawl
    from firecrawl_otel import FirecrawlInstrumentor

    FirecrawlInstrumentor().instrument()   # call before creating the client
    app = Firecrawl(api_key="fc-...")
    app.scrape("https://example.com")      # now traced

The unified ``firecrawl.Firecrawl`` client binds its methods from
``firecrawl.v2.client.FirecrawlClient`` at construction time, so instrumentation
must be enabled *before* the client is created (the normal "instrument at
startup" pattern).

This library only *instruments*; it does not configure exporters. Point your
telemetry at SigNoz (or any OTLP backend) with the standard ``OTEL_*``
environment variables, or run under the ``opentelemetry-instrument`` CLI.
"""

import importlib
import time
from typing import Any, Collection, Dict, Optional

from opentelemetry import metrics, trace
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.trace import SpanKind, Status, StatusCode
from wrapt import wrap_function_wrapper

from firecrawl_otel.version import __version__

# The v2 client class is where these methods are actually defined; the unified
# `firecrawl.Firecrawl` client delegates to an instance of it.
_MODULE = "firecrawl.v2.client"
_CLASS = "FirecrawlClient"

# Methods we wrap. Methods absent from the installed SDK version are skipped.
_INSTRUMENTED_METHODS = (
    "scrape",
    "crawl",
    "search",
    "map",
    "extract",
    "batch_scrape",
)


class FirecrawlInstrumentor(BaseInstrumentor):
    """Instruments the Firecrawl SDK with OpenTelemetry traces and metrics."""

    def instrumentation_dependencies(self) -> Collection[str]:
        return ("firecrawl-py >= 2.0.0",)

    def _instrument(self, **kwargs: Any) -> None:
        tracer = trace.get_tracer(
            __name__, __version__, kwargs.get("tracer_provider")
        )
        meter = metrics.get_meter(
            __name__, __version__, kwargs.get("meter_provider")
        )
        instruments = _build_instruments(meter)

        try:
            importlib.import_module(_MODULE)
        except ImportError:
            # Unsupported/old SDK layout; instrument nothing rather than crash.
            return

        for method in _INSTRUMENTED_METHODS:
            try:
                wrap_function_wrapper(
                    _MODULE,
                    f"{_CLASS}.{method}",
                    _make_wrapper(method, tracer, instruments),
                )
            except (AttributeError, ImportError):
                continue

    def _uninstrument(self, **kwargs: Any) -> None:
        try:
            module = importlib.import_module(_MODULE)
        except ImportError:
            return
        client_cls = getattr(module, _CLASS, None)
        if client_cls is None:
            return
        for method in _INSTRUMENTED_METHODS:
            if hasattr(client_cls, method):
                unwrap(client_cls, method)


# --------------------------------------------------------------------------- #
# Span / metric wrapping
# --------------------------------------------------------------------------- #
def _build_instruments(meter) -> Dict[str, Any]:
    return {
        "requests": meter.create_counter(
            "firecrawl.requests",
            unit="1",
            description="Firecrawl API calls, tagged by operation and outcome",
        ),
        "duration": meter.create_histogram(
            "firecrawl.request.duration",
            unit="ms",
            description="Wall-clock duration of a Firecrawl API call",
        ),
        "credits": meter.create_counter(
            "firecrawl.credits.used",
            unit="1",
            description="Firecrawl credits consumed (when reported by the API)",
        ),
        "results": meter.create_histogram(
            "firecrawl.results.returned",
            unit="1",
            description="Documents/pages/results returned by an operation",
        ),
    }


def _make_wrapper(operation: str, tracer, instruments: Dict[str, Any]):
    """Build a wrapt wrapper for one Firecrawl method."""

    def wrapper(wrapped, instance, args, kwargs):
        base = {"firecrawl.operation": operation}
        span_attrs = dict(base)
        span_attrs.update(_target_attributes(operation, args, kwargs))
        formats = kwargs.get("formats")
        if formats:
            span_attrs["firecrawl.formats"] = ",".join(map(str, formats))

        start = time.monotonic()
        with tracer.start_as_current_span(
            f"firecrawl.{operation}", kind=SpanKind.CLIENT, attributes=span_attrs
        ) as span:
            try:
                result = wrapped(*args, **kwargs)
            except Exception as exc:
                elapsed_ms = (time.monotonic() - start) * 1000
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                span.record_exception(exc)
                _record_request(instruments, base, "error", elapsed_ms)
                raise

            elapsed_ms = (time.monotonic() - start) * 1000
            _annotate(span, base, result, instruments)
            _record_request(instruments, base, "ok", elapsed_ms)
            return result

    return wrapper


def _record_request(
    instruments: Dict[str, Any], base: Dict[str, str], outcome: str, elapsed_ms: float
) -> None:
    attrs = {**base, "outcome": outcome}
    instruments["requests"].add(1, attrs)
    instruments["duration"].record(elapsed_ms, attrs)


def _annotate(
    span, base: Dict[str, str], result: Any, instruments: Dict[str, Any]
) -> None:
    payload = _as_dict(result)

    count = _result_count(payload)
    if count is not None:
        span.set_attribute("firecrawl.results", count)
        instruments["results"].record(count, base)

    credits = _extract_credits(payload)
    if credits is not None:
        span.set_attribute("firecrawl.credits_used", credits)
        instruments["credits"].add(credits, base)

    status = payload.get("status")
    if status:
        span.set_attribute("firecrawl.status", str(status))

    # Crawl jobs also report progress counters.
    for key, attr in (("total", "firecrawl.total"), ("completed", "firecrawl.completed")):
        value = payload.get(key)
        if isinstance(value, int):
            span.set_attribute(attr, value)

    span.set_status(Status(StatusCode.OK))


# --------------------------------------------------------------------------- #
# Attribute extraction helpers
# --------------------------------------------------------------------------- #
def _target_attributes(operation: str, args, kwargs) -> Dict[str, Any]:
    """The URL (scrape/crawl/map) or query (search) the call targets."""
    key = "query" if operation == "search" else "url"
    target = kwargs.get(key)
    if target is None and args:
        target = args[0]

    if isinstance(target, str):
        attr = "firecrawl.query" if operation == "search" else "url.full"
        return {attr: target}
    if isinstance(target, (list, tuple)):  # batch_scrape / extract url lists
        return {"firecrawl.url_count": len(target)}
    return {}


def _result_count(payload: dict) -> Optional[int]:
    data = payload.get("data")
    if isinstance(data, list):  # crawl / batch_scrape
        return len(data)
    if isinstance(payload.get("links"), list):  # map
        return len(payload["links"])
    if payload.get("markdown") or payload.get("html"):  # scrape (single doc)
        return 1
    # search responses expose web/news/images lists instead of `data`
    result_lists = [
        payload[k] for k in ("web", "news", "images") if isinstance(payload.get(k), list)
    ]
    if result_lists:
        return sum(len(lst) for lst in result_lists)
    return None


def _extract_credits(payload: dict) -> Optional[int]:
    for key in ("creditsUsed", "credits_used"):
        if payload.get(key) is not None:
            return int(payload[key])
    meta = payload.get("metadata")
    if isinstance(meta, dict):
        for key in ("creditsUsed", "credits_used"):
            if meta.get(key) is not None:
                return int(meta[key])
    return None


def _as_dict(obj: Any) -> dict:
    """Firecrawl SDK returns pydantic models; normalize to a plain dict."""
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
    return {}
