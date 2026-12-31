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
import unicodedata
from datetime import date, datetime, timezone
from typing import Any

# Third-party packages
from strands import Agent

# Local modules
from agents.cost_report import (
    EKS_COST_SCOPE,
    GAMELIFT_COST_SCOPE,
    CapturedCostRendering,
    CostServiceScope,
    begin_cost_report_capture,
    combine_cost_service_scopes,
    finish_cost_report_capture,
    reset_cost_service_scope,
    reset_fresh_cost_reports_allowed,
    set_cost_service_scope,
    set_fresh_cost_reports_allowed,
)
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


_COST_REPORT_ID_PATTERN = re.compile(r"(?<![A-Za-z0-9])cost\s*[-_]?\s*[0-9a-f]{32}(?![0-9a-f])", re.IGNORECASE)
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


# Service scope of a cost question (issue #922). A cost question that names
# EKS or GameLift, and no other AWS service, gets a report filtered to that
# service's Cost Explorer line items, so the account total is never shown as
# that service's cost. Every non-negated EKS or GameLift mention joins the scope
# ("EKS bill vs GameLift" keeps both).
#
# The report stays account-wide when the question also affirmatively asks for
# account totals, top services or every service, or names another AWS service,
# because the account report answers all of those parts. An account-wide phrase
# that is negated ("do not show my total bill; show EKS cost only") does not
# count, so the narrower explicit scope wins. A negated service ("not EKS") does
# not join the scope. A negation counts only when it is attached to the phrase
# ("not EKS", "excluding the EKS", "don't include EKS"), so "I don't know how
# much EKS costs" and "why is there no EKS cost" still scope to EKS. Bare
# "kubernetes" is not EKS: self-managed clusters on EC2 bill under other services.
#
# Wording-based detection can never be complete, so failure is made safe: when
# no scope is applied and the question names EKS or GameLift in any form, the
# account-wide report carries a fixed note saying its total is not that
# service's cost. Scoping and the note read the same normalized question.
_EKS_NAME = (
    r"(?:(?:amazon\s+)?elastic\s+container\s+service\s+for\s+kubernetes"
    r"|(?:amazon\s+)?elastic\s+kubernetes(?:\s+service)?|e[\s.\-]?k[\s.\-]?s(?:e?s)?)"
)
_GAMELIFT_NAME = r"(?:(?:amazon\s+)?game[\s\-]?lift)"
_SCOPED_SERVICE = rf"(?:{_EKS_NAME}|{_GAMELIFT_NAME})(?:'s|-[a-z]+)?"
_SCOPE_COST_WORDS = (
    r"(?:costs?|costing|spend|spending|spent|bills?|billing|billed|charges?|charged|expenses?|"
    r"expenditures?|fees?|pay|paying|paid|price|priced)"
)
# Words that make a question a cost question for scoping.
_SCOPE_COST_WORD_PATTERN = re.compile(rf"\b{_SCOPE_COST_WORDS}\b|\bhow\s+much\b", re.IGNORECASE)
# Up to six linking words, never crossing punctuation or a conjunction. Used to
# keep "total cost of my EKS clusters" from reading as an account total.
_SCOPE_FILLER = r"(?:(?!(?:and|or|but|plus|then|also)\b)[\w'-]+\s+){0,6}?"
_SCOPED_SERVICE_MENTION = re.compile(rf"\b(?:(?P<eks>{_EKS_NAME})|(?P<gamelift>{_GAMELIFT_NAME}))\b", re.IGNORECASE)
_ACCOUNT_SCOPE_PATTERN = re.compile(
    r"\b(?:all|every|other)\s+(?:of\s+)?(?:(?:my|our|the|aws|amazon)\s+){0,3}services?\b|\bby\s+service\b"
    r"|\b(?:top|most\s+expensive|biggest|largest)\s+(?:\d+\s+)?(?:aws\s+)?services?\b"
    r"|\bwhich\s+(?:aws\s+)?services?\b|\bservices?\s+(?:that\s+)?cost\s+the\s+most\b"
    r"|\b(?:whole|entire|full|overall|global|complete)\s+(?:aws\s+)?"
    r"(?:account|bills?|spend|spending|costs?|charges?|invoice)\b"
    r"|\baccount[-\s]wide\b|\baccount\s+total\b|\bacross\s+(?:the|my|our)\s+(?:aws\s+)?account\b"
    r"|\beverything(?:\s+else)?\b|\brest\s+of\s+(?:the|my|our)\s+(?:aws\s+)?(?:account|bill|spend)\b"
    # Share and comparison wording needs the account report: a scoped report
    # would show the service as 100% of a total that is only itself.
    r"|\b(?:percent(?:age)?|share|fraction|proportion|portion)\s+of\b|\bhow\s+much\s+of\s+(?:my|our|the)\b"
    r"|\b(?:vs\.?|versus|compared\s+(?:to|with)|relative\s+to)\s+(?:my|our|the)\s+(?:aws\s+)?total\b",
    re.IGNORECASE,
)
# "total cost" asks for the account total unless a scoped service is attached:
# "total cost of my EKS clusters" (lookahead) or "my EKS total cost" (checked
# against the text before the match).
_ACCOUNT_TOTAL_PATTERN = re.compile(
    rf"\btotal\s+(?:aws\s+)?(?:bills?|costs?|spend|spending|charges?|fees?)\b"
    rf"(?!\s+(?:of|for|on|from)\s+{_SCOPE_FILLER}{_SCOPED_SERVICE})",
    re.IGNORECASE,
)
_SERVICE_BEFORE_TOTAL = re.compile(
    rf"\b{_SCOPED_SERVICE}\s+(?:(?!(?:and|or|but|plus|then|also)\b)[\w'-]+\s+){{0,2}}$", re.IGNORECASE
)
# Other AWS services, as standalone words only ("prod-ec2" is a resource name,
# not EC2). Naming one in a cost question keeps the account report, which lists
# every service, instead of a scope that would drop it.
_OTHER_SERVICE_PATTERN = re.compile(
    r"(?<![\w-])(?:ec2|rds|aurora|s3|lambda|dynamodb|cloudfront|ecs|fargate|elb|alb|nlb|load\s+balancers?|"
    r"cloudwatch|bedrock|agentcore|sagemaker|ebs|efs|nat\s+gateways?|redshift|elasticache|route\s*53|"
    r"vpc|kms|inspector|guardduty|cloudtrail|cloudformation|data\s+transfer)(?![\w-])",
    re.IGNORECASE,
)
# A negation attached to the phrase that follows it: a negating word, an
# optional verb such as "include" or "show", then at most three articles or
# possessives, ending right where the phrase starts.
_ATTACHED_NEGATION = re.compile(
    r"\b(?P<word>not|no|never|without|exclud(?:e|es|ing)|except(?:\s+for)?|besides|minus|other\s+than|"
    r"outside(?:\s+of)?|apart\s+from|aside\s+from|leav(?:e|es|ing)\s+out|but|bar|"
    r"don'?t|do\s+not|skip|ignore)\s+"
    r"(?:(?:include|including|count|counting|show|showing|want|need|add|adding|list|listing)\s+)?"
    r"(?:(?:the|my|our|any|all|of|on|for|in|from|me|us)\s+){0,3}$",
    re.IGNORECASE,
)
# "no EKS cost" asks about a missing charge, so "no" there does not exclude EKS.
_COST_WORD_AFTER_SERVICE = re.compile(rf"^(?:'s)?\s+{_SCOPE_COST_WORDS}\b", re.IGNORECASE)
_DOTTED_ACRONYM = re.compile(r"\b(?:[A-Za-z]\.){2,}(?:[A-Za-z]\b\.?)?")
# Invisible characters that are not Unicode "format" (Cf) characters but are
# still default-ignorable: combining grapheme joiner, Hangul fillers, Khmer
# inherent vowels, Mongolian variation selectors and variation selectors.
_EXTRA_IGNORABLE = frozenset(
    [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0]
    + list(range(0x180B, 0x1810))
    + list(range(0xFE00, 0xFE10))
    + list(range(0xE0100, 0xE01F0))
)


