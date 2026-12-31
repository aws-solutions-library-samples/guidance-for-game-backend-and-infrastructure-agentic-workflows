#!/usr/bin/env python3
"""
# Orchestrator Agent

A specialized Strands agent that orchestrates game infrastructure management
by routing queries to appropriate specialist agents.

## What This Agent Does

Routes user queries about AWS game infrastructure to the most appropriate specialist:
- GameLift Agent: For fleet management, game server hosting
- EKS Agent: For Kubernetes cluster and pod management
- Cost Agent: For AWS spending analysis and optimization

## Memory Integration

Uses native AWS AgentCore Memory integration via AgentCoreMemorySessionManager.
Memory is automatically handled when session_manager is provided.
"""

# Standard library
import re
from datetime import date, datetime, timezone
from typing import Any

# Third-party packages
from strands import Agent

# Local modules
from agents.cost_report import CapturedCostRendering, begin_cost_report_capture, finish_cost_report_capture
from agents.cost_request_periods import requested_historical_periods
from agents.cost_specialist import cost_agent
from agents.eks_specialist import eks_agent
from agents.financial_guard import contains_unvalidated_financial_content, withheld_financial_reply_notice
from agents.gamelift_specialist import gamelift_agent
from agents.optimized_prompts import get_optimized_orchestrator_prompt, get_prompt_versions
from agents.specialist_capture import begin_specialist_capture, finish_specialist_capture
from config.settings import (
    AGENT_MAX_TURNS_ORCHESTRATOR,
    AGENT_TIMEOUT_ORCHESTRATOR_SECONDS,
    AWS_REGION,
    BEDROCK_AGENTCORE_MEMORY_ID,
    INFERENCE_CONFIG,
    USE_BEDROCK_SESSIONS,
)
from connector.config import SourceControlConfig
from models.cached_bedrock import create_bedrock_model_with_overrides, create_cached_bedrock_model
from utils.logger import logger
from utils.max_turns_hook import MaxTurnsHook
from utils.memory_identity import memory_actor_id
from utils.security import log_sanitized_exception, redact_identifier
from utils.wall_clock_timeout_hook import WallClockTimeoutHook

# Optional memory integration imports (may not be available in all environments)
try:
    # Third-party packages
    from bedrock_agentcore.memory.integrations.strands.config import AgentCoreMemoryConfig, RetrievalConfig

    # Local modules
    # `AgentCoreMemorySessionManager` here is the memory-scoped subclass; the
    # alias keeps the `orch.AgentCoreMemorySessionManager` patch target used by
    # existing tests.
    from utils.memory_context import MemoryScopedSessionManager as AgentCoreMemorySessionManager

    MEMORY_INTEGRATION_AVAILABLE = True
except ImportError:
    MEMORY_INTEGRATION_AVAILABLE = False

# Optional semantic memory imports
try:
    # Local modules
    from utils.semantic_memory import extract_and_save_user_info

    SEMANTIC_MEMORY_AVAILABLE = True
except ImportError:
    SEMANTIC_MEMORY_AVAILABLE = False


_COST_REPORT_ID_PATTERN = re.compile(r"(?<![A-Za-z0-9_-])cost-[0-9a-f]{32}(?![A-Za-z0-9_-])", re.IGNORECASE)
_COST_REPORT_FOLLOWUP_FAILURE = (
    "## Cost Report Unavailable\n\n"
    "The report follow-up did not complete through the validated snapshot path. "
    "Retry with the report ID and exact service names.\n\n"
    "No unverified financial report was produced."
)
# Deterministic failure for a *fresh* cost-bearing request (not a report-ID
# follow-up) that never produced an authoritative rendering — including a cost
# specialist that failed before invoking get_cost_report. Contains no numbers.
_COST_REPORT_UNAVAILABLE = (
    "## Cost Report Unavailable\n\n"
    "This cost request did not complete through the validated Cost Explorer report path, "
    "so no spending figures can be shown. Retry the cost question, optionally specifying an "
    "explicit start and end date.\n\n"
    "No unverified financial report was produced."
)
_COST_GUIDANCE_HEADING = "## Cost Guidance\n\n"
_COST_GUIDANCE_BODY = (
    "Review utilization, right-sizing, idle resources, commitment options, and workload scheduling. "
    "Use the validated Cost Explorer report path for account totals, shares, or historical spending. "
    "No unverified financial value was shown."
)
_COST_ADVISORY_GUIDANCE = _COST_GUIDANCE_HEADING + _COST_GUIDANCE_BODY
# Forecast turns never show a forecast figure (an owned forecast rendering is
# tracked in #625), so their guidance says so before the shared advice.
_FORECAST_COST_GUIDANCE = (
    _COST_GUIDANCE_HEADING + "This assistant does not show numeric cost forecasts. " + _COST_GUIDANCE_BODY
)
_COST_TOPIC_PATTERN = re.compile(
    r"\b(?:cost|costs|costing|spend|spending|billing|bills?|budgets?|prices?|pricing|forecast|"
    r"savings?|discounts?|invoice|expenses?|charges?|fees?|estimates?|cheapest|expensive)\b",
    re.IGNORECASE,
)
_OPERATIONAL_IDENTIFIER_PATTERN = re.compile(
    r"\b(?:eks|kubernetes|cluster|namespace|pod|deployment|resource|label|tag|annotation)\b"
    r"[^\n]{0,80}\b(?:billing|cost-center|cost\s+center)\b"
    r"|\b(?:billing|cost-center|cost\s+center)\b[^\n]{0,80}"
    r"\b(?:eks|kubernetes|cluster|namespace|pod|deployment|resource|label|tag|annotation)\b",
    re.IGNORECASE,
)

