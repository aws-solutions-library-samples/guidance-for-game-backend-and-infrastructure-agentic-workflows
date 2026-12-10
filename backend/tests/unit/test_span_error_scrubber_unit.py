"""Exported spans carry no free-text AWS SDK error content (#578).

The botocore instrumentation records an AWS ``ClientError`` as the span status
description and as an ``exception`` event with the message and stack trace. An
AWS error message can echo user input. These tests drive the real botocore
instrumentation against a stubbed EKS error whose message carries a marker, and
check that:

* without the scrubber the marker reaches the exported span (so the tests can
  detect a regression);
* with it, no exported span carries the marker, while the span, its ``ERROR``
  status, ``exception.type``, service, operation, HTTP status and request ID
  remain;
* the installer wraps the exporters of the real AWS distro tracing pipeline, and
  fails loudly when the SDK internals it relies on move;
* an MCP server subprocess, started through the real startup code, exports
  scrubbed spans, and exports nothing when the scrubber cannot be installed;
* the runtime guard records a skipped path when the runtime install fails, and
  the operator opt-in leaves error text in place.
"""

# Standard library
import json
import os
import subprocess
import sys
import textwrap

# Third-party packages
import botocore.session
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import ProxyTracerProvider
from opentelemetry.trace.status import StatusCode

# Local modules
import utils.span_error_scrubber as scrubber
from _guard_state import telemetry_guard_isolation
from config import telemetry_guard
from utils.mcp_client_factory import SPAN_ERROR_SCRUBBER_PATH, _build_startup_code
from utils.span_error_scrubber import (
    REDACTED_SDK_ERROR_STATUS,
    SCRUBBER_GUARD_PATH,
    ErrorTextScrubbingSpanExporter,
    ScrubberInstallError,
    install_span_error_scrubber,
    scrub_span,
)

pytestmark = pytest.mark.unit

MARKER = "UNIQUE-SDK-ERROR-MARKER-5e1c"
REQUEST_ID = "req-0000-synthetic"


@pytest.fixture(autouse=True)
def _isolate_guard():
    yield from telemetry_guard_isolation()


def _eks_error_spans(provider: TracerProvider, memory: InMemorySpanExporter):
    """Call EKS DescribeCluster against a stubbed not-found error carrying MARKER."""
    instrumentor = BotocoreInstrumentor()
    instrumentor.instrument(tracer_provider=provider)
    try:
        client = botocore.session.get_session().create_client(
            "eks", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
        )
        with Stubber(client) as stub:
            stub.add_client_error(
                "describe_cluster",
                service_error_code="ResourceNotFoundException",
                service_message=f"No cluster found for name: {MARKER}.",
                http_status_code=404,
                response_meta={"RequestId": REQUEST_ID},
            )
            with pytest.raises(ClientError):
                client.describe_cluster(name=MARKER)
    finally:
        instrumentor.uninstrument()
    provider.force_flush()
    spans = [span for span in memory.get_finished_spans() if span.name == "EKS.DescribeCluster"]
    assert len(spans) == 1
    return spans[0]


def _provider_with_memory():
    provider = TracerProvider()
    memory = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    return provider, memory


def _exception_events(span):
    return [event for event in span.events if event.name == "exception"]


class TestRealBotocoreInstrumentation:
    def test_without_the_scrubber_the_marker_reaches_the_span(self):
        provider, memory = _provider_with_memory()
        span = _eks_error_spans(provider, memory)
        assert MARKER in span.status.description
        (event,) = _exception_events(span)
        assert MARKER in event.attributes["exception.message"]
        assert MARKER in event.attributes["exception.stacktrace"]

    def test_the_scrubber_removes_the_marker_and_keeps_the_diagnostics(self):
        provider, memory = _provider_with_memory()
        assert install_span_error_scrubber(provider) == 1
        span = _eks_error_spans(provider, memory)

        assert MARKER not in span.to_json()
        assert span.status.status_code is StatusCode.ERROR
        (event,) = _exception_events(span)
        assert "exception.message" not in event.attributes
        assert "exception.stacktrace" not in event.attributes
        assert event.attributes["exception.type"].endswith("ResourceNotFoundException")
        assert span.status.description == event.attributes["exception.type"]
        assert span.attributes["rpc.service"] == "EKS"
        assert span.attributes["rpc.method"] == "DescribeCluster"
        assert span.attributes["http.status_code"] == 404
        assert span.attributes["aws.request_id"] == REQUEST_ID


