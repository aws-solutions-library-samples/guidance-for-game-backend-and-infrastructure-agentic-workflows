#!/usr/bin/env python3
"""
AgentCore Runtime entrypoint.

Security features:
- Input validation and sanitization
- Encryption context for data protection
- Rate limiting support
- Audit logging

Performance Optimization:
- Container pre-warming at startup
- Singleton model and MCP client initialization
- Reduces first-request latency by 2-4 seconds
"""

# Standard library
import os
import sys
import time
import uuid

# Third-party packages
import boto3

# Add current directory to path for imports
sys.path.insert(0, os.path.dirname(__file__))

# Local modules
from config.telemetry_guard import apply_trace_content_guard

# Keep model and tool content out of exported telemetry before any tracer is
# built. This runs at import, ahead of prewarm_container() and the first Strands
# Tracer, so the hosted default redacts prompt/response/system-prompt content in
# spans and OpenTelemetry log records regardless of the deploy environment. An
# operator can opt into capture for non-production debugging via
# GBAW_CAPTURE_TRACE_CONTENT; see config/telemetry_guard.py and SECURITY.md.
_TRACE_CONTENT_DECISION = apply_trace_content_guard()

# Third-party packages
from bedrock_agentcore.runtime import BedrockAgentCoreApp  # type: ignore[import-untyped]

# Local modules
from agents.cost_report_scope import (
    ScopeAuthorizationError,
    build_request_scope,
    reset_request_scope,
    resolve_scope_actor,
    set_request_scope,
)
from agents.orchestrator import run_orchestrator
from config.settings import (
    ALLOW_LOCAL_IDENTITY_BYPASS,
    AWS_REGION,
    BOTO3_CLIENT_CONFIG,
    COGNITO_CLIENT_ID,
    COGNITO_ISSUER,
    COST_SNAPSHOT_STORE_REQUIRED,
    COST_SNAPSHOT_TABLE_NAME,
    DEPLOYMENT_BINDINGS_CONFIGURED,
    DEPLOYMENT_TENANT_ID,
    DEPLOYMENT_WORKSPACE_ID,
    HOSTED_RUNTIME,
    HOSTED_RUNTIME_SIGNAL,
    RATE_LIMIT_MAX_REQUESTS,
    RATE_LIMIT_WINDOW_SECONDS,
    RUNTIME_PORT,
    USE_BEDROCK_SESSIONS,
    HostedSignals,
    RuntimeConfigurationError,
    hosted_bindings_missing,
    local_identity_bypass_active,
    resolve_runtime_host,
)
from runtime_identity import RuntimeIdentityError, verify_cognito_runtime_identity
from utils.logger import _REQUEST_ID_VAR, logger
from utils.memory_identity import memory_session_id_for_runtime_session
from utils.request_context import reset_request_context, set_request_context
from utils.response_parser import ResponseParser
from utils.runtime_instance import (
    ensure_instance_initialized,
    harden_trace_id_generator,
    install_instance_id_span_processor,
)
from utils.security import (
    InputValidationError,
    RateLimitExceeded,
    SecurityViolationError,
    check_rate_limit,
    create_encryption_context,
    get_rate_limit_key,
    log_sanitized_exception,
    normalize_log_value,
    redact_identifier,
    validate_conversation_history,
    validate_prompt,
    validate_user_context,
    verify_request_authorization,
)


def resolve_memory_session_id(user_session_id: object, thread_id: object, context: object) -> str:
    """Return the AgentCore Memory session for one invocation.

    The frontend names its conversation with one per-thread ID, sent as
    ``user_context.session_id`` and ``thread_id``; either one is used as given.
    A caller that names no conversation keeps the session AgentCore assigned to
    the invocation, mapped to an opaque memory session ID. With no runtime session
    either, the invocation gets a conversation of its own.

    This must never fall back to a shared constant: every unnamed invocation of
    one user would then share a single memory conversation, and concurrent
    invocations would replay each other's unanswered questions (#743).
    """
    if isinstance(user_session_id, str) and user_session_id:
        return user_session_id
    if isinstance(thread_id, str) and thread_id:
        return thread_id
    runtime_session_id = getattr(context, "session_id", None) if context is not None else None
    try:
        return memory_session_id_for_runtime_session(runtime_session_id)
    except ValueError:
        return f"req-{uuid.uuid4().hex}"