def _normalize_question(query: str) -> str:
    """Return the question in the one form both scoping and the account-report note read.

    Applies NFKC (so full-width and compatibility letters become ASCII), drops
    zero-width and other default-ignorable characters, turns other control
    characters into spaces and every dash into "-", collapses dotted acronyms
    ("E.K.S." to "EKS") and collapses runs of whitespace.
    """
    text = unicodedata.normalize("NFKC", query)
    kept: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if category == "Cf" or ord(char) in _EXTRA_IGNORABLE:
            continue
        if category == "Cc":
            kept.append(" ")
        elif category == "Pd":
            # Every dash look-alike ("‐", "–", ...) reads as "-".
            kept.append("-")
        else:
            kept.append(char)
    text = _DOTTED_ACRONYM.sub(lambda match: match.group(0).replace(".", ""), "".join(kept))
    return re.sub(r"\s+", " ", text).strip()


def _is_negated(query: str, start: int) -> bool:
    """Return whether a negation is attached directly to the phrase starting at ``start``."""
    return _ATTACHED_NEGATION.search(query[:start]) is not None


def _is_negated_mention(query: str, mention: re.Match[str]) -> bool:
    """Return whether an EKS or GameLift mention is excluded by an attached negation."""
    negation = _ATTACHED_NEGATION.search(query[: mention.start()])
    if negation is None:
        return False
    if negation.group("word").casefold() == "no" and _COST_WORD_AFTER_SERVICE.match(query[mention.end() :]):
        return False
    return True


