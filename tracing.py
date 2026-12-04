"""OpenTelemetry spans for each utterance. Spans always exist (so the console can show a trace id); they are exported to
Cloud Trace only on Cloud Run (K_SERVICE set) and only when opentelemetry-exporter-gcp-trace is installed."""
import logging
import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

tracer = trace.get_tracer("sakshi")
PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
exporting = False
_provider = None


def setup():
    """Install a tracer provider once at startup. Safe to call twice; never raises."""
    global exporting
    provider = TracerProvider(resource=Resource.create({"service.name": "sakshi"}), sampler=ALWAYS_ON)  # Cloud Run hands the WebSocket upgrade an unsampled trace header; the default parent-based sampler would drop every utterance span
    if os.environ.get("K_SERVICE"):
        try:
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter(project_id=PROJECT or None), schedule_delay_millis=2000))
            exporting = True
        except Exception:
            logging.warning("Cloud Trace export is off", exc_info=True)
    try:
        trace.set_tracer_provider(provider)
    except Exception:
        logging.warning("tracer provider was already set", exc_info=True)
    global tracer, _provider
    _provider = provider
    print(f"tracing: cloud trace export {'on' if exporting else 'off'}, project {PROJECT or 'unset'}", flush=True)  # one line in the revision log
    tracer = provider.get_tracer("sakshi")  # not the proxy tracer: works even if another provider was set first


def trace_id(span):
    return format(span.get_span_context().trace_id, "032x")


def link(tid):
    """Cloud Trace URL for a trace id, or '' when spans are not exported."""
    return f"https://console.cloud.google.com/traces/list?tid={tid}&project={PROJECT}" if exporting and PROJECT else ""


def flush():
    """Send the spans waiting in the batch now (a Cloud Run instance may be throttled the moment a request ends)."""
    try:
        if exporting and _provider:
            _provider.force_flush(5000)
    except Exception:
        logging.warning("trace flush failed", exc_info=True)