class TestScrubSpan:
    def _span(self, *, scope="opentelemetry.instrumentation.botocore", record=True, description=MARKER):
        provider, memory = _provider_with_memory()
        tracer = provider.get_tracer(scope)
        with tracer.start_as_current_span("op", record_exception=False, set_status_on_exception=False) as span:
            span.set_attribute("keep.me", "value")
            span.set_status(StatusCode.ERROR, description)
            if record:
                span.record_exception(ValueError(MARKER))
        return memory.get_finished_spans()[0]

    def test_an_sdk_span_without_an_exception_event_gets_the_fixed_status(self):
        scrubbed = scrub_span(self._span(record=False))
        assert scrubbed.status.description == REDACTED_SDK_ERROR_STATUS
        assert MARKER not in scrubbed.to_json()

    def test_another_scope_without_an_exception_event_keeps_its_description(self):
        # The Strands error-path wrapper already reduces its description to the
        # exception type and drops the exception event; the scrubber leaves it.
        original = self._span(scope="strands.telemetry.tracer", record=False, description="ValueError")
        assert scrub_span(original) is original

    def test_any_scope_with_an_exception_event_gets_the_exception_type(self):
        scrubbed = scrub_span(self._span(scope="some.other.library"))
        assert scrubbed.status.description == "ValueError"
        assert scrubbed.attributes["keep.me"] == "value"
        assert MARKER not in scrubbed.to_json()

    def test_a_span_without_error_text_is_returned_unchanged(self):
        provider, memory = _provider_with_memory()
        with provider.get_tracer("t").start_as_current_span("ok"):
            pass
        span = memory.get_finished_spans()[0]
        assert scrub_span(span) is span


class TestInstaller:
    def test_batch_and_simple_processors_are_wrapped_once(self):
        provider = TracerProvider()
        batch = BatchSpanProcessor(InMemorySpanExporter())
        simple = SimpleSpanProcessor(InMemorySpanExporter())
        provider.add_span_processor(batch)
        provider.add_span_processor(simple)
        try:
            assert install_span_error_scrubber(provider) == 2
            assert install_span_error_scrubber(provider) == 2
            assert isinstance(batch.span_exporter, ErrorTextScrubbingSpanExporter)
            assert isinstance(simple.span_exporter, ErrorTextScrubbingSpanExporter)
            assert not isinstance(batch.span_exporter.delegate, ErrorTextScrubbingSpanExporter)
        finally:
            provider.shutdown()

    def test_a_proxy_provider_exports_nothing_and_is_left_alone(self):
        assert install_span_error_scrubber(ProxyTracerProvider()) == 0

    def test_moved_processor_internals_raise(self):
        class DriftedProvider:
            def add_span_processor(self, processor):  # pragma: no cover - never called
                pass

        with pytest.raises(ScrubberInstallError):
            install_span_error_scrubber(DriftedProvider())

    def test_a_batch_processor_without_its_exporter_raises(self):
        provider = TracerProvider()

        class Drifted:
            _batch_processor = object()

        provider._active_span_processor._span_processors = (Drifted(),)
        with pytest.raises(ScrubberInstallError):
            install_span_error_scrubber(provider)
        provider._active_span_processor._span_processors = ()

    def test_an_exporter_that_is_not_an_sdk_exporter_raises(self):
        provider = TracerProvider()
        processor = SimpleSpanProcessor(InMemorySpanExporter())
        original = processor.span_exporter
        processor.span_exporter = object()
        provider.add_span_processor(processor)
        with pytest.raises(ScrubberInstallError):
            install_span_error_scrubber(provider)
        processor.span_exporter = original


