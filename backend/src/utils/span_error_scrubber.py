"""Remove free-text error content from spans at the export boundary (#578).

The AWS SDK instrumentation records an AWS API error through the standard
OpenTelemetry exception path: the span status description becomes
``str(error)`` and an ``exception`` span event carries ``exception.message`` and
``exception.stacktrace``. An AWS error message can echo what the user typed (for
example a cluster name taken from the prompt), and the botocore instrumentation
has no setting that turns this off.

``ErrorTextScrubbingSpanExporter`` wraps a span exporter and rebuilds each span
before export:

* ``exception.message`` and ``exception.stacktrace`` are dropped from span events
  and span attributes;
* an ``ERROR`` status description is replaced with the exception class name taken
  from the span's ``exception`` event, or, for an AWS SDK span without one, with a
  fixed non-content string.

Everything else is kept: the span, the ``ERROR`` status, ``exception.type``, the
AWS service and operation, HTTP status, request ID, and timings.

The scrubber runs in two kinds of process:

* the runtime process, where ``config.telemetry_guard`` installs it at startup and
  records a skipped guard path (reported by the startup posture line) when it
  cannot;
* each MCP server subprocess, which has its own tracer provider and exporter. The
  subprocess startup code built by ``utils.mcp_client_factory`` loads this file by
  path and calls ``install_in_subprocess``; every server is started through that
  code. A subprocess has no posture line, so when the scrubber cannot be installed
  there it fails closed: it detaches and shuts down the subprocess's span
  processors, and that process exports no spans.

Neither the OpenTelemetry SDK nor the AWS distro exposes a public hook for
wrapping an exporter that is already registered. The distro builds the tracer
provider before application code runs and adds its batch processor ahead of
anything the application could add, and a processor added later could race the
export. The installer therefore replaces the exporter behind each batch or
simple span processor, which sits behind a private SDK attribute
(``BatchSpanProcessor._batch_processor._exporter``), including the processor the
distro's X-Ray remote sampler holds outside the provider. A processor that holds
an exporter the installer does not recognise makes the install fail. Unit tests
pin those internals and fail if they move.

This file must stay self-contained (standard library and OpenTelemetry imports
only): MCP subprocesses load it by file path, without the application's packages
on ``sys.path``. The operator opt-in ``GBAW_CAPTURE_TRACE_CONTENT`` (see
``config.telemetry_guard``) leaves exported error text unscrubbed for
non-production debugging.
"""

# Standard library
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# Third-party packages
from opentelemetry import trace as trace_api
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace.status import Status, StatusCode

# The attribute keys that carry free-text error content. ``exception.type`` and
# ``exception.escaped`` are kept.
DROPPED_EXCEPTION_ATTRIBUTES = frozenset({"exception.message", "exception.stacktrace"})
EXCEPTION_EVENT_NAME = "exception"
EXCEPTION_TYPE_ATTRIBUTE = "exception.type"

# Non-content status description for an AWS SDK span whose error carried no
# ``exception`` event to take a class name from.
REDACTED_SDK_ERROR_STATUS = "AWS SDK error"
BOTOCORE_SCOPE_PREFIX = "opentelemetry.instrumentation.botocore"

# Same variable and exact token as ``config.telemetry_guard``; duplicated because
# subprocesses load this file without the application's packages. A unit test
# keeps the two in step.
CAPTURE_TRACE_CONTENT_VAR = "GBAW_CAPTURE_TRACE_CONTENT"
CAPTURE_OPT_IN_VALUE = "capture-content-nonprod"

# Name of the guard path recorded when the runtime-process install fails.
SCRUBBER_GUARD_PATH = "span exporter error-text scrubber"