def _affirmative(pattern: re.Pattern[str], query: str) -> list[re.Match[str]]:
    return [match for match in pattern.finditer(query) if not _is_negated(query, match.start())]


def _asks_for_account_total(query: str) -> bool:
    if _affirmative(_ACCOUNT_SCOPE_PATTERN, query):
        return True
    return any(
        _SERVICE_BEFORE_TOTAL.search(query[: match.start()]) is None
        for match in _affirmative(_ACCOUNT_TOTAL_PATTERN, query)
    )


def _scoped_services_in(text: str) -> list[CostServiceScope]:
    scopes: list[CostServiceScope] = []
    for mention in _SCOPED_SERVICE_MENTION.finditer(text):
        scope = EKS_COST_SCOPE if mention.group("eks") else GAMELIFT_COST_SCOPE
        if scope not in scopes:
            scopes.append(scope)
    return scopes


# Detection is best effort. Wording and Unicode can always defeat a regex
# classifier, and no confusables table is attempted here. The safety net is
# the fixed account-report note: when no scope is applied, the account report
# says its total is not EKS or GameLift cost. A question that looks crafted to
# dodge detection (letters from more than one script, combining marks, or
# bidirectional controls) is never scoped and always gets that note.
_BIDI_CONTROLS = frozenset([0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)])
_CLAUSE_BREAK = re.compile(r"[,;.!?:]|\b(?:and|or|but|also|then|while|whereas|so)\b", re.IGNORECASE)
_SCOPED_SERVICE_LIST = re.compile(
    rf"\b{_SCOPED_SERVICE}(?:\s*(?:,\s*(?:and\s+)?(?:of\s+)?|&\s*|\band\s+(?:of\s+)?|\bor\s+|\bvs\.?\s+|"
    rf"\bversus\s+)\s*{_SCOPED_SERVICE})*\b",
    re.IGNORECASE,
)
_WORD = re.compile(r"[\w'-]+")
_COST_TOKEN = re.compile(rf"^{_SCOPE_COST_WORDS}$", re.IGNORECASE)
# A cost word counts as attached to a service when at most this many words sit
# between them in the same clause, and none of them is "than".
_MAX_ATTACHED_GAP = 6
_PLACEHOLDER = "zzscopedservicezz"


def _script_of(char: str) -> str:
    name = unicodedata.name(char, "")
    return name.split(" ", 1)[0] if name else ""


def _looks_evasive(query: str) -> bool:
    """Return whether the question mixes scripts or carries combining marks or bidi controls."""
    text = unicodedata.normalize("NFKC", query)
    scripts: set[str] = set()
    for char in text:
        code = ord(char)
        if code in _BIDI_CONTROLS:
            return True
        category = unicodedata.category(char)
        if category in ("Mn", "Me") and code not in _EXTRA_IGNORABLE:
            return True
        if char.isalpha():
            scripts.add(_script_of(char))
    return len(scripts) > 1


# A cost clause that starts with one of these is a refusal ("do not show my
# total bill"), so it does not need a scoped service. A bare "no" is left out:
# "no idea what EKS costs" is still a cost question about EKS.
_NEGATED_CLAUSE = re.compile(
    r"^\s*(?:please\s+)?(?:do\s+not|don'?t|not|never|without|exclud\w*|except|skip|ignore)\b", re.IGNORECASE
)
# A cost clause with no service of its own that refers back with a pronoun
# ("How much is it?") neither scopes nor blocks the scope.
_PRONOUN = re.compile(r"\b(?:it|they|them|those|these|that)\b", re.IGNORECASE)
_PLACEHOLDER_INDEX = re.compile(rf"{_PLACEHOLDER}(\d+)x")


# Nouns that turn a cost word into the name of a data source ("billing data",
# "cost details") rather than a cost the question asks for.
_SOURCE_NOUNS = frozenset(
    ["data", "details", "detail", "information", "info", "records", "record", "history", "sources", "source"]
)