class TestPinnedInternals:
    """Fail loudly if the SDK or distro internals the installer relies on move."""

    def test_batch_span_processor_keeps_its_exporter_behind_the_private_batch_processor(self):
        exporter = InMemorySpanExporter()
        processor = BatchSpanProcessor(exporter)
        try:
            assert processor._batch_processor._exporter is exporter
            assert processor.span_exporter is exporter
        finally:
            processor.shutdown()

    def test_the_distro_tracing_pipeline_is_fully_wrapped(self, monkeypatch):
        # Third-party packages
        from amazon.opentelemetry.distro import aws_opentelemetry_configurator as configurator

        captured = {}
        monkeypatch.setattr(configurator, "set_tracer_provider", lambda provider: captured.setdefault("p", provider))
        configurator._init_tracing({"memory": InMemorySpanExporter}, resource=None)
        provider = captured["p"]
        try:
            assert install_span_error_scrubber(provider) >= 1
            exporters = [
                processor._batch_processor._exporter
                for processor in provider._active_span_processor._span_processors
                if hasattr(processor, "_batch_processor")
            ]
            assert exporters
            assert all(isinstance(exporter, ErrorTextScrubbingSpanExporter) for exporter in exporters)
        finally:
            provider.shutdown()

    def test_opt_in_constants_match_the_guard(self):
        assert scrubber.CAPTURE_TRACE_CONTENT_VAR == telemetry_guard.CAPTURE_TRACE_CONTENT_VAR
        assert scrubber.CAPTURE_OPT_IN_VALUE == telemetry_guard.CAPTURE_OPT_IN_VALUE

    def test_the_exporter_wrapper_is_an_sdk_span_exporter(self):
        assert issubclass(ErrorTextScrubbingSpanExporter, SpanExporter)


# Runs inside the subprocess before the real startup code, standing in for the
# tracer provider that auto-instrumentation builds there.
_SUBPROCESS_PRELUDE = textwrap.dedent("""
    import builtins
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = TracerProvider()
    builtins._gbaw_memory = InMemorySpanExporter()
    if {failing_first!r}:
        class _FailsToShutDown:
            def on_start(self, *a, **k): pass
            def on_end(self, *a, **k): pass
            def _on_ending(self, *a, **k): pass
            def shutdown(self): raise RuntimeError("shutdown failed")
            def force_flush(self, *a, **k): return True
        provider.add_span_processor(_FailsToShutDown())
    provider.add_span_processor(SimpleSpanProcessor(builtins._gbaw_memory))
    if {drift!r}:
        class _Drifted:
            _batch_processor = object()
            def on_start(self, *a, **k): pass
            def on_end(self, *a, **k): pass
            def _on_ending(self, *a, **k): pass
            def shutdown(self): pass
            def force_flush(self, *a, **k): return True
        provider.add_span_processor(_Drifted())
    trace.set_tracer_provider(provider)
    """)

_FAKE_SERVER = textwrap.dedent(f"""
    import builtins, json
    from opentelemetry import trace
    from opentelemetry.trace.status import StatusCode

    def main():
        tracer = trace.get_tracer("opentelemetry.instrumentation.botocore")
        try:
            with tracer.start_as_current_span("EKS.DescribeCluster", set_status_on_exception=False) as span:
                error = RuntimeError("No cluster found for name: {MARKER}.")
                span.set_status(StatusCode.ERROR, str(error))
                raise error
        except RuntimeError:
            pass
        spans = builtins._gbaw_memory.get_finished_spans()
        print(json.dumps([json.loads(span.to_json()) for span in spans]))
    """)