def validate_aws_credentials():
    """
    Validate AWS credentials at startup.

    Returns:
        bool: True if credentials are valid, False otherwise
    """
    try:
        # Third-party packages
        from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError

        sts = boto3.client("sts", region_name=AWS_REGION, config=BOTO3_CLIENT_CONFIG)
        identity = sts.get_caller_identity()
        logger.info(f"✅ AWS credentials verified (Account: {identity['Account']})")
        return True
    except (BotoCoreError, ClientError, NoCredentialsError) as e:
        logger.error(f"❌ AWS credentials failed: {e}")
        logger.warning("⚠️ Continuing without verified credentials - AWS operations will fail")
        return False
    except Exception as e:
        logger.error(f"❌ Unexpected error during credential check: {e}")
        logger.warning("⚠️ Continuing without verified credentials - AWS operations will fail")
        return False


def prewarm_container():
    """
    Pre-warm container by initializing expensive resources at startup.

    This reduces first-request latency by 2-4 seconds by initializing:
    - Bedrock model singleton
    - MCP clients for all known servers
    - Knowledge Base retrieval tools

    Called at module load time (container startup). On AgentCore Runtime
    platform version V2 this runs once per runtime version, before the startup
    snapshot that every instance is restored from, and must finish (with the
    rest of import) within the 120-second health-check limit. Build reusable
    clients here; never create per-request, per-instance, or expiring values
    (random values, keys, identifiers, timestamps, cached credentials) here; see
    utils/runtime_instance.py.
    """
    start_time = time.perf_counter()
    logger.info("🔥 Pre-warming container...")

    try:
        # 1. Pre-warm Bedrock model singleton
        logger.debug("  Initializing Bedrock model...")
        # Local modules
        from models.cached_bedrock import create_cached_bedrock_model

        create_cached_bedrock_model()

        # 2. Pre-warm MCP clients for known servers
        logger.debug("  Initializing MCP clients...")
        # Local modules
        from utils.mcp_client_factory import create_mcp_client

        mcp_servers = ["aws-api-mcp-server", "eks-mcp-server", "billing-cost-management-mcp-server"]
        for server in mcp_servers:
            try:
                create_mcp_client(server)
            except Exception as e:
                logger.debug(f"  MCP client {server} init skipped: {e}")

        # 3. Pre-warm Knowledge Base tools (if configured)
        logger.debug("  Initializing KB tools...")
        # Local modules
        from config.settings import COST_KB_ID, EKS_KB_ID, GAMELIFT_KB_ID
        from utils.kb_tools import create_kb_retrieve_tool

        for kb_id in [GAMELIFT_KB_ID, EKS_KB_ID, COST_KB_ID]:
            if kb_id:
                try:
                    create_kb_retrieve_tool(kb_id, AWS_REGION)
                except Exception as e:
                    logger.debug(f"  KB tool init skipped: {e}")

        elapsed = time.perf_counter() - start_time
        logger.info(f"✅ Container pre-warmed in {elapsed:.2f}s")

    except Exception as e:
        elapsed = time.perf_counter() - start_time
        logger.warning(f"⚠️ Pre-warming partially failed ({elapsed:.2f}s): {e}")


# Validate credentials at module load. Keep the result as a readiness signal
# instead of discarding it: a credential failure here means AWS calls will fail,
# so the entrypoint can return a clear "initializing/unavailable" message rather
# than an opaque downstream error on the first real request (#123). We do NOT
# hard-fail startup — that would crash-loop the container on a transient STS
# blip, and IAM role creds typically resolve momentarily after start.
_CREDENTIALS_OK = validate_aws_credentials()

