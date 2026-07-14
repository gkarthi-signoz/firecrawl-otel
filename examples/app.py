"""Firecrawl -> SigNoz starter demo, using the firecrawl-otel instrumentor.

Runs a small web-data workflow (scrape + search + crawl). Because the SDK is
instrumented, every call is traced and measured automatically and exported to
SigNoz over OTLP. Open SigNoz afterwards and look for the service named by
OTEL_SERVICE_NAME (default: firecrawl-demo).

Run:
    cp .env.example .env    # fill in FIRECRAWL_API_KEY and SigNoz values
    pip install -r requirements.txt
    python app.py
"""

import os

from dotenv import load_dotenv
from firecrawl import Firecrawl
from opentelemetry import trace

from firecrawl_otel import FirecrawlInstrumentor
from otel_setup import init_otel, shutdown_otel

load_dotenv()
init_otel()                          # exporters first (app-side setup)
FirecrawlInstrumentor().instrument()  # then patch the Firecrawl SDK

tracer = trace.get_tracer("firecrawl.demo")


def main() -> None:
    # Plain Firecrawl client — no wrapper. Instrumentation is transparent.
    app = Firecrawl(api_key=os.environ["FIRECRAWL_API_KEY"])

    # A parent span groups the whole workflow into one trace in SigNoz.
    with tracer.start_as_current_span("firecrawl.demo.workflow"):
        print("Scraping a single page...")
        doc = app.scrape(
            "https://docs.firecrawl.dev/introduction", formats=["markdown"]
        )
        print(f"  scraped {len(getattr(doc, 'markdown', None) or '')} chars\n")

        print("Searching the web...")
        results = app.search("what is OpenTelemetry", limit=3)
        print(f"  got {len(getattr(results, 'web', None) or [])} results\n")

        print("Crawling a small site (depth-limited)...")
        crawl = app.crawl("https://docs.firecrawl.dev", limit=5)
        print(f"  crawled {len(getattr(crawl, 'data', None) or [])} pages\n")

    print("Done. Flushing telemetry to SigNoz...")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutdown_otel()  # ensure buffered spans/metrics are delivered