# Detection of requests that require an authoritative *account* cost snapshot.
# Advisory questions such as "How much does GameLift cost?", "cost optimization
# strategies", or "budget planning" intentionally do not match: those may use
# KB/MCP recommendations or public pricing without claiming actual account totals.
_FORECAST_COST_PATTERN = re.compile(
    r"\b(?:forecast|forecasting|projection|projected|next\s+(?:week|month|quarter|year)|future)\b",
    re.IGNORECASE,
)

# Wider detection of forecast requests, used only to decide which captured
# historical reports a turn may return (and that a forecast is not a request for
# a historical report). It adds forecast phrasings the narrow pattern above
# misses, such as "predict", "over the next three months", "what will my bill
# be", "my expected bill", or "outlook"; a historical question that matches it
# keeps only reports for periods it names.
# A negated "expect" ("I didn't expect my bill to be this high") describes a
# bill already incurred, so it does not mark a forecast. The negation must come
# directly before "expect"; the apostrophe may be missing ("didnt", "dont").
_NOT_NEGATED = (
    r"(?<!n't\s)(?<!n\u2019t\s)(?<!\bnot\s)(?<!\bnever\s)"
    r"(?<!\bdidnt\s)(?<!\bdont\s)(?<!\bdoesnt\s)(?<!\bwasnt\s)(?<!\bwerent\s)"
)
_FORECAST_REQUEST_PATTERN = re.compile(
    _FORECAST_COST_PATTERN.pattern + r"|\bpredict(?:s|ed|ing|ion|ions)?\b"
    r"|\bupcoming\b"
    r"|\boutlook\b"
    r"|\bnext\s+(?:\d+|few|several|two|three|four|five|six|nine|twelve)\s+(?:days?|weeks?|months?|quarters?|years?)\b"
    r"|\b(?:rest|remainder)\s+of\s+(?:the|this)\s+(?:week|month|quarter|year)\b"
    r"|\b(?:what|how\s+much)\s+will\b[^\n]{0,60}\b(?:bills?|costs?|spend|spending|charges?|pay|owe)\b"
    r"|\bwill\s+(?:i|we|my|our)\b[^\n]{0,40}\b(?:bills?|costs?|spend|spending|charges?|pay|owe|be\s+(?:billed|charged))\b"
    r"|\bgoing\s+to\s+(?:cost|spend|pay|be\s+(?:billed|charged))\b"
    r"|" + _NOT_NEGATED + r"\bexpect(?:s|ing)?\s+to\s+(?:pay|spend|owe|be\s+(?:billed|charged))\b"
    r"|" + _NOT_NEGATED + r"\bexpect\s+(?:my|our)\b[^\n]{0,40}\b(?:bills?|costs?|spend|spending|charges?)\b"
    # "Expected" counts only before a bill, spend, or charges word, so a pricing
    # question ("the expected cost of an instance") is not a forecast.
    # "Estimated" counts only before "bill", because Cost Explorer calls an open
    # period's actual charges estimated.
    r"|\bexpected\s+(?:aws\s+)?(?:bills?|spend|spending|charges?)\b"
    r"|\bestimated\s+(?:aws\s+)?bills?\b"
    r"|\bestimate\s+(?:(?:of|for)\s+)?(?:my|our)\b[^\n]{0,40}\b(?:bills?|costs?|spend|spending|charges?)\b"
    r"|\bproject\s+(?:my|our|the)\b[^\n]{0,40}\b(?:bills?|costs?|spend|spending)\b",
    re.IGNORECASE,
)

