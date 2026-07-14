"""Tests for FirecrawlInstrumentor.

We inject a fake `firecrawl` package that mirrors the real SDK layout: the v2
methods live on ``firecrawl.v2.client.FirecrawlClient``, and the unified
``firecrawl.Firecrawl`` client binds them onto each instance in ``__init__``
(exactly like firecrawl-py 4.x). This lets us drive the real patching path with
no network or real SDK.

We call `_instrument` rather than `.instrument()` so the test does not depend on
firecrawl-py being installed as a distribution (the public `.instrument()` does
a dependency check that would skip a fake module).
"""

import sys
import types

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)


class MockDoc:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def model_dump(self):
        return dict(self.__dict__)


class _FirecrawlClient:
    """Stand-in for firecrawl.v2.client.FirecrawlClient."""

    def __init__(self, api_key=None):
        self.api_key = api_key

    def scrape(self, url, formats=None):
        return MockDoc(markdown="# hello world", metadata={"credits_used": 3})

    def search(self, query, limit=None):
        return MockDoc(web=[{"url": "a"}, {"url": "b"}], news=[{"url": "c"}])

    def crawl(self, url, limit=None):
        return MockDoc(
            status="completed",
            total=2,
            completed=2,
            credits_used=12,
            data=[{"markdown": "p1"}, {"markdown": "p2"}],
        )

    def map(self, url):  # used to exercise the error path
        raise RuntimeError("kaboom")


def _install_fake_firecrawl():
    """Register a fake firecrawl package tree in sys.modules; return the root."""
    root = types.ModuleType("firecrawl")
    v2 = types.ModuleType("firecrawl.v2")
    client_mod = types.ModuleType("firecrawl.v2.client")
    client_mod.FirecrawlClient = _FirecrawlClient
    v2.client = client_mod

    class Firecrawl:
        """Unified client that binds v2 methods per-instance, like the real SDK."""

        def __init__(self, api_key=None):
            self._v2 = client_mod.FirecrawlClient(api_key=api_key)
            self.scrape = self._v2.scrape
            self.search = self._v2.search
            self.crawl = self._v2.crawl
            self.map = self._v2.map

    root.Firecrawl = Firecrawl
    root.v2 = v2

    sys.modules["firecrawl"] = root
    sys.modules["firecrawl.v2"] = v2
    sys.modules["firecrawl.v2.client"] = client_mod
    return root


@pytest.fixture
def instrumented():
    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))

    metric_reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[metric_reader])

    firecrawl = _install_fake_firecrawl()

    from firecrawl_otel import FirecrawlInstrumentor

    instr = FirecrawlInstrumentor()
    instr._instrument(
        tracer_provider=tracer_provider, meter_provider=meter_provider
    )

    # Client is created AFTER instrument(), mirroring the documented order.
    yield firecrawl, span_exporter, metric_reader, instr

    instr._uninstrument()
    for name in ("firecrawl.v2.client", "firecrawl.v2", "firecrawl"):
        sys.modules.pop(name, None)


def _spans_by_name(exporter):
    return {s.name: s for s in exporter.get_finished_spans()}


def test_scrape_span_attributes(instrumented):
    firecrawl, spans_exporter, _, _ = instrumented
    app = firecrawl.Firecrawl(api_key="fc-test")
    app.scrape("https://example.com", formats=["markdown", "html"])

    span = _spans_by_name(spans_exporter)["firecrawl.scrape"]
    assert span.attributes["firecrawl.operation"] == "scrape"
    assert span.attributes["firecrawl.formats"] == "markdown,html"
    assert span.attributes["url.full"] == "https://example.com"
    assert span.attributes["firecrawl.results"] == 1
    assert span.attributes["firecrawl.credits_used"] == 3  # from metadata
    assert span.status.status_code.name == "OK"


def test_search_and_crawl(instrumented):
    firecrawl, spans_exporter, _, _ = instrumented
    app = firecrawl.Firecrawl(api_key="fc-test")
    app.search("what is otel", limit=2)
    app.crawl("https://example.com", limit=5)

    spans = _spans_by_name(spans_exporter)
    search = spans["firecrawl.search"]
    assert search.attributes["firecrawl.query"] == "what is otel"
    assert search.attributes["firecrawl.results"] == 3  # 2 web + 1 news

    crawl = spans["firecrawl.crawl"]
    assert crawl.attributes["firecrawl.results"] == 2
    assert crawl.attributes["firecrawl.credits_used"] == 12  # from credits_used
    assert crawl.attributes["firecrawl.status"] == "completed"
    assert crawl.attributes["firecrawl.total"] == 2


def test_error_path_sets_error_status(instrumented):
    firecrawl, spans_exporter, _, _ = instrumented
    app = firecrawl.Firecrawl(api_key="fc-test")
    with pytest.raises(RuntimeError):
        app.map("https://example.com")

    span = _spans_by_name(spans_exporter)["firecrawl.map"]
    assert span.status.status_code.name == "ERROR"
    assert len(span.events) >= 1  # recorded exception


def test_metrics_recorded(instrumented):
    firecrawl, _, metric_reader, _ = instrumented
    app = firecrawl.Firecrawl(api_key="fc-test")
    app.scrape("https://example.com", formats=["markdown"])
    app.crawl("https://example.com", limit=5)

    metric_names = set()
    total_requests = 0
    for rm in metric_reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                metric_names.add(metric.name)
                if metric.name == "firecrawl.requests":
                    total_requests += sum(p.value for p in metric.data.data_points)

    assert "firecrawl.requests" in metric_names
    assert "firecrawl.request.duration" in metric_names
    assert "firecrawl.credits.used" in metric_names
    assert total_requests == 2


def test_uninstrument_stops_tracing(instrumented):
    firecrawl, spans_exporter, _, instr = instrumented
    instr._uninstrument()

    # A client created after uninstrument binds the original, unwrapped methods.
    app = firecrawl.Firecrawl(api_key="fc-test")
    app.scrape("https://example.com")
    assert "firecrawl.scrape" not in _spans_by_name(spans_exporter)