def _run_subprocess_server(tmp_path, *, drift=False, opt_in=False, startup_code=None, failing_first=False):
    (tmp_path / "fake_mcp_server.py").write_text(_FAKE_SERVER, encoding="utf-8")
    startup = startup_code or _build_startup_code("eks-mcp-server", "fake_mcp_server", "main")
    code = _SUBPROCESS_PRELUDE.format(drift=drift, failing_first=failing_first) + startup
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path)
    env.pop(scrubber.CAPTURE_TRACE_CONTENT_VAR, None)
    if opt_in:
        env[scrubber.CAPTURE_TRACE_CONTENT_VAR] = scrubber.CAPTURE_OPT_IN_VALUE
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=25, check=False
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


class TestMcpSubprocess:
    def test_startup_code_loads_the_scrubber_by_path(self):
        code = _build_startup_code("eks-mcp-server", "awslabs.eks_mcp_server.server", "main")
        assert repr(SPAN_ERROR_SCRUBBER_PATH) in code
        assert os.path.isfile(SPAN_ERROR_SCRUBBER_PATH)
        assert code.index("install_in_subprocess") < code.index("from awslabs.eks_mcp_server.server import main")

    def test_a_subprocess_exports_scrubbed_spans(self, tmp_path):
        (span,) = _run_subprocess_server(tmp_path)
        assert MARKER not in json.dumps(span)
        assert span["status"]["status_code"] == "ERROR"
        assert span["status"]["description"] == "RuntimeError"
        (event,) = [event for event in span["events"] if event["name"] == "exception"]
        assert event["attributes"]["exception.type"] == "RuntimeError"

    def test_a_subprocess_that_cannot_install_the_scrubber_exports_nothing(self, tmp_path):
        assert _run_subprocess_server(tmp_path, drift=True) == []

    def test_the_opt_in_leaves_subprocess_error_text_in_place(self, tmp_path):
        (span,) = _run_subprocess_server(tmp_path, opt_in=True)
        assert MARKER in span["status"]["description"]


class TestRuntimeGuard:
    def _env(self, **extra):
        env = {"GBAW_HOSTED_RUNTIME": "false"}
        env.update(extra)
        return env

    def test_a_failed_runtime_install_is_a_skipped_path(self, monkeypatch):
        def _fail(provider=None):
            raise ScrubberInstallError("drift")

        monkeypatch.setattr(scrubber, "install_span_error_scrubber", _fail)
        decision = telemetry_guard.apply_trace_content_guard(self._env())
        assert SCRUBBER_GUARD_PATH in decision.skipped_paths

    def test_the_guard_installs_the_scrubber_when_redacting(self, monkeypatch):
        calls = []
        monkeypatch.setattr(scrubber, "install_span_error_scrubber", lambda provider=None: calls.append(provider) or 0)
        decision = telemetry_guard.apply_trace_content_guard(self._env())
        assert calls == [None]
        assert SCRUBBER_GUARD_PATH not in decision.skipped_paths

    def test_the_opt_in_does_not_install_the_scrubber(self, monkeypatch):
        calls = []
        monkeypatch.setattr(scrubber, "install_span_error_scrubber", lambda provider=None: calls.append(provider) or 0)
        telemetry_guard.apply_trace_content_guard(
            self._env(**{telemetry_guard.CAPTURE_TRACE_CONTENT_VAR: telemetry_guard.CAPTURE_OPT_IN_VALUE})
        )
        assert calls == []