_EXPLICIT_ACTUAL_COST_PATTERN = re.compile(
    r"\bhow\s+much\s+(?:am\s+i|are\s+we|did\s+i|did\s+we|have\s+i|have\s+we)\b"
    r"|\bcosting\s+(?:me|us)\b"
    r"|\b(?:my|our)\b[^\n]{0,60}\b(?:spend|spending|bill|charges?|expenditure)\b"
    r"|\b(?:today|yesterday|last\s+(?:week|month|quarter|year))\b[^\n]{0,80}"
    r"\b(?:costs?|bill|charges?|expenditure|savings?)\b"
    r"|\bwhat\s+(?:did|was)\b[^\n]{0,80}\b(?:cost|costs|bill|charges?|expenditure|savings?)\b",
    re.IGNORECASE,
)

_ADVISORY_COST_PATTERN = re.compile(
    r"\b(?:optim(?:ization|isation|ize|ise)|strateg(?:y|ies)|best\s+practices|cheapest|"
    r"reduce|saving|savings|architecture|pricing\s+models?)\b",
    re.IGNORECASE,
)

_COST_INTENT_PATTERN = re.compile(
    r"\b(?:cost report|cost breakdown|billing statement|invoice)\b"
    r"|\btotal\s+costs?\b"
    r"|\b(?:my|our)\b[^\n]{0,80}\b(?:costs?|spend|spending|bill|charges?|expenditure)\b"
    r"|\b(?:show|list|give|provide|summarize|break\s+down)\b[^\n]{0,100}"
    r"\b(?:costs?|spending|bill|charges?|expenditure)\b"
    r"|\b(?:costs?|spending|charges?|expenditure)\b[^\n]{0,60}\b(?:by\s+service|today|yesterday|"
    r"this\s+month|last\s+month|this\s+quarter|last\s+quarter|this\s+year|last\s+year|"
    r"for\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?:\s+\d{4})?)\b"
    r"|\b(?:today|yesterday|last\s+(?:week|month|quarter|year))\b[^\n]{0,80}"
    r"\b(?:costs?|bill|charges?|expenditure|savings?)\b"
    r"|\b(?:costs?|bill|charges?|expenditure|savings?)\b[^\n]{0,80}"
    r"\b(?:today|yesterday|last\s+(?:week|month|quarter|year))\b"
    r"|\bwhat\s+(?:did|was)\b[^\n]{0,80}\b(?:cost|costs|bill|charges?|expenditure|savings?)\b"
    r"|\bcosting\s+(?:me|us)\b"
    r"|\bhow\s+much\s+(?:am\s+i|are\s+we|did\s+i|did\s+we|have\s+i|have\s+we)\b",
    re.IGNORECASE,
)

# Detection of requests for advice on lowering or optimizing cost ("How do I
# reduce data transfer costs?", "ways to cut our bill", "optimize my EC2
# spend"), which ask for guidance rather than a historical report even when
# they say "my bill" or "our spend". A cost-cutting verb counts only where the
# question asks for it: at the start of a sentence, after "to", "how", a pronoun,
# or a modal, or as "for reducing" and similar, and only with a cost noun at most
# four words later in the same clause. "Did rightsizing reduce my bill?" and
# "the months with lower spend" are not advice. "Cost optimization" and "spend
# optimization" count on their own.
_COST_ADVICE_PATTERN = re.compile(
    r"(?:(?:(?:^|[.?!:;])\s*|\b(?:to|how|i|we|you|me|us|can|could|should|would)\s+)"
    r"(?:reduce|lower|cut|decrease|minimi[sz]e|optimi[sz]e|save\s+on)"
    r"|\b(?:for|about|on)\s+(?:reducing|lowering|cutting|decreasing|minimi[sz]ing|optimi[sz]ing|saving\s+on))"
    r"\b(?:\s+[^\s.,;:?!]+){0,4}?\s+(?:costs?|spend|spending|bills?|charges?|expenses?)\b"
    r"|\b(?:cost|spend|spending)\s+optimi[sz]ation\b",
    re.IGNORECASE,
)


