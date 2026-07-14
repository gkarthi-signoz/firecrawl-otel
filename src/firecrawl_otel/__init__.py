"""OpenTelemetry instrumentation for the Firecrawl SDK.

Import ``FirecrawlInstrumentor`` and call ``.instrument()`` once at startup to
trace every Firecrawl scrape/crawl/search/map/extract call and export it to
SigNoz (or any OTLP backend).
"""

from firecrawl_otel.version import __version__
from firecrawl_otel.instrumentor import FirecrawlInstrumentor

__all__ = ["FirecrawlInstrumentor", "__version__"]