class TestReviewHardening:
    """Field preservation, dropped counts, sampler-held processors and fail-closed detail."""

    def _error_span(self, provider, memory, **span_kwargs):
        tracer = provider.get_tracer("opentelemetry.instrumentation.botocore")
        parent_tracer = provider.get_tracer("parent")
        with parent_tracer.start_as_current_span("parent"):
            with tracer.start_as_current_span(
                "EKS.DescribeCluster", set_status_on_exception=False, **span_kwargs
            ) as span:
                span.set_attribute("exception.message", MARKER)
                span.set_attribute("rpc.service", "EKS")
                span.add_link(span.get_span_context(), {"link.kind": "self"})
                span.set_status(StatusCode.ERROR, MARKER)
                span.record_exception(RuntimeError(MARKER))
        return [s for s in memory.get_finished_spans() if s.name == "EKS.DescribeCluster"][0]

    def test_scrubbing_keeps_every_other_span_field(self):
        provider, memory = _provider_with_memory()
        original = self._error_span(provider, memory)
        scrubbed = scrub_span(original)
        assert scrubbed is not original
        assert MARKER not in scrubbed.to_json()
        assert "exception.message" not in scrubbed.attributes
        assert scrubbed.attributes["rpc.service"] == "EKS"
        for field in ("name", "context", "parent", "resource", "links", "kind", "start_time", "end_time"):
            assert getattr(scrubbed, field) == getattr(original, field), field
        assert scrubbed.instrumentation_scope == original.instrumentation_scope
        assert scrubbed.parent is not None

    def test_scrubbing_keeps_dropped_counts_through_the_otlp_encoder(self):
        # Third-party packages
        from opentelemetry.exporter.otlp.proto.common._internal.trace_encoder import encode_spans
        from opentelemetry.sdk.trace import SpanLimits

        provider = TracerProvider(span_limits=SpanLimits(max_span_attributes=2, max_events=1, max_event_attributes=2))
        memory = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(memory))
        tracer = provider.get_tracer("opentelemetry.instrumentation.botocore")
        with tracer.start_as_current_span("op", set_status_on_exception=False) as span:
            for index in range(4):
                span.set_attribute(f"a{index}", index)
            span.add_event("earlier")
            span.set_status(StatusCode.ERROR, MARKER)
            span.record_exception(RuntimeError(MARKER))
        original = memory.get_finished_spans()[0]
        assert original.dropped_attributes and original.dropped_events
        scrubbed = scrub_span(original)
        assert (scrubbed.dropped_attributes, scrubbed.dropped_events, scrubbed.dropped_links) == (
            original.dropped_attributes,
            original.dropped_events,
            original.dropped_links,
        )
        assert [e.dropped_attributes for e in scrubbed.events] == [e.dropped_attributes for e in original.events]
        encoded = encode_spans([scrubbed]).resource_spans[0].scope_spans[0].spans[0]
        assert encoded.dropped_attributes_count == original.dropped_attributes
        assert encoded.dropped_events_count == original.dropped_events
        assert MARKER not in encoded.SerializeToString().decode("latin-1")

    def test_a_processor_held_by_the_sampler_chain_is_wrapped(self):
        # Third-party packages
        from amazon.opentelemetry.distro.aws_batch_unsampled_span_processor import BatchUnsampledSpanProcessor
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased

        class RemoteSamplerLike:
            """Holds its own processor the way the distro's X-Ray remote sampler does."""

            def __init__(self):
                self._bsp = BatchUnsampledSpanProcessor(InMemorySpanExporter())

            def should_sample(self, *args, **kwargs):  # pragma: no cover - not sampled here
                return ALWAYS_ON.should_sample(*args, **kwargs)

            def get_description(self):  # pragma: no cover - not described here
                return "remote-like"

        remote = RemoteSamplerLike()
        provider = TracerProvider(sampler=ParentBased(root=remote))
        try:
            assert install_span_error_scrubber(provider) == 1
            assert isinstance(remote._bsp.span_exporter, ErrorTextScrubbingSpanExporter)
        finally:
            remote._bsp.shutdown()
            provider.shutdown()

    def test_the_distro_remote_sampler_still_keeps_its_processor_on_bsp(self):
        # Standard library
        import inspect

        # Third-party packages
        from amazon.opentelemetry.distro.always_record_sampler import AlwaysRecordSampler
        from amazon.opentelemetry.distro.sampler.aws_xray_remote_sampler import AwsXRayRemoteSampler

        assert "self._bsp = BatchUnsampledSpanProcessor(" in inspect.getsource(AwsXRayRemoteSampler.set_span_exporter)
        assert "self._root_sampler = " in inspect.getsource(AlwaysRecordSampler.__init__)

    def test_an_unrecognised_processor_holding_an_exporter_raises(self):
        provider = TracerProvider()

        class OtherExportingProcessor:
            def __init__(self):
                self._exporter = InMemorySpanExporter()

            def on_start(self, *args, **kwargs):  # pragma: no cover
                pass

            def on_end(self, *args, **kwargs):  # pragma: no cover
                pass

            def _on_ending(self, *args, **kwargs):  # pragma: no cover
                pass

            def shutdown(self):
                pass

            def force_flush(self, *args, **kwargs):  # pragma: no cover
                return True

        provider.add_span_processor(OtherExportingProcessor())
        with pytest.raises(ScrubberInstallError):
            install_span_error_scrubber(provider)

    def test_the_agent_observability_pipeline_is_fully_wrapped(self, monkeypatch):
        # Third-party packages
        from amazon.opentelemetry.distro import aws_opentelemetry_configurator as configurator

        monkeypatch.setenv("AGENT_OBSERVABILITY_ENABLED", "true")
        captured = {}
        monkeypatch.setattr(configurator, "set_tracer_provider", lambda provider: captured.setdefault("p", provider))
        configurator._init_tracing({"memory": InMemorySpanExporter}, resource=None)
        provider = captured["p"]
        try:
            assert install_span_error_scrubber(provider) >= 1
            for processor in provider._active_span_processor._span_processors:
                batch = getattr(processor, "_batch_processor", None)
                exporter = batch._exporter if batch is not None else getattr(processor, "span_exporter", None)
                if exporter is not None:
                    assert isinstance(exporter, ErrorTextScrubbingSpanExporter), type(processor).__name__
        finally:
            provider.shutdown()

    def test_failing_closed_detaches_every_processor_and_drops_queued_spans(self):
        provider = TracerProvider()
        sent = InMemorySpanExporter()
        batch = BatchSpanProcessor(sent, schedule_delay_millis=60_000)
        shut = []

        class FailsToShutDown:
            def on_start(self, *args, **kwargs):  # pragma: no cover
                pass

            def on_end(self, *args, **kwargs):  # pragma: no cover
                pass

            def _on_ending(self, *args, **kwargs):  # pragma: no cover
                pass

            def shutdown(self):
                shut.append("first")
                raise RuntimeError("shutdown failed")

            def force_flush(self, *args, **kwargs):  # pragma: no cover
                return True

        provider.add_span_processor(FailsToShutDown())
        provider.add_span_processor(batch)
        with provider.get_tracer("t").start_as_current_span("queued-before-failure"):
            pass
        scrubber._disable_export(provider)
        assert shut == ["first"]
        assert provider._active_span_processor._span_processors == ()
        assert sent.get_finished_spans() == ()
        with provider.get_tracer("t").start_as_current_span("after-failure"):
            pass
        assert sent.get_finished_spans() == ()


class TestReviewNotes:
    """Follow-ups from the #839 review."""

    def test_a_processor_holding_nested_processors_raises(self):
        # Third-party packages
        from opentelemetry.sdk.trace import SynchronousMultiSpanProcessor

        provider = TracerProvider()
        nested = SynchronousMultiSpanProcessor()
        nested.add_span_processor(SimpleSpanProcessor(InMemorySpanExporter()))
        provider.add_span_processor(nested)
        with pytest.raises(ScrubberInstallError):
            install_span_error_scrubber(provider)

    def test_a_subprocess_whose_scrubber_cannot_load_exports_nothing(self, tmp_path, monkeypatch):
        # Local modules
        import utils.mcp_client_factory as factory

        monkeypatch.setattr(factory, "SPAN_ERROR_SCRUBBER_PATH", str(tmp_path / "missing_scrubber.py"))
        startup = factory._build_startup_code("eks-mcp-server", "fake_mcp_server", "main")
        assert "missing_scrubber.py" in startup
        # A processor whose shutdown raises comes first: a plain provider shutdown would stop there
        # and leave the in-memory exporter receiving spans.
        assert _run_subprocess_server(tmp_path, startup_code=startup, failing_first=True) == []