# Pre-warm container at startup
prewarm_container()

app = BedrockAgentCoreApp()


def _log_trace_content_posture(decision, log) -> None:
    """Log the exported-telemetry content posture. No content values are logged.

    A clean redacting run reports that exported telemetry carries no content. A
    run with skipped guard paths reports, at WARNING, that redaction is
    incomplete and names the open paths rather than claiming no content. The
    opt-in reports that content capture is enabled.
    """
    if decision.capture_enabled:
        log.warning(
            "⚠️ Trace content capture is ENABLED (GBAW_CAPTURE_TRACE_CONTENT opt-in). "
            "For non-production use only: exported spans and OpenTelemetry log records "
            "may carry prompt and response content."
        )
    elif decision.skipped_paths:
        open_paths = "; ".join(decision.skipped_paths)
        log.warning(
            "⚠️ Trace content redaction incomplete: "
            f"{len(decision.skipped_paths)} guard path(s) were skipped, so some exported telemetry "
            "may carry content or identifiers that the skipped path would remove, until fixed. "
            f"Open path(s): {open_paths}"
        )
    else:
        log.info("🔒 Trace content redaction active: exported telemetry carries no prompt or response content")


# Record the exported-telemetry content posture (no content values are logged).
_log_trace_content_posture(_TRACE_CONTENT_DECISION, logger)

# AgentCore Runtime V2 restores every instance from one startup snapshot (see
# utils/runtime_instance.py). Draw trace and span IDs from os.urandom instead of
# the snapshot-shared ``random`` state, and register the span processor that
# stamps spans with this instance's identifier. The identifier itself is created
# at the first invocation, not here, so spans from startup work carry none.
harden_trace_id_generator()
install_instance_id_span_processor()


def _current_request_id() -> str:
    """Return the AgentCore request ID for log correlation, or ``-``.

    The runtime assigns a server-generated request ID per invocation. It is a
    non-sensitive correlation value (it is not derived from caller identity or
    content), so it may be logged as-is, after control-character normalization
    as a defensive measure. Binding it into every record is what lets the lines
    of a single invocation be correlated without emitting any raw identifier.
    """
    try:
        # Third-party packages
        from bedrock_agentcore.runtime.context import BedrockAgentCoreContext

        request_id = BedrockAgentCoreContext.get_request_id()
    except Exception:
        request_id = None
    return normalize_log_value(request_id) if request_id else "-"


# Standard library
import json as _json
import logging as _logging


class _SessionRedactingFormatter(_logging.Formatter):
    """Wrap the AgentCore SDK's JSON formatter to redact the session ID.

    Defined at module level (not inside the installer) so the ``isinstance``
    idempotence check in :func:`_install_sdk_session_redaction` recognizes a
    formatter this process already wrapped and never double-wraps it. Wrapping
    twice would re-tokenize an already-redacted ``sessionId`` and break the
    match with the application's ``Session:`` line.
    """

    def __init__(self, inner: _logging.Formatter) -> None:
        super().__init__()
        self._inner = inner

    def format(self, record: "_logging.LogRecord") -> str:
        rendered = self._inner.format(record)
        # The SDK formatter emits JSON; redact sessionId in place and fall back
        # to the untouched line if the shape is unexpected.
        try:
            payload = _json.loads(rendered)
        except (ValueError, TypeError):
            return rendered
        if isinstance(payload, dict) and payload.get("sessionId"):
            payload["sessionId"] = redact_identifier(payload["sessionId"])
            return _json.dumps(payload, ensure_ascii=False)
        return rendered


