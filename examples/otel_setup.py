"""OpenTelemetry exporter bootstrap for the demo (the *application* side).

Note this lives in `examples/`, not in the `firecrawl_otel` package: a good
instrumentation library instruments but does not configure exporters. Your app
(or the `opentelemetry-instrument` CLI) owns exporter setup. Endpoint, headers
and service name are read from the standard OTEL_* environment variables, so the
same code targets SigNoz Cloud or a self-hosted SigNoz with no change.
"""

import os

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_INITIALIZED = False


def init_otel() -> None:
    """Wire up trace + metric exporters to SigNoz. Idempotent."""
    global _INITIALIZED
    if _INITIALIZED:
        return

    resource = Resource.create()  # reads OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(), export_interval_millis=15000
    )
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))

    _INITIALIZED = True
    print(
        f"[otel] exporting service "
        f"'{os.getenv('OTEL_SERVICE_NAME', 'unknown_service')}' to "
        f"{os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT', '<unset>')}"
    )


def shutdown_otel() -> None:
    """Flush buffered spans/metrics before the process exits."""
    trace.get_tracer_provider().shutdown()
    metrics.get_meter_provider().shutdown()