def _is_cost_report_followup(query: str) -> bool:
    """Return whether a query references a production-format cost report ID."""
    return _COST_REPORT_ID_PATTERN.search(query) is not None


def _is_operational_identifier_query(query: str) -> bool:
    """Return whether financial vocabulary is used only as an AWS identifier."""
    return _OPERATIONAL_IDENTIFIER_PATTERN.search(query) is not None


def _is_cost_advice_request(query: str) -> bool:
    """Return whether a query asks how to lower or optimize cost rather than what was spent.

    A question that, with its advice phrases removed, still mentions cost or
    reads as a report request is not advice: "How much did I spend last month,
    and how do I reduce those costs?", "Show my costs by service and how to
    reduce data transfer costs" and "How do I reduce costs? List the top
    services by spend this month." keep their reports. Checking for any
    remaining cost word, not only the report patterns, keeps a figure request
    phrased with "spend" or an unrecognized period on the report path.
    """
    if _COST_ADVICE_PATTERN.search(query) is None:
        return False
    rest = _COST_ADVICE_PATTERN.sub(" ", query)
    return (
        _COST_TOPIC_PATTERN.search(rest) is None
        and _EXPLICIT_ACTUAL_COST_PATTERN.search(rest) is None
        and _COST_INTENT_PATTERN.search(rest) is None
    )


def _has_cost_intent(query: str) -> bool:
    """Return whether a query requires an authoritative historical cost report."""
    if _FORECAST_COST_PATTERN.search(query):
        return False
    if _is_cost_advice_request(query):
        return False
    if _EXPLICIT_ACTUAL_COST_PATTERN.search(query):
        return True
    if _is_operational_identifier_query(query):
        return False
    if _ADVISORY_COST_PATTERN.search(query):
        return False
    return _COST_INTENT_PATTERN.search(query) is not None


def _is_forecast_request(query: str) -> bool:
    """Return whether a query asks about future or projected cost."""
    return _FORECAST_REQUEST_PATTERN.search(query) is not None


def _utc_today() -> date:
    """Return today's UTC date. Patched in tests for a deterministic date."""
    return datetime.now(timezone.utc).date()


def _named_period_section(
    query: str, renderings: list[CapturedCostRendering], today: date, *, forecast_request: bool
) -> str | None:
    """Return the authoritative section for a forecast or cost-advice request, or ``None``.

    Neither request asks for a historical report: forecast figures are never
    validated, and cost advice is the fixed guidance. A rendering is kept only
    when its period (or, for a typed report-creation error, its requested dates)
    equals a historical period the question names; renderings for any other
    period (for example, baseline months, or the last complete month built for
    advice) are dropped. For each named period the most recent matching
    rendering is kept, and the kept renderings are followed by the fixed
    non-numeric guidance; the forecast variant says no numeric forecast is shown.
    ``None`` means no rendering matches or the named periods could not be
    resolved; the caller then returns its advisory composition: markers for any
    consulted GameLift or EKS specialist plus the guidance.
    """
    kind = "Forecast" if forecast_request else "Cost advice"
    try:
        periods = requested_historical_periods(query, today)
    except Exception:  # The resolver reads user text; never fail the request on it.
        logger.warning(f"{kind} period resolution failed; returning the cost guidance")
        return None
    kept: list[str] = []
    for period in periods:
        for entry in reversed(renderings):
            if period.matches(entry.start, entry.end_inclusive):
                if entry.rendering not in kept:
                    kept.append(entry.rendering)
                break
    logger.info(
        f"{kind} request: kept {len(kept)} of {len(renderings)} captured cost rendering(s) "
        f"for {len(periods)} named historical period(s)"
    )
    if not kept:
        return None
    return "\n\n".join([*(section.strip() for section in kept), _cost_guidance(forecast_request)])


def _has_cost_topic(query: str) -> bool:
    """Return whether a query enters the cost/pricing advisory domain."""
    if _is_operational_identifier_query(query):
        return False
    return _COST_TOPIC_PATTERN.search(query) is not None


# The cost specialist reports under this service name; its output is sourced from
# the authoritative cost rendering, never re-used as a composed prose section.
_COST_SERVICE_NAME = "cost"
_NON_COST_COMPLETION_SECTIONS = {
    "gamelift": (
        "## GameLift\n\n"
        "The GameLift specialist completed its operational lookup. Ask a focused GameLift follow-up "
        "to view the detailed fleet result without mixing it with financial output."
    ),
    "eks": (
        "## EKS\n\n"
        "The EKS specialist completed its operational lookup. Ask a focused EKS follow-up "
        "to view the detailed cluster result without mixing it with financial output."
    ),
}