def _is_source_cost_word(words: list[str], index: int) -> bool:
    return index + 1 < len(words) and words[index + 1] in _SOURCE_NOUNS


def _cost_positions(words: list[str]) -> list[int]:
    return [
        index
        for index, word in enumerate(words)
        if _COST_TOKEN.match(word) or (word == "much" and index > 0 and words[index - 1] == "how")
    ]


def _requested_cost_service_scope(query: str) -> CostServiceScope | None:
    """Return the service scope a cost question names, or ``None`` for account-wide.

    The question is split into clauses. Every affirmative clause with a cost
    word must resolve to EKS or GameLift with a cost word attached to the
    service (at most six words away and not across "than"). If any cost clause
    names something else ("API Gateway cost", "my AWS bill") or nothing at all,
    the question stays account-wide and the account report carries the note.
    """
    if _looks_evasive(query):
        return None
    text = _normalize_question(query)
    if _SCOPE_COST_WORD_PATTERN.search(text) is None:
        return None
    if _asks_for_account_total(text) or _affirmative(_OTHER_SERVICE_PATTERN, text):
        return None

    service_lists: list[tuple[list[CostServiceScope], bool]] = []

    def mark(service_list: re.Match[str]) -> str:
        mention = _SCOPED_SERVICE_MENTION.match(text, service_list.start())
        negated = mention is None or _is_negated_mention(text, mention)
        service_lists.append((_scoped_services_in(service_list.group(0)), negated))
        return f" {_PLACEHOLDER}{len(service_lists) - 1}x "

    marked = _SCOPED_SERVICE_LIST.sub(mark, text)
    scopes: list[CostServiceScope] = []
    for clause in _CLAUSE_BREAK.split(marked):
        words = [word.casefold() for word in _WORD.findall(clause)]
        costs = _cost_positions(words)
        if not costs or _NEGATED_CLAUSE.match(clause):
            continue
        attached: list[CostServiceScope] = []
        for index, word in enumerate(words):
            placeholder = _PLACEHOLDER_INDEX.fullmatch(word)
            if placeholder is None:
                continue
            listed, negated = service_lists[int(placeholder.group(1))]
            if negated:
                continue
            for cost in costs:
                low, high = sorted((index, cost))
                between = words[low + 1 : high]
                if len(between) <= _MAX_ATTACHED_GAP and "than" not in between:
                    attached.extend(listed)
                    break
        if attached:
            scopes.extend(scope for scope in attached if scope not in scopes)
        elif all(_is_source_cost_word(words, cost) for cost in costs):
            # "Use only billing data you can verify" or "Show billing details"
            # names a data source, not a cost to report, so it neither scopes
            # nor cancels a scope attached in another clause.
            continue
        elif not (_PRONOUN.search(clause) and _PLACEHOLDER not in clause):
            # A cost clause about something other than EKS or GameLift.
            return None
    return combine_cost_service_scopes(scopes)


# The note's trigger is deliberately wider than scoping: any EKS, GameLift,
# Kubernetes, k8s, cluster, game server or fleet wording, negated or not.
_NOTE_EKS_MENTION = re.compile(rf"\b(?:{_EKS_NAME}|kubernetes|k8s|clusters?)\b", re.IGNORECASE)
_NOTE_GAMELIFT_MENTION = re.compile(rf"\b(?:{_GAMELIFT_NAME}s?|game\s+servers?|fleets?)\b", re.IGNORECASE)


# For the note only, protected terms are also matched after separators are
# stripped, so "E/K/S", "E (K) S", "Game(Lift)", "Kuber/netes" or "clu ster"
# still get the note. Every character that is not a letter or digit counts as a
# separator: spaces, punctuation, brackets, quotes, symbols and emoji. This is
# deliberately loose: a false-positive note is harmless, a missing one is not.
# Scoping never reads these forms.
_NOTE_SEPARATORS = re.compile(r"[^0-9a-z]+")
_NOTE_TERMS_JOINED = (
    ("EKS", ("kubernetes", "k8s", "cluster", "elastickubernetes", "elasticcontainerserviceforkubernetes")),
    ("GameLift", ("gamelift", "gameserver", "fleet")),
)
# "eks" is short enough to sit inside ordinary words ("weeks"), so it is only
# matched as a standalone token: after non-space separators inside a word are
# removed ("e/k/s"), or after every separator becomes a space and runs of
# single characters are joined ("e (k) s").
_NOTE_EKS_TOKEN = re.compile(r"(?<![0-9a-z])eks(?:e?s)?(?![0-9a-z])")
_NOTE_SYMBOLS_INSIDE_WORD = re.compile(r"(?<=[0-9a-z])[^0-9a-z\s]+(?=[0-9a-z])")
_NOTE_SINGLE_CHARACTER_RUN = re.compile(r"(?<![0-9a-z])[0-9a-z](?:\s+[0-9a-z](?![0-9a-z]))+")