def _install_sdk_session_redaction() -> None:
    """Stop the AgentCore SDK log handler from emitting the raw session ID.

    ``BedrockAgentCoreApp`` installs its own JSON handler on the
    ``bedrock_agentcore.app`` logger. Its ``RequestContextFormatter`` reads the
    runtime session ID from a context variable and writes it verbatim on every
    invocation record. The frontend sets that session header to the
    environment-isolated thread ID, so the raw thread/session ID would otherwise
    reach the runtime log stream on every request.

    Because the formatter reads a context variable (not a record attribute), a
    ``logging.Filter`` cannot strip the field. The narrowest fix is to wrap the
    existing formatter so the serialized ``sessionId`` is replaced with a
    bounded, non-reversible token while ``requestId`` and everything else are
    preserved. The wrapper type is module-level, so a repeat call recognizes an
    already-wrapped formatter and does not stack a second wrapper. If the SDK's
    handler shape changes, this degrades to a no-op rather than breaking logging.
    """
    try:
        sdk_logger = _logging.getLogger("bedrock_agentcore.app")
        for handler in list(sdk_logger.handlers):
            base_formatter = handler.formatter
            if base_formatter is None:
                continue
            if isinstance(base_formatter, _SessionRedactingFormatter):
                continue
            handler.setFormatter(_SessionRedactingFormatter(base_formatter))
    except Exception:
        # Logging hardening must never prevent the app from starting.
        pass


_install_sdk_session_redaction()

# Memory ID from environment (set by AgentCore CLI or deployment)
MEMORY_ID = os.getenv("BEDROCK_AGENTCORE_MEMORY_ID")

# Fallback: Read from .bedrock_agentcore.yaml if env var not set
if not MEMORY_ID:
    try:
        # Standard library
        import pathlib

        config_file = pathlib.Path(__file__).parent.parent / ".bedrock_agentcore.yaml"
        if config_file.exists():
            with open(config_file, "r") as f:
                for line in f:
                    if "memory_id:" in line:
                        MEMORY_ID = line.split("memory_id:")[1].strip()
                        logger.info("📋 Memory ID loaded from config file")
                        break
    except Exception as e:
        logger.warning(f"⚠️ Could not read memory ID from config: {e}")

if USE_BEDROCK_SESSIONS and MEMORY_ID:
    logger.info("🧠 AgentCore Memory enabled")
elif USE_BEDROCK_SESSIONS:
    logger.warning("⚠️ BEDROCK_AGENTCORE_MEMORY_ID not set - memory disabled")
else:
    logger.info("ℹ️  Bedrock Sessions disabled")


def _hosted_signals() -> HostedSignals:
    """Return the hosted-runtime signals the identity decisions read."""
    return {
        "hosted_runtime": HOSTED_RUNTIME or HOSTED_RUNTIME_SIGNAL,
        "cognito_issuer": COGNITO_ISSUER,
        "cognito_client_id": COGNITO_CLIENT_ID,
    }