def _cost_attempted(query: str, specialist_outputs: list[tuple[str, str]]) -> bool:
    """Whether the query requires an authoritative account-cost snapshot.

    Query intent is authoritative here. Merely invoking the Cost specialist is
    insufficient because advisory optimization and architecture questions may
    legitimately use documentation or recommendation tools without generating
    an account cost report.
    """
    del specialist_outputs  # Retained in the signature for call-site clarity.
    return _has_cost_intent(query) and not _is_forecast_request(query)


def _safe_non_cost_sections(specialist_outputs: list[tuple[str, str]]) -> list[str]:
    """Return deterministic nonfinancial markers for consulted specialists.

    Captured specialist prose is model-authored and may contain arbitrary
    financial language. Mixed cost responses therefore expose only fixed
    service markers; users can request each operational result separately.
    """
    sections: list[str] = []
    for service_name, output in specialist_outputs:
        normalized = service_name.strip().lower()
        if normalized == _COST_SERVICE_NAME or not output or not output.strip():
            continue
        sections.append(
            _NON_COST_COMPLETION_SECTIONS.get(
                normalized,
                f"## {service_name.strip() or 'Specialist'}\n\nThe specialist completed its operational lookup.",
            )
        )
    return sections


def _cost_specialist_ran(specialist_outputs: list[tuple[str, str]]) -> bool:
    return any(name.strip().lower() == _COST_SERVICE_NAME for name, _ in specialist_outputs)


def _compose_advisory_response(specialist_outputs: list[tuple[str, str]], *, forecast_request: bool = False) -> str:
    """Compose safe operational context plus deterministic cost guidance.

    Model-authored Cost specialist prose is intentionally never returned unless
    it came through the authoritative report capture. Advisory/forecast requests
    receive deterministic, nonnumeric guidance instead; forecast requests get the
    variant that says no numeric forecast is shown.
    """
    return "\n\n".join([*_safe_non_cost_sections(specialist_outputs), _cost_guidance(forecast_request)])


def _cost_guidance(forecast_request: bool) -> str:
    """Return the fixed cost guidance for a forecast or a general cost-advice turn."""
    return _FORECAST_COST_GUIDANCE if forecast_request else _COST_ADVISORY_GUIDANCE


def _compose_final_response(
    authoritative_section: str,
    specialist_outputs: list[tuple[str, str]],
    *,
    cost_only: bool,
) -> str:
    """Deterministically assemble the final answer around an authoritative cost section.

    ``authoritative_section`` is the only source of financial content — the
    validated cost tool's rendering, its typed error, or the deterministic
    "Cost Report Unavailable" failure. Captured non-cost specialist sections are
    sanitized (fail-closed) and placed ahead of it in fixed service order. The
    orchestrator model's own prose is discarded entirely, so no model-authored
    financial value can escape.

    ``cost_only`` (report-ID follow-ups) returns just the authoritative section,
    preserving the prior single-section behavior.
    """
    if cost_only:
        return authoritative_section

    non_cost_sections = _safe_non_cost_sections(specialist_outputs)
    if not non_cost_sections:
        return authoritative_section

    return "\n\n".join([*non_cost_sections, authoritative_section.strip()])


def _finish_turn(agent: Any, session_manager: Any, turn_token: Any, replacement_text: str | None) -> None:
    """Commit the staged turn, scrubbed when the model's reply was replaced.

    ``replacement_text`` is the text the user was shown when it is not the
    model's own reply, else ``None``. Only the staged session turn is scrubbed
    (every assistant text and reasoning block, every tool input and every tool
    result added during the invocation). The agent's own ``messages`` are not:
    the agent is built for this request and dropped when it returns, so stored
    session history is the only way a turn reaches a later one. A failed
    session write is logged and does not fail the request; because only
    scrubbed copies are written, it cannot store withheld text, and the next
    restore repairs any role run a partial write leaves.
    """
    commit_turn = getattr(session_manager, "commit_turn", None)
    if commit_turn is None:
        return
    try:
        commit_turn(agent, replacement_text, token=turn_token)
    except Exception as exc:
        log_sanitized_exception(logger, "Session turn was not fully stored", exc)