def _scrub_attributes(attributes: Optional[Mapping[str, Any]]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Return ``attributes`` without free-text exception keys, and whether any was dropped."""
    if not attributes:
        return None, False
    if not any(key in DROPPED_EXCEPTION_ATTRIBUTES for key in attributes):
        return None, False
    return {key: value for key, value in attributes.items() if key not in DROPPED_EXCEPTION_ATTRIBUTES}, True


class _ScrubbedEvent(Event):
    """A rebuilt span event that reports the original event's dropped-attribute count."""

    def __init__(self, original: Any, attributes: Optional[Dict[str, Any]]) -> None:
        super().__init__(original.name, attributes, original.timestamp)
        self._original_dropped = int(getattr(original, "dropped_attributes", 0) or 0)

    @property
    def dropped_attributes(self) -> int:
        return self._original_dropped


class _ScrubbedReadableSpan(ReadableSpan):
    """A rebuilt span that reports the original span's dropped attribute, event and link counts."""

    def __init__(self, original: ReadableSpan, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._original_dropped = (
            int(getattr(original, "dropped_attributes", 0) or 0),
            int(getattr(original, "dropped_events", 0) or 0),
            int(getattr(original, "dropped_links", 0) or 0),
        )

    @property
    def dropped_attributes(self) -> int:
        return self._original_dropped[0]

    @property
    def dropped_events(self) -> int:
        return self._original_dropped[1]

    @property
    def dropped_links(self) -> int:
        return self._original_dropped[2]


def _scope_name(span: ReadableSpan) -> str:
    scope = getattr(span, "instrumentation_scope", None)
    return getattr(scope, "name", "") or ""


def scrub_span(span: ReadableSpan) -> ReadableSpan:
    """Return ``span`` without free-text error content; unchanged spans are returned as is."""
    changed = False
    exception_type: Optional[str] = None
    events: List[Event] = []
    for event in span.events:
        if event.name == EXCEPTION_EVENT_NAME and event.attributes:
            recorded_type = event.attributes.get(EXCEPTION_TYPE_ATTRIBUTE)
            if isinstance(recorded_type, str) and recorded_type:
                exception_type = recorded_type
        scrubbed, dropped = _scrub_attributes(event.attributes)
        if dropped:
            changed = True
            events.append(_ScrubbedEvent(event, scrubbed))
        else:
            events.append(event)

    attributes: Optional[Mapping[str, Any]] = span.attributes
    scrubbed_attributes, dropped = _scrub_attributes(span.attributes)
    if dropped:
        changed = True
        attributes = scrubbed_attributes

    status = span.status
    if status.status_code is StatusCode.ERROR and status.description:
        replacement = exception_type
        if replacement is None and _scope_name(span).startswith(BOTOCORE_SCOPE_PREFIX):
            replacement = REDACTED_SDK_ERROR_STATUS
        if replacement is not None and replacement != status.description:
            changed = True
            status = Status(StatusCode.ERROR, replacement)

    if not changed:
        return span
    return _ScrubbedReadableSpan(
        span,
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attributes,
        events=events,
        links=span.links,
        kind=span.kind,
        status=status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class ErrorTextScrubbingSpanExporter(SpanExporter):
    """Span exporter wrapper that scrubs free-text error content before delegating."""

    def __init__(self, delegate: SpanExporter) -> None:
        self.delegate = delegate

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self.delegate.export([scrub_span(span) for span in spans])

    def shutdown(self) -> None:
        self.delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.delegate.force_flush(timeout_millis)


class ScrubberInstallError(Exception):
    """The tracer provider has an export path the scrubber cannot wrap."""


def _wrap(exporter: Any) -> Any:
    if isinstance(exporter, ErrorTextScrubbingSpanExporter):
        return exporter
    if not isinstance(exporter, SpanExporter):
        raise ScrubberInstallError("span exporter is not an SDK SpanExporter")
    return ErrorTextScrubbingSpanExporter(exporter)


# Attribute names under which a span processor of unknown type might hold an
# exporter, or nested span processors (a multi-span processor added to the
# provider). A processor carrying one that the installer does not recognise is an
# export path it cannot wrap, so installing fails instead of passing silently.
_EXPORTER_LIKE_ATTRIBUTES = ("_exporter", "_span_exporter", "exporter", "_span_processors")

# Attribute names under which a sampler holds a delegate sampler (ParentBased,
# the distro's AlwaysRecordSampler) and the attribute under which the distro's
# X-Ray remote sampler holds its own span processor. That processor is never
# added to the tracer provider: with Application Signals and the X-Ray sampler it
# exports adaptive-sampling anomaly spans directly.
_DELEGATE_SAMPLER_ATTRIBUTES = ("_root", "_root_sampler", "_sampler", "_delegate")
_SAMPLER_PROCESSOR_ATTRIBUTE = "_bsp"
_MAX_SAMPLER_DEPTH = 4


def _sampler_processors(provider: Any) -> List[Any]:
    """Span processors held by the provider's sampler chain rather than the provider."""
    found: List[Any] = []
    seen: List[int] = []
    pending = [(getattr(provider, "sampler", None), 0)]
    while pending:
        sampler, depth = pending.pop()
        if sampler is None or id(sampler) in seen or depth > _MAX_SAMPLER_DEPTH:
            continue
        seen.append(id(sampler))
        processor = getattr(sampler, _SAMPLER_PROCESSOR_ATTRIBUTE, None)
        if processor is not None:
            found.append(processor)
        for name in _DELEGATE_SAMPLER_ATTRIBUTES:
            pending.append((getattr(sampler, name, None), depth + 1))
    return found


def _provider_processors(provider: Any) -> Tuple[Any, ...]:
    multi = getattr(provider, "_active_span_processor", None)
    processors = getattr(multi, "_span_processors", None)
    if not isinstance(processors, tuple):
        raise ScrubberInstallError("tracer provider span processors not found")
    return processors


def install_span_error_scrubber(provider: Any = None) -> int:
    """Wrap every span exporter reachable from ``provider`` (default: the global provider).

    Covers the batch and simple span processors registered on the provider and a
    span processor held by its sampler chain. Returns the number of exporters now
    behind the scrubber. A provider that is not an SDK tracer provider (the API's
    proxy or no-op provider) exports nothing, so it returns 0 without changing
    anything. Raises ``ScrubberInstallError`` when the provider is an SDK provider
    whose processors cannot be inspected, or when a processor holds an exporter the
    scrubber cannot find or wrap.
    """
    target = trace_api.get_tracer_provider() if provider is None else provider
    if not hasattr(target, "add_span_processor"):
        return 0
    wrapped = 0
    for processor in _provider_processors(target) + tuple(_sampler_processors(target)):
        batch = getattr(processor, "_batch_processor", None)
        if batch is not None:
            if not hasattr(batch, "_exporter"):
                raise ScrubberInstallError("batch span processor exporter not found")
            batch._exporter = _wrap(batch._exporter)
            wrapped += 1
        elif hasattr(processor, "span_exporter"):
            processor.span_exporter = _wrap(processor.span_exporter)
            wrapped += 1
        elif any(hasattr(processor, name) for name in _EXPORTER_LIKE_ATTRIBUTES):
            raise ScrubberInstallError("span processor holds an export path the scrubber does not recognise")
    return wrapped


def _disable_export(provider: Any) -> None:
    """Stop ``provider`` from exporting anything more, as far as it can be reached.

    Detaches the provider's span processors, discards spans already queued in batch
    processors (they would otherwise be flushed through the unwrapped exporter on
    shutdown), then shuts each processor down on its own so one failing shutdown
    does not leave the rest exporting. Never raises.
    """
    processors: List[Any] = list(_sampler_processors(provider))
    multi = getattr(provider, "_active_span_processor", None)
    registered = getattr(multi, "_span_processors", None)
    if isinstance(registered, tuple):
        processors = list(registered) + processors
        try:
            multi._span_processors = ()
        except Exception:  # pragma: no cover - defensive
            pass
    for processor in processors:
        queue = getattr(getattr(processor, "_batch_processor", None), "_queue", None)
        try:
            if queue is not None:
                queue.clear()
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            processor.shutdown()
        except Exception:  # pragma: no cover - defensive
            pass
    shutdown = getattr(provider, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except Exception:  # pragma: no cover - defensive
            pass


def capture_opted_in(env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the operator opted into exporting trace content (exact token only)."""
    source = os.environ if env is None else env
    return source.get(CAPTURE_TRACE_CONTENT_VAR) == CAPTURE_OPT_IN_VALUE


def install_in_subprocess() -> None:
    """Install the scrubber in an MCP server subprocess, failing closed.

    If the scrubber cannot be installed on an SDK tracer provider, stop that
    provider exporting (``_disable_export``), so this process exports no spans.
    Never raises.
    """
    if capture_opted_in():
        return
    provider = trace_api.get_tracer_provider()
    try:
        install_span_error_scrubber(provider)
    except Exception:
        _disable_export(provider)