@app.entrypoint
def invoke_agent(prompt, context=None):
    """
    AgentCore Runtime entrypoint.

    Security features:
    - Input validation and sanitization
    - User context validation
    - Audit logging with sensitive data redaction

    Args:
        prompt: Can be a string or dict with 'prompt' key
        context: AgentCore RequestContext object (optional)

    Returns:
        Agent response string
    """
    request_id = _current_request_id()
    _request_id_token = _REQUEST_ID_VAR.set(request_id)
    try:
        # Per-instance initialization, once per process, before any other work.
        # On AgentCore Runtime platform version V2 every instance is restored
        # from one startup snapshot; the first invocation is the earliest point
        # that is guaranteed to run after the restore. This reseeds the shared
        # pseudo-random generator, rotates the log-redaction key, and mints the
        # instance identifier (utils/runtime_instance.py). Later calls are no-ops.
        ensure_instance_initialized()

        logger.info("=" * 80)
        logger.info("🚀 AGENTCORE INVOCATION START")
        logger.info("=" * 80)

        # Readiness gate (#123): if credentials failed at startup, re-check once
        # here (they may have resolved post-start) and return a clear message
        # rather than letting the request fail opaquely deep in an AWS call.
        global _CREDENTIALS_OK
        if not _CREDENTIALS_OK:
            _CREDENTIALS_OK = validate_aws_credentials()
            if not _CREDENTIALS_OK:
                logger.error("❌ Service not ready: AWS credentials unavailable")
                return "The service is still initializing and can't reach AWS yet. Please retry in a few moments."

        # The hosted runtime is configured for Cognito JWT bearer authorization.
        # AgentCore forwards the validated Authorization header to agent code;
        # application code independently verifies it before admitting claims.
        verified_runtime_identity = None

        # DIAGNOSTIC: Check AgentCore context object. Never log token contents,
        # raw identity values, or raw session identifiers.
        logger.info("🔍 AgentCore Context Inspection:")
        if context:
            logger.info(f"   Context type: {type(context)}")
            if hasattr(context, "session_id"):
                logger.info(f"   context.session_id: {redact_identifier(context.session_id)}")
        else:
            logger.info("   Context is None")

        # Extract enhanced user context
        if isinstance(prompt, dict):
            user_prompt = prompt.get("prompt", "")
            thread_id = prompt.get("thread_id")
            user_context = prompt.get("user_context", {})
            logger.info("📦 Prompt type: dict")
            logger.info(f"📦 Prompt key count: {len(prompt)}")
        else:
            user_prompt = str(prompt)
            thread_id = None
            user_context = {}
            logger.info(f"📦 Prompt type: {type(prompt)}")

        # Security: Validate and sanitize input
        #
        # TRUST BOUNDARY (PR #319 finding F2 / PR #320): the requester, tenant, workspace,
        # and groups in `user_context` are the VERIFIED frontend identity forwarded to this
        # AgentCore runtime entry. `validate_user_context` only allow-lists the permitted
        # keys and sanitizes their values (length/type) — it does NOT itself re-verify the
        # origin or authenticity of that identity. The validated values are what get placed
        # into the request context below (`set_request_context`) and are the ONLY identity
        # the downstream Source Control Connector authorization gate trusts. Therefore this
        # runtime endpoint must remain reachable only via that verified boundary; a caller
        # that could invoke it directly would be trusted as the forwarded principal.
        logger.info("🔒 Security: Validating input...")
        try:
            user_prompt = validate_prompt(user_prompt, strict_mode=False)
            user_context = validate_user_context(user_context)
            logger.info(f"✅ Input validation passed (prompt length: {len(user_prompt)})")
        except InputValidationError as e:
            logger.error(f"❌ Input validation failed: {e}")
            return f"I'm sorry, but I couldn't process your request: {e}"
        except SecurityViolationError as e:
            logger.error(f"🚨 Security violation detected: {e}")
            return "I'm sorry, but your request could not be processed due to security restrictions."

        shared_report_mode = COST_SNAPSHOT_STORE_REQUIRED or bool(COST_SNAPSHOT_TABLE_NAME)
        if hosted_bindings_missing(bindings_configured=DEPLOYMENT_BINDINGS_CONFIGURED, **_hosted_signals()):
            # run_server refuses to start in this state; this is a second check.
            # Answer like an identity failure so a caller cannot tell the two apart.
            logger.error("❌ Hosted runtime is missing its tenant or workspace binding; refusing request")
            return "I'm sorry, but your request could not be processed due to an identity verification issue."
        local_identity_bypass = local_identity_bypass_active(
            allow_local_identity_bypass=ALLOW_LOCAL_IDENTITY_BYPASS,
            **_hosted_signals(),
        )
        if not local_identity_bypass:
            try:
                verified_runtime_identity = verify_cognito_runtime_identity(
                    context,
                    issuer=COGNITO_ISSUER,
                    client_id=COGNITO_CLIENT_ID,
                )
            except RuntimeIdentityError:
                logger.warning("⚠️ Rejected request: Cognito runtime identity verification failed")
                return "I'm sorry, but your request could not be processed due to an identity verification issue."

            if not verified_runtime_identity.groups.intersection({"admin", "users"}):
                logger.warning("⚠️ Rejected request: verified user is not provisioned (admin or users group)")
                return "I'm sorry, but your request could not be processed due to an identity verification issue."

        # Security: Log sanitized request metadata only. The prompt itself is
        # PII-bearing and is never logged; its length is a safe bounded metric.
        logger.info(f"📝 User prompt accepted (length: {len(user_prompt)})")
        logger.info(f"🔗 Thread: {redact_identifier(thread_id)}")

        # Hosted identity comes only from the cryptographically verified access
        # token. Local development keeps the existing body identity fallback
        # because it has no hosted shared store or JWT authorizer.
        persistent_user_id = (
            verified_runtime_identity.subject_id
            if verified_runtime_identity is not None
            else user_context.get("user_id", "anonymous")
        )
        username = user_context.get("username", "user")
        display_name = user_context.get("display_name", username)
        auth_type = "cognito" if verified_runtime_identity is not None else user_context.get("auth_type", "unknown")
        actor_id = persistent_user_id

        # Rate limiting: per-user throttle (WA GenAI Lens: Operational Excellence 2.2)
        try:
            rl_key = get_rate_limit_key(persistent_user_id, "invoke_agent")
            check_rate_limit(rl_key, RATE_LIMIT_MAX_REQUESTS, RATE_LIMIT_WINDOW_SECONDS)
        except RateLimitExceeded as e:
            logger.warning(f"⚠️ Rate limit hit for user {redact_identifier(persistent_user_id)}: {e}")
            return str(e)

        # Use session_id from frontend (environment-isolated: dev-{threadId} or prod-{threadId})
        # This prevents dev/prod memory collision while maintaining conversation continuity.
        # A caller that names no conversation keeps its own runtime session (#743).
        session_id = resolve_memory_session_id(user_context.get("session_id"), thread_id, context)

        logger.info(f"👤 Authenticated user context [{auth_type}]")
        logger.info(f"🆔 Actor: {redact_identifier(actor_id)}")
        logger.info(f"📍 Session: {redact_identifier(session_id)} (environment-isolated)")

        verified_groups = (
            sorted(verified_runtime_identity.groups)
            if verified_runtime_identity is not None
            else user_context.get("groups", [])
        )
        verified_scopes = (
            sorted(verified_runtime_identity.scopes)
            if verified_runtime_identity is not None
            else user_context.get("scopes", [])
        )
        verified_client_id = (
            verified_runtime_identity.client_id
            if verified_runtime_identity is not None
            else user_context.get("client_id")
        )

        # Create enhanced agent context with rich user info. Hosted authority
        # fields are reconstructed from the verified JWT and deployment bindings;
        # body claims cannot elevate or replace them.
        agent_context = {
            "user_id": persistent_user_id,
            # Hosted-authority fields are reconstructed from the VERIFIED runtime
            # identity (validated JWT + deployment bindings), never from spoofable
            # agent/model input. Top-level groups/scopes carry the validated claims
            # into the request contextvar so downstream components (e.g. the Source
            # Control Connector authorization gate, which reads ctx.get("groups"))
            # resolve real membership; they fall back to the validated user_context
            # only when no verified identity is present, and default to empty so the
            # gate fails closed rather than KeyError-ing.
            "client_id": verified_client_id,
            "audience": verified_client_id if verified_runtime_identity is not None else user_context.get("audience"),
            "groups": verified_groups,
            "scopes": verified_scopes,
            "tenant": DEPLOYMENT_TENANT_ID if verified_runtime_identity is not None else user_context.get("tenant"),
            "workspace": (
                DEPLOYMENT_WORKSPACE_ID if verified_runtime_identity is not None else user_context.get("workspace")
            ),
            "session_id": session_id,
            "thread_id": thread_id,
            "username": username,
            "display_name": display_name,
            "auth_type": auth_type,
            "user_info": user_context,
            "actor_id": actor_id,
        }

        logger.info(f"🧠 Memory Configuration:")
        logger.info(f"   USE_BEDROCK_SESSIONS: {USE_BEDROCK_SESSIONS}")
        logger.info(f"   Memory configured: {bool(MEMORY_ID)}")
        logger.info(f"   Actor: {redact_identifier(actor_id)}")
        logger.info(f"   Session: {redact_identifier(session_id)}")

        # Run the orchestrator inline. Timeouts are enforced INSIDE the agent loop
        # by WallClockTimeoutHook (orchestrator 150s, specialists 90s), which
        # cancels the next tool call cleanly — emitting a paired toolResult so the
        # turn is never left half-written. The previous ThreadPoolExecutor +
        # future.result(timeout) ABANDONED the worker thread on timeout: it kept
        # running mid-tool-call and could persist a toolUse with no toolResult,
        # permanently poisoning the session (#155 / #125). The in-loop hooks fire
        # before the old 180s outer budget would have, so no coverage is lost.
        logger.info("🎯 Calling run_orchestrator (in-loop wall-clock hooks enforce timeout)...")
        # Bind cost-report reuse to the trusted deployment tenant/workspace plus
        # the request actor (#365). Set at the AgentCore boundary via a ContextVar
        # so nested specialist tool calls inherit it, and reset afterwards so the
        # scope never leaks across requests handled by the same worker.
        #
        # In shared mode the actor is taken only from the independently verified
        # Cognito access token. A conflicting body identity is rejected as an
        # identity-confusion signal. Raw identifiers are never logged.
        try:
            report_actor = resolve_scope_actor(
                trusted_actor=(verified_runtime_identity.subject_id if verified_runtime_identity is not None else None),
                body_user_id=user_context.get("user_id"),
                shared_mode=shared_report_mode,
            )
        except ScopeAuthorizationError:
            # Do not echo the offending identifiers; the message is generic.
            logger.warning("⚠️ Rejected request: could not establish a trusted cost-report actor")
            return "I'm sorry, but your request could not be processed due to an identity verification issue."

        report_scope = build_request_scope(
            report_actor,
            tenant=DEPLOYMENT_TENANT_ID,
            workspace=DEPLOYMENT_WORKSPACE_ID,
        )
        # Set both request-scoped contexts immediately before running the
        # orchestrator. The cost-report scope (#365) binds report reuse to the
        # trusted tenant/workspace/actor; the connector identity context lets
        # downstream components (e.g. the Source Control Connector service) read the
        # validated user_id/groups/session_id without relying on spoofable
        # model/tool arguments. Both tokens are reset in the finally block so the
        # scope and identity are isolated per invocation and never leak across
        # requests handled by the same worker.
        scope_token = set_request_scope(report_scope)
        _context_token = set_request_context(agent_context)
        try:
            response = run_orchestrator(query=user_prompt, context=agent_context)
        finally:
            reset_request_context(_context_token)
            reset_request_scope(scope_token)

        logger.info(f"✅ Orchestrator returned response")
        logger.info(f"   Response type: {type(response)}")

        response_text = ResponseParser.parse(response)
        logger.info(f"📤 Response processed: {len(response_text)} chars")
        logger.info("=" * 80)
        logger.info("✅ AGENTCORE INVOCATION COMPLETE")
        logger.info("=" * 80)

        return response_text

    except Exception as e:
        # Record a bounded, non-sensitive failure: the exception class, a typed
        # sanitized error code, the request ID for correlation, and bounded
        # raise-site frames (module:function:lineno). The raw exception message
        # is deliberately not emitted — a provider validation error or SDK error
        # body can quote caller values (prompt text, actor or session IDs) and
        # may itself carry CR/LF. The full rendered traceback is written only
        # when debug logging is explicitly enabled (a dev-only switch).
        logger.error("=" * 80)
        log_sanitized_exception(
            logger,
            "❌ AGENTCORE INVOCATION ERROR",
            e,
            request_id=request_id,
        )
        logger.error("=" * 80)

        return (
            "I encountered an error processing your request. Please try again or contact support if the issue persists."
        )
    finally:
        _REQUEST_ID_VAR.reset(_request_id_token)