def run_orchestrator(query: str, context: dict = None):
    """
    Orchestrator with native AgentCore Memory integration.

    Args:
        query: User query string
        context: Request context with user_id and session_id for memory

    Returns:
        Agent response string
    """
    try:
        logger.info(f"🎮 Orchestrator processing query ({len(query)} chars)")
        logger.info(f"📋 Prompt versions: {get_prompt_versions()}")

        cost_report_followup = _is_cost_report_followup(query)
        forecast_request = _is_forecast_request(query) and not cost_report_followup
        # Cost advice ("How do I reduce data transfer costs?") does not ask for a
        # historical report either, so like a forecast it keeps only the reports
        # for past periods it names.
        advice_request = not (forecast_request or cost_report_followup) and _is_cost_advice_request(query)
        # Read the date once, before the turn, so a turn that crosses UTC
        # midnight still resolves "last month" against the day it started.
        request_today = _utc_today()
        agent_tools = [cost_agent] if cost_report_followup else [gamelift_agent, eks_agent, cost_agent]
        if cost_report_followup:
            logger.info("Routing cost report ID follow-up exclusively through the cost specialist")

        # Per-agent inference parameters (WA GenAI Lens: Performance Efficiency 2)
        inf = INFERENCE_CONFIG.get("orchestrator")
        orch_model = create_bedrock_model_with_overrides(**inf) if inf else create_cached_bedrock_model()

        # Conditionally register the Source Control Connector specialist. It is a read-only
        # IaC-context capability, so the specialist is added to the orchestrator tool set
        # ONLY when the Connector is enabled and validly configured. When disabled, the
        # baseline specialist set is unchanged, so the platform behaves exactly as it does
        # today. Built once and reused in both Agent constructions below to avoid divergence
        # between the memory and fallback paths.
        #
        # Derives from agent_tools so the cost-report-ID follow-up routing is preserved: on
        # a follow-up the tool set is exclusively the cost specialist, and the source-control
        # specialist is NOT appended (never dilute the deterministic cost-report path).
        specialist_tools = list(agent_tools)
        orchestrator_prompt = get_optimized_orchestrator_prompt()
        if not cost_report_followup and SourceControlConfig.load().enabled:
            # Local import: keeps the connector out of the import graph for deployments where
            # the Connector is disabled and avoids a hard dependency then.
            # Local modules
            from agents.source_control_specialist import source_control_agent

            specialist_tools.append(source_control_agent)
            # Register the specialist for read-only IaC-context questions. Appended only when
            # enabled so the base prompt (and its version) is untouched when disabled.
            orchestrator_prompt = (
                orchestrator_prompt + "\n\n- sourcecontrol_agent: read-only IaC context — "
                "read and explain existing Infrastructure-as-Code (CloudFormation, Terraform). "
                "Never mutates live AWS and never opens pull requests."
            )

        # Extract memory parameters from context
        actor_id = None
        session_id = None
        if context and isinstance(context, dict):
            actor_id = context.get("user_id") or context.get("actor_id")
            session_id = context.get("session_id")
            logger.debug(
                f"👤 Memory context resolved (actor={redact_identifier(actor_id)}, "
                f"session={redact_identifier(session_id)})"
            )

        # AgentCore Memory is given a pseudonymous actor ID, never the raw subject:
        # the memory service puts the actor ID on its own trace spans. A subject
        # that is not a usable string disables memory for this request.
        try:
            memory_actor = memory_actor_id(actor_id)
        except ValueError:
            memory_actor = None

        # Create agent with or without memory
        session_manager = None
        if USE_BEDROCK_SESSIONS and BEDROCK_AGENTCORE_MEMORY_ID and memory_actor and session_id:
            # Use native AgentCore Memory integration
            logger.debug("🧠 Creating agent with AgentCore Memory")

            try:
                # Create memory config with retrieval config for LTM
                # Namespace pattern: {actorId} - scoped to user for cross-session memory
                config = AgentCoreMemoryConfig(
                    memory_id=BEDROCK_AGENTCORE_MEMORY_ID,
                    session_id=session_id,
                    actor_id=memory_actor,
                    retrieval_config={
                        "{actorId}": RetrievalConfig(
                            top_k=10,  # Retrieve more memories for better context
                            relevance_score=0.25,  # Lower threshold to catch name/identity queries
                            strategy_id="user_facts",  # LTM semantic memory strategy
                        )
                    },
                    # Strip historical toolUse/toolResult blocks when replaying a
                    # session's stored events into model context. AgentCore events
                    # are immutable, and an interrupted turn (request timeout, a
                    # parallel-tool exception, process death) can persist a toolUse
                    # with no matching toolResult. Without this, that orphan is
                    # replayed every turn and Bedrock Converse rejects the whole
                    # session ("toolResult blocks exceed toolUse blocks of previous
                    # turn") — permanently bricking it, regardless of model. We keep
                    # the conversational text; prior tool I/O is re-fetchable. (#155)
                    filter_restored_tool_context=True,
                )
                logger.debug(f"✅ Config created with LTM retrieval enabled")
                logger.debug(f"   Namespace pattern: {{actorId}} (resolves to: {redact_identifier(actor_id)})")
                logger.debug(f"   Retrieval: top_k=10, relevance_score=0.25, strategy=user_facts")

                # Create session manager and agent with memory
                session_manager = AgentCoreMemorySessionManager(agentcore_memory_config=config, region_name=AWS_REGION)
                agent = Agent(
                    system_prompt=orchestrator_prompt,
                    tools=specialist_tools,
                    model=orch_model,
                    session_manager=session_manager,
                    # The default Strands handler prints streamed model text and tool
                    # names to stdout, which the hosted runtime ships to its logs.
                    callback_handler=None,
                    hooks=[
                        MaxTurnsHook(AGENT_MAX_TURNS_ORCHESTRATOR),
                        WallClockTimeoutHook(AGENT_TIMEOUT_ORCHESTRATOR_SECONDS),
                    ],
                )
                logger.debug("✅ Agent created with memory")

            except Exception as e:
                log_sanitized_exception(logger, "⚠️ Memory setup failed, using fallback", e)
                agent = None
                session_manager = None
        else:
            logger.debug("ℹ️  Memory not configured, using agent without memory")
            agent = None

        # Fallback: Create agent without memory
        if agent is None:
            agent = Agent(
                system_prompt=orchestrator_prompt,
                tools=specialist_tools,
                model=orch_model,
                callback_handler=None,
                hooks=[
                    MaxTurnsHook(AGENT_MAX_TURNS_ORCHESTRATOR),
                    WallClockTimeoutHook(AGENT_TIMEOUT_ORCHESTRATOR_SECONDS),
                ],
            )

        # Run the agent
        logger.debug("🚀 Running agent...")
        cost_report_capture = begin_cost_report_capture()
        specialist_capture = begin_specialist_capture()
        guardrail_intervened = False
        # Stage the turn: no message reaches session memory until the reply
        # the user sees is known (#923).
        model_response: Any = None
        begin_turn = getattr(session_manager, "begin_turn", None)
        turn_token = begin_turn() if begin_turn is not None else None
        try:
            response: Any = agent(query)
            model_response = response
            guardrail_intervened = getattr(response, "stop_reason", None) == "guardrail_intervened"
        except Exception as exc:
            authoritative_cost_response = finish_cost_report_capture(cost_report_capture)
            specialist_outputs = finish_specialist_capture(specialist_capture)
            if (forecast_request or advice_request) and authoritative_cost_response is not None:
                authoritative_cost_response = _named_period_section(
                    query, cost_report_capture.renderings, request_today, forecast_request=forecast_request
                )
                if authoritative_cost_response is None:
                    kind = "Forecast" if forecast_request else "Cost advice"
                    logger.warning(f"{kind} request failed after a validated cost report; returning the cost guidance")
            if authoritative_cost_response is not None:
                logger.warning(
                    "Orchestrator failed after a validated cost report; returning the deterministic rendering"
                )
                response = _compose_final_response(
                    authoritative_cost_response,
                    specialist_outputs,
                    cost_only=cost_report_followup,
                )
            elif cost_report_followup:
                # The failing call is the orchestrator model loop over the user
                # prompt; its exception message can quote the prompt or a
                # provider validation payload, so record the sanitized
                # class/code/request-id and bounded raise-site frames rather than
                # the raw message or rendered traceback.
                log_sanitized_exception(
                    logger, "Cost report ID follow-up failed before producing a deterministic rendering", exc
                )
                response = _COST_REPORT_FOLLOWUP_FAILURE
            elif _cost_attempted(query, specialist_outputs):
                # A fresh account-report request raised before producing an
                # authoritative rendering. Fail closed and preserve only safe
                # non-cost specialist sections.
                log_sanitized_exception(
                    logger, "Cost-bearing request raised before a validated cost report; failing closed", exc
                )
                response = _compose_final_response(
                    _COST_REPORT_UNAVAILABLE,
                    specialist_outputs,
                    cost_only=False,
                )
            elif _cost_specialist_ran(specialist_outputs) or _has_cost_topic(query):
                # Advisory/forecast request: discard model-authored financial
                # prose and return deterministic nonnumeric guidance, composed
                # with any safe non-cost specialist context.
                if not cost_report_capture.renderings:
                    logger.warning(
                        "Cost advisory or forecast request raised before a validated cost report; "
                        "returning the cost guidance"
                    )
                response = _compose_advisory_response(specialist_outputs, forecast_request=forecast_request)
            else:
                # Pure operational failure with no cost involvement: preserve the
                # existing behavior and surface the error. Nothing from the
                # turn is stored: the manager is per request and is dropped
                # uncommitted. Discarding here only makes that explicit.
                discard_turn = getattr(session_manager, "discard_turn", None)
                if discard_turn is not None:
                    discard_turn(turn_token)
                raise
        else:
            authoritative_cost_response = finish_cost_report_capture(cost_report_capture)
            specialist_outputs = finish_specialist_capture(specialist_capture)
            if (forecast_request or advice_request) and authoritative_cost_response is not None:
                authoritative_cost_response = _named_period_section(
                    query, cost_report_capture.renderings, request_today, forecast_request=forecast_request
                )
            if authoritative_cost_response is not None:
                # A cost-report tool produced the authoritative financial section.
                # Compose it deterministically with any captured GameLift/EKS
                # specialist output and discard the orchestrator's own prose, so
                # no model can replace or independently calculate those values
                # while multi-specialist context is preserved.
                response = _compose_final_response(
                    authoritative_cost_response,
                    specialist_outputs,
                    cost_only=cost_report_followup,
                )
            elif cost_report_followup:
                logger.error("Cost report ID follow-up returned without invoking the deterministic reuse path")
                response = _COST_REPORT_FOLLOWUP_FAILURE
            elif _cost_attempted(query, specialist_outputs):
                # A fresh account-report request completed without a validated
                # snapshot. Preserve safe operational sections and fail closed
                # for the financial portion.
                logger.warning("Cost-bearing request completed without a validated cost report; failing closed")
                response = _compose_final_response(
                    _COST_REPORT_UNAVAILABLE,
                    specialist_outputs,
                    cost_only=False,
                )
            elif _cost_specialist_ran(specialist_outputs):
                # Cost advisory/forecast path without a historical report. Use
                # deterministic nonnumeric guidance with safe operational markers.
                response = _compose_advisory_response(specialist_outputs, forecast_request=forecast_request)
            else:
                # If the routing model answers a cost topic directly, discard
                # its prose and return deterministic nonnumeric guidance. For a
                # non-cost query, inspect the actual model output as the final
                # defense: a volunteered monetary claim is replaced with a
                # dedicated, number-free notice so a non-cost question is not
                # answered with cost guidance.
                if _has_cost_topic(query):
                    response = _cost_guidance(forecast_request)
                elif contains_unvalidated_financial_content(str(response)):
                    response = withheld_financial_reply_notice()

        # One post-processing step for the success and handled-exception paths.
        # When the user sees anything other than the model's own reply, nothing
        # the model wrote this turn may reach a later turn (#923). An unhandled
        # exception re-raises above and never commits, so that turn is not stored.
        _finish_turn(agent, session_manager, turn_token, None if response is model_response else str(response))

        # Extract and save semantic memories for LTM (non-blocking). Retrieved
        # memory reaches the model outside the input Guardrail, so a turn the
        # Guardrail stopped is never written: its input may not have passed the
        # input checks.
        if guardrail_intervened:
            logger.info("Skipping long-term memory extraction for a turn the Guardrail stopped")
        elif USE_BEDROCK_SESSIONS and BEDROCK_AGENTCORE_MEMORY_ID and memory_actor:
            if SEMANTIC_MEMORY_AVAILABLE:
                try:
                    extract_and_save_user_info(memory_actor, query, str(response))
                except Exception as e:
                    log_sanitized_exception(logger, "⚠️ Semantic memory extraction skipped", e)

        logger.info(f"✅ Orchestrator complete ({len(str(response))} chars)")
        return response

    except Exception as e:
        log_sanitized_exception(logger, "❌ Orchestrator error", e)
        raise