def _note_labels_from_joined_forms(text: str) -> list[str]:
    lowered = text.casefold()
    joined = _NOTE_SEPARATORS.sub("", lowered)
    symbols_removed = _NOTE_SYMBOLS_INSIDE_WORD.sub("", lowered)
    spaced = _NOTE_SINGLE_CHARACTER_RUN.sub(
        lambda match: re.sub(r"\s+", "", match.group(0)), _NOTE_SEPARATORS.sub(" ", lowered)
    )
    labels: list[str] = []
    for label, terms in _NOTE_TERMS_JOINED:
        if any(term in joined for term in terms):
            labels.append(label)
    if "EKS" not in labels and any(_NOTE_EKS_TOKEN.search(form) for form in (symbols_removed, spaced)):
        labels.insert(0, "EKS")
    return labels


def _note_label(query: str) -> str | None:
    """Return the service label the account-report note names, or ``None`` for no note."""
    text = _normalize_question(query)
    labels = [
        label
        for label, pattern in (("EKS", _NOTE_EKS_MENTION), ("GameLift", _NOTE_GAMELIFT_MENTION))
        if pattern.search(text)
    ]
    for label in _note_labels_from_joined_forms(text):
        if label not in labels:
            labels.append(label)
    labels.sort(key=("EKS", "GameLift").index)
    if labels:
        return " and ".join(labels)
    if _looks_evasive(query):
        return "EKS or GameLift"
    return None


def _label_unscoped_account_report(section: str, query: str, renderings: list[CapturedCostRendering]) -> str:
    """Prefix a fixed note when account-backed figures answer a question that mentions EKS or GameLift.

    Whether the section is account-backed comes from the capture's typed
    metadata, never from the rendered text: an account-wide report, or a
    selection reused from one, is account-backed. The note fires for any
    mention, negated or not, and for any question that looks crafted to dodge
    detection, because scope detection can miss a phrasing.
    """
    backed = [
        entry
        for entry in renderings
        if entry.account_backed and entry.rendering.strip() and entry.rendering.strip() in section
    ]
    if not backed:
        return section
    label = _note_label(query)
    if label is None:
        return section
    if all(entry.is_selection for entry in backed):
        note = (
            f"**Note:** This validated selection comes from a whole-AWS-account report, and its share is of the "
            f"account total, not of {label} cost alone. Ask about {label} cost on its own for a {label}-only total."
        )
    else:
        note = (
            f"**Note:** This validated report covers the whole AWS account. Its total is not {label} cost. "
            f"Ask about {label} cost on its own for a {label}-only total."
        )
    return f"{note}\n\n{section}"


def _is_cost_report_followup(query: str) -> bool:
    """Return whether a query references a cost report ID.

    The question is normalized first, and spaces or an underscore around the
    hyphen are tolerated, so a look-alike dash or an invisible character
    cannot make a follow-up read as a fresh question and re-enable fresh
    reports.
    """
    return _COST_REPORT_ID_PATTERN.search(_normalize_question(query)) is not None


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
        # The scope is detected from the question even on a report-ID follow-up,
        # so reuse in that turn is checked against it. A follow-up may only
        # reuse reports: a fresh report would use dates the model picks, not
        # the referenced report's period, and an unfiltered one could answer a
        # scoped question with the account total.
        cost_service_scope = _requested_cost_service_scope(query)
        fresh_reports_allowed = not cost_report_followup
        if cost_service_scope is not None:
            logger.info(f"Cost reports in this request are scoped to {cost_service_scope.label}")
        try:
            scope_token = set_cost_service_scope(cost_service_scope)
            fresh_token = set_fresh_cost_reports_allowed(fresh_reports_allowed)
            try:
                response: Any = agent(query)
            finally:
                reset_fresh_cost_reports_allowed(fresh_token)
                reset_cost_service_scope(scope_token)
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
                    _label_unscoped_account_report(authoritative_cost_response, query, cost_report_capture.renderings),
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
                # existing behavior and surface the error.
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
                    _label_unscoped_account_report(authoritative_cost_response, query, cost_report_capture.renderings),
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