def run_server():
    """Start the AgentCore application server.

    The listen address is resolved by ``resolve_runtime_host`` (config.settings):
    loopback for local execution, all-interfaces only inside the hosted
    AgentCore container. This is a shared entrypoint so both
    ``backend/src/agentcore_main.py`` and the thin wrapper
    ``backend/agentcore_main.py`` make an identical, tested bind decision.
    """
    host = resolve_runtime_host(
        hosted_runtime=HOSTED_RUNTIME,
        allow_local_identity_bypass=ALLOW_LOCAL_IDENTITY_BYPASS,
    )

    if hosted_bindings_missing(bindings_configured=DEPLOYMENT_BINDINGS_CONFIGURED, **_hosted_signals()):
        raise RuntimeConfigurationError(
            "Refusing to start: the runtime is hosted (GBAW_HOSTED_RUNTIME or a "
            "Cognito binding is set) but GBAW_TENANT_ID or GBAW_WORKSPACE_ID is "
            "empty. The deployment scripts always set both; redeploy, or unset the "
            "hosted settings for local development."
        )

    logger.info("🤖 Starting AgentCore Runtime...")
    logger.info(f"🔧 Mode: {'hosted (all-interfaces container bind)' if HOSTED_RUNTIME else 'local (loopback)'}")

    # Invocation guidance must be truthful about the boundary in front of the
    # process. The copy-paste anonymous curl is only correct when the identity
    # bypass is active on a loopback listener (the local dev backend): there the
    # request needs no Cognito access token. In hosted mode the JWT verifier
    # runs per request, so an unauthenticated curl would be rejected; we must
    # not print one, and we must never advertise the bind host in a URL when it
    # is 0.0.0.0 (that is a bind wildcard, not a reachable address).
    local_dev_backend = local_identity_bypass_active(
        allow_local_identity_bypass=ALLOW_LOCAL_IDENTITY_BYPASS,
        **_hosted_signals(),
    )
    if ALLOW_LOCAL_IDENTITY_BYPASS and not local_dev_backend:
        disabled_by = [
            name
            for name, present in (
                ("GBAW_HOSTED_RUNTIME", HOSTED_RUNTIME or HOSTED_RUNTIME_SIGNAL),
                ("GBAW_COGNITO_ISSUER", bool(COGNITO_ISSUER)),
                ("GBAW_COGNITO_CLIENT_ID", bool(COGNITO_CLIENT_ID)),
            )
            if present
        ]
        logger.warning(
            "⚠ GBAW_ALLOW_LOCAL_IDENTITY_BYPASS is ignored because hosted settings are present: "
            f"{', '.join(disabled_by)}. Every request needs a verified Cognito access token."
        )
    if local_dev_backend:
        logger.info(f"🌐 Listening on: http://{host}:{RUNTIME_PORT}")
        logger.info(
            f"💡 Test with: curl -X POST http://{host}:{RUNTIME_PORT}/invocations "
            "-H 'Content-Type: application/json' -d '{\"prompt\": \"Hello\"}'"
        )
    else:
        # Report the bind address as a bind, not as a browsable URL: a 0.0.0.0
        # bind is a wildcard, not somewhere a client connects.
        logger.info(f"🌐 Bound to {host}:{RUNTIME_PORT}")
        logger.info(
            "💡 Invocations require a verified Cognito access token; invoke through "
            "AgentCore with that token rather than an unauthenticated request."
        )

    # MCP connections handled by MCP Server Pool
    logger.info("🚀 MCP connections will use MCP Server Pool")

    app.run(host=host, port=RUNTIME_PORT)


# Configure for local development
if __name__ == "__main__":
    run_server()
