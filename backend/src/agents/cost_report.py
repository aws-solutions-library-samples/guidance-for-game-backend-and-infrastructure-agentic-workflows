"""Deterministic, auditable AWS Cost Explorer reports."""

from __future__ import annotations

# Standard library
import re
import threading
import time
import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable, Sequence, TypeVar, cast

# Third-party packages
import boto3
from cachetools import TTLCache
from pydantic import BaseModel, ConfigDict, Field, field_validator
from strands import tool

# Local modules
from agents.chart_directive import CHART_CONTRACT_VERSION, render_chart_fence
from agents.cost_report_scope import current_scope, current_scope_hash, is_trusted_scope
from agents.cost_service_aliases import resolve_service_selection
from agents.cost_snapshot_store import (
    CostSnapshotStore,
    CostSnapshotStoreError,
    SnapshotRecord,
    build_default_snapshot_store,
)
from config.settings import AWS_REGION, BOTO3_CLIENT_CONFIG, COST_SNAPSHOT_TTL_SECONDS
from utils.logger import logger

_CENT = Decimal("0.01")
_PERCENT_TENTH = Decimal("0.1")
_TOP_SERVICE_COUNT = 5
_SUPPORTED_METRICS = frozenset(
    {
        "AmortizedCost",
        "BlendedCost",
        "NetAmortizedCost",
        "NetUnblendedCost",
        "UnblendedCost",
    }
)


# Fixed registry of the canonical Cost Explorer SERVICE values a report may be
# scoped to, with the short label shown for each. A report or selection may name
# only these values in its scope, so a stored scope can never carry free text,
# control characters or markdown into the rendered report.
_SCOPE_SERVICE_LABELS: dict[str, str] = {
    "Amazon Elastic Container Service for Kubernetes": "EKS",
    "Amazon GameLift": "GameLift",
}

# Fixed sentences naming related spend a scoped report leaves out, keyed by the
# canonical service. EKS bills only the control plane under its own service.
_SCOPE_EXCLUSION_NOTES: dict[str, str] = {
    "Amazon Elastic Container Service for Kubernetes": (
        "EKS node compute (EC2 or Fargate), storage and load balancers bill under other services "
        "and are not included."
    ),
    "Amazon GameLift": (
        "GameLift FleetIQ game server groups run on EC2 instances that bill under EC2 and are not included."
    ),
}


_ScopeT = TypeVar("_ScopeT", bound=Sequence[str])

# A Cost Explorer monetary unit is a three-letter currency code. The unit is
# rendered into the report, so anything else is rejected before it can change
# the report's Markdown.
_CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def _validate_currency(value: str) -> str:
    if not _CURRENCY_CODE.fullmatch(value):
        raise ValueError("currency must be a three-letter currency code")
    return value


def _validate_scope_services(value: _ScopeT | None) -> _ScopeT | None:
    """Accept only ``None`` or a short, distinct list of registered service names."""
    if value is None:
        return None
    if not value or len(value) > len(_SCOPE_SERVICE_LABELS):
        raise ValueError("a service scope must name between one and all registered services")
    if len(set(value)) != len(value):
        raise ValueError("a service scope must not repeat a service")
    if any(service not in _SCOPE_SERVICE_LABELS for service in value):
        raise ValueError("a service scope may name only registered services")
    return value


class _ReportModel(BaseModel):
    """Base model for immutable camel-cased tool responses."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)


class CostReportPeriod(_ReportModel):
    start: str
    end_inclusive: str = Field(alias="endInclusive")
    end_exclusive: str = Field(alias="endExclusive")


class CostService(_ReportModel):
    rank: int
    service: str
    raw_amount: str = Field(alias="rawAmount")
    amount: str
    percentage: str


class CostReportValidation(_ReportModel):
    all_service_amounts_total: str = Field(alias="allServiceAmountsTotal")
    displayed_breakdown_total: str = Field(alias="displayedBreakdownTotal")
    all_service_percentages_total: str = Field(alias="allServicePercentagesTotal")
    total_matches: bool = Field(alias="totalMatches")
    rankings_match: bool = Field(alias="rankingsMatch")
    percentages_match: bool = Field(alias="percentagesMatch")


class CostReport(_ReportModel):
    schema_version: str = Field(alias="schemaVersion")
    report_id: str = Field(alias="reportId")
    source: str
    metric: str
    currency: str
    period: CostReportPeriod
    queried_at: str = Field(alias="queriedAt")
    estimated: bool
    total_raw: str = Field(alias="totalRaw")
    total: str
    top_services: list[CostService] = Field(alias="topServices")
    other_services_raw_total: str = Field(alias="otherServicesRawTotal")
    other_services_total: str = Field(alias="otherServicesTotal")
    validation: CostReportValidation
    # Canonical Cost Explorer SERVICE values the query was filtered to, or None
    # for an account-wide report. Omitted from the payload when None so the
    # account-wide report contract is unchanged.
    service_scope: tuple[str, ...] | None = Field(
        default=None,
        alias="serviceScope",
        exclude_if=lambda value: value is None,
    )

    @field_validator("service_scope")
    @classmethod
    def _check_service_scope(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return _validate_scope_services(value)

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, value: str) -> str:
        return _validate_currency(value)


class CostReportSelection(_ReportModel):
    schema_version: str = Field(alias="schemaVersion")
    report_id: str = Field(alias="reportId")
    source: str
    metric: str
    currency: str
    period: CostReportPeriod
    queried_at: str = Field(alias="queriedAt")
    estimated: bool
    services: list[str]
    raw_amount: str = Field(alias="rawAmount")
    amount: str
    percentage: str
    snapshot_reused: bool = Field(alias="snapshotReused")
    # Service scope of the source report; omitted when the report is account-wide.
    service_scope: tuple[str, ...] | None = Field(
        default=None,
        alias="serviceScope",
        exclude_if=lambda value: value is None,
    )

    @field_validator("service_scope")
    @classmethod
    def _check_service_scope(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return _validate_scope_services(value)

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, value: str) -> str:
        return _validate_currency(value)


@dataclass(frozen=True)
class RawServiceCost:
    """Raw API decimal strings and their exact aggregate for one service."""

    service: str
    source_amounts: tuple[str, ...]
    amount: Decimal


@dataclass(frozen=True)
class CostReportSnapshot:
    """Cached immutable report plus exact amounts used for follow-up calculations."""

    report: CostReport
    raw_services: tuple[RawServiceCost, ...]


class CostReportError(RuntimeError):
    """A safe, typed failure that never contains unverified financial output."""

    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    def as_payload(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "retryable": self.retryable,
            }
        }


class CostReportCache:
    """Thread-safe bounded cache for report snapshots."""

    def __init__(self, maxsize: int = 128, ttl_seconds: int = 1800) -> None:
        self._cache: TTLCache[str, CostReportSnapshot] = TTLCache(maxsize=maxsize, ttl=ttl_seconds)
        self._lock = threading.RLock()

    def put(self, snapshot: CostReportSnapshot) -> None:
        with self._lock:
            self._cache[snapshot.report.report_id] = snapshot

    def get(self, report_id: str) -> CostReportSnapshot | None:
        with self._lock:
            return cast(CostReportSnapshot | None, self._cache.get(report_id))

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


class _LegacyCacheSnapshotStore:
    """Adapt a process-local :class:`CostReportCache` to the snapshot store API.

    Preserves the historical local/test behavior for callers that pass an
    explicit ``cache=``: snapshots are keyed by report ID within a single
    process and scope is not enforced (the shared stores enforce scope). This
    keeps backwards compatibility without reintroducing cross-worker sharing on
    the in-process cache.
    """

    def __init__(self, cache: CostReportCache) -> None:
        self._cache = cache

    requires_trusted_scope = False

    def put(self, record: SnapshotRecord) -> None:
        self._cache.put(record.snapshot)

    def get(self, report_id: str, scope_hash: str) -> CostReportSnapshot | None:
        return self._cache.get(report_id)


@dataclass(frozen=True)
class CapturedCostRendering:
    """One deterministic rendering captured during a request.

    ``start`` and ``end_inclusive`` are the report period for a rendered report
    or selection, the requested dates for a typed report-creation error, and
    ``None`` for a typed report-reuse error.

    ``account_backed`` is True when the figures come from a whole-account report:
    an account-wide report, or a selection reused from one. ``is_selection``
    marks a selection. Callers read these fields to decide on the account-report
    note; they never infer it from the rendered text.
    """

    rendering: str
    start: str | None = None
    end_inclusive: str | None = None
    account_backed: bool = False
    is_selection: bool = False


@dataclass(frozen=True)
class CostReportCapture:
    """Request-scoped capture handle used to bypass model-generated financial prose.

    After :func:`finish_cost_report_capture`, ``renderings`` holds every
    rendering captured during the request, oldest first.
    """

    capture_id: str
    token: Token[str | None]
    renderings: list[CapturedCostRendering] = field(default_factory=list, compare=False, hash=False)


@dataclass(frozen=True)
class CostServiceScope:
    """The AWS services a cost question asked about.

    ``label`` is the short name shown to the user (for example ``EKS``) and
    ``services`` are the canonical Cost Explorer ``SERVICE`` dimension values
    the report query is filtered to.
    """

    label: str
    services: tuple[str, ...]

    def __post_init__(self) -> None:
        _validate_scope_services(self.services)


# Canonical Cost Explorer SERVICE values for the services this guidance scopes.
EKS_COST_SCOPE = CostServiceScope(label="EKS", services=("Amazon Elastic Container Service for Kubernetes",))
GAMELIFT_COST_SCOPE = CostServiceScope(label="GameLift", services=("Amazon GameLift",))

# Whether a fresh Cost Explorer report may be created in this request. A turn
# that names a report ID is a reuse turn: the orchestrator turns fresh reports
# off unless it also bound a code-owned service scope, so the model cannot answer
# a scoped follow-up with an unfiltered account report.
_fresh_reports_allowed: ContextVar[bool] = ContextVar("cost_report_fresh_reports_allowed", default=True)


def set_fresh_cost_reports_allowed(allowed: bool) -> Token[bool]:
    """Allow or refuse fresh Cost Explorer reports for the rest of this request."""
    return _fresh_reports_allowed.set(allowed)


def reset_fresh_cost_reports_allowed(token: Token[bool]) -> None:
    """Restore the previous setting using a token from :func:`set_fresh_cost_reports_allowed`."""
    _fresh_reports_allowed.reset(token)


# Request-scoped service scope, set by the orchestrator from the user's question
# and inherited by the nested cost tool call the same way the capture ID is.
_active_service_scope: ContextVar[CostServiceScope | None] = ContextVar("cost_report_service_scope", default=None)


def set_cost_service_scope(scope: CostServiceScope | None) -> Token[CostServiceScope | None]:
    """Publish the service scope for new cost reports in this request."""
    return _active_service_scope.set(scope)


def reset_cost_service_scope(token: Token[CostServiceScope | None]) -> None:
    """Restore the previous service scope using a token from :func:`set_cost_service_scope`."""
    _active_service_scope.reset(token)


def combine_cost_service_scopes(scopes: list[CostServiceScope]) -> CostServiceScope | None:
    """Merge scopes in order into one, or return ``None`` for an account-wide request."""
    if not scopes:
        return None
    services: list[str] = []
    for scope in scopes:
        services.extend(service for service in scope.services if service not in services)
    return CostServiceScope(label=" and ".join(scope.label for scope in scopes), services=tuple(services))


def _scope_note(services: Sequence[str]) -> str:
    """Return the rendered service-scope line for a scoped report or selection."""
    note = f"**Service scope:** {_scope_label(services)} only ({', '.join(services)}); other account spend is excluded."
    exclusions = [_SCOPE_EXCLUSION_NOTES[service] for service in services if service in _SCOPE_EXCLUSION_NOTES]
    return " ".join([note, *exclusions]) + "  "


def _scope_label(services: Sequence[str]) -> str:
    """Return the registry label for a validated service scope."""
    return " and ".join(_SCOPE_SERVICE_LABELS[service] for service in services)


_active_capture_id: ContextVar[str | None] = ContextVar("cost_report_capture_id", default=None)
_captured_responses: dict[str, list[CapturedCostRendering]] = {}
_capture_lock = threading.RLock()


def begin_cost_report_capture() -> CostReportCapture:
    """Start request-scoped capture of an authoritative cost rendering."""
    capture_id = uuid.uuid4().hex
    token = _active_capture_id.set(capture_id)
    with _capture_lock:
        _captured_responses.pop(capture_id, None)
    return CostReportCapture(capture_id=capture_id, token=token)


def finish_cost_report_capture(capture: CostReportCapture) -> str | None:
    """Finish a capture and return the last deterministic rendering, if any.

    Every captured rendering, with its report period, is also left on
    ``capture.renderings`` so a caller can choose one by period.
    """
    _active_capture_id.reset(capture.token)
    with _capture_lock:
        entries = _captured_responses.pop(capture.capture_id, [])
    capture.renderings[:] = entries
    return entries[-1].rendering if entries else None


def _capture_has_rendering() -> bool:
    """Return whether the active request capture already holds a rendering."""
    capture_id = _active_capture_id.get()
    if not capture_id:
        return False
    with _capture_lock:
        return bool(_captured_responses.get(capture_id))


def _capture_authoritative_response(
    response: str,
    start: str | None = None,
    end_inclusive: str | None = None,
    *,
    account_backed: bool = False,
    is_selection: bool = False,
) -> None:
    capture_id = _active_capture_id.get()
    if capture_id:
        entry = CapturedCostRendering(
            rendering=response,
            start=start,
            end_inclusive=end_inclusive,
            account_backed=account_backed,
            is_selection=is_selection,
        )
        with _capture_lock:
            _captured_responses.setdefault(capture_id, []).append(entry)


def _parse_period(start_date: str, end_date_inclusive: str) -> tuple[date, date, date]:
    try:
        start = date.fromisoformat(start_date)
        end_inclusive = date.fromisoformat(end_date_inclusive)
    except (TypeError, ValueError) as exc:
        raise CostReportError(
            "INVALID_DATE",
            "Cost report dates must use YYYY-MM-DD. Update the dates and try again.",
            retryable=False,
        ) from exc

    if start.isoformat() != start_date or end_inclusive.isoformat() != end_date_inclusive:
        raise CostReportError(
            "INVALID_DATE",
            "Cost report dates must use YYYY-MM-DD. Update the dates and try again.",
            retryable=False,
        )

    if end_inclusive < start:
        raise CostReportError(
            "INVALID_DATE_RANGE",
            "The cost report end date must be on or after the start date. Update the dates and try again.",
            retryable=False,
        )

    try:
        end_exclusive = end_inclusive + timedelta(days=1)
    except OverflowError as exc:
        raise CostReportError(
            "INVALID_DATE_RANGE",
            "The cost report end date cannot be converted to an exclusive API date.",
            retryable=False,
        ) from exc

    return start, end_inclusive, end_exclusive


def _decimal_from_api(value: Any) -> Decimal:
    if not isinstance(value, str) or not value.strip():
        raise CostReportError(
            "INVALID_COST_EXPLORER_RESPONSE",
            "Cost Explorer returned an invalid monetary amount. Retry the report.",
            retryable=True,
        )

    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise CostReportError(
            "INVALID_COST_EXPLORER_RESPONSE",
            "Cost Explorer returned an invalid monetary amount. Retry the report.",
            retryable=True,
        ) from exc

    if not amount.is_finite():
        raise CostReportError(
            "INVALID_COST_EXPLORER_RESPONSE",
            "Cost Explorer returned a non-finite monetary amount. Retry the report.",
            retryable=True,
        )
    return amount


def _plain_decimal(value: Decimal) -> str:
    if value == 0:
        value = abs(value)
    return format(value, "f")


def _display_decimal(value: Decimal, quantum: Decimal) -> str:
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)
    exponent = quantum.as_tuple().exponent
    assert isinstance(exponent, int)
    decimal_places = max(0, -exponent)
    return format(rounded, f".{decimal_places}f")


def _allocate_rounded_values(
    values: list[tuple[str, Decimal]],
    *,
    target: Decimal,
    quantum: Decimal,
) -> dict[str, Decimal]:
    """Round each value while reconciling their displayed sum to the target."""
    rounded = {key: value.quantize(quantum, rounding=ROUND_HALF_UP) for key, value in values}
    rounded_total = sum(rounded.values(), Decimal("0"))
    delta_steps = int((target - rounded_total) / quantum)
    if delta_steps == 0:
        return rounded

    errors = {key: value - rounded[key] for key, value in values}
    if delta_steps > 0:
        order = sorted(values, key=lambda item: (-errors[item[0]], item[0].casefold(), item[0]))
        adjustment = quantum
    else:
        order = sorted(values, key=lambda item: (errors[item[0]], item[0].casefold(), item[0]))
        adjustment = -quantum

    for index in range(abs(delta_steps)):
        key = order[index % len(order)][0]
        rounded[key] += adjustment
    return rounded


def _rank_services(raw_services: tuple[RawServiceCost, ...]) -> list[RawServiceCost]:
    return sorted(raw_services, key=lambda item: (-item.amount, item.service.casefold(), item.service))


def _build_report(
    raw_services: tuple[RawServiceCost, ...],
    *,
    report_id: str,
    metric: str,
    currency: str,
    start: date,
    end_inclusive: date,
    end_exclusive: date,
    queried_at: str,
    estimated: bool,
    service_scope: tuple[str, ...] | None = None,
) -> CostReport:
    ranked = _rank_services(raw_services)
    total_raw = sum((item.amount for item in ranked), Decimal("0"))
    total_display = total_raw.quantize(_CENT, rounding=ROUND_HALF_UP)
    displayed_amounts = _allocate_rounded_values(
        [(item.service, item.amount) for item in ranked],
        target=total_display,
        quantum=_CENT,
    )

    if total_raw == 0:
        raw_percentages = [(item.service, Decimal("0")) for item in ranked]
        percentage_target = Decimal("0.0")
    else:
        raw_percentages = [(item.service, item.amount * Decimal("100") / total_raw) for item in ranked]
        percentage_target = Decimal("100.0")
    displayed_percentages = _allocate_rounded_values(
        raw_percentages,
        target=percentage_target,
        quantum=_PERCENT_TENTH,
    )

    top_raw_services = ranked[:_TOP_SERVICE_COUNT]
    other_raw_services = ranked[_TOP_SERVICE_COUNT:]
    top_services = [
        CostService(
            rank=index,
            service=item.service,
            rawAmount=_plain_decimal(item.amount),
            amount=_display_decimal(displayed_amounts[item.service], _CENT),
            percentage=_display_decimal(displayed_percentages[item.service], _PERCENT_TENTH),
        )
        for index, item in enumerate(top_raw_services, start=1)
    ]
    other_raw_total = sum((item.amount for item in other_raw_services), Decimal("0"))
    other_display_total = sum((displayed_amounts[item.service] for item in other_raw_services), Decimal("0"))

    displayed_breakdown_total = sum((Decimal(item.amount) for item in top_services), Decimal("0"))
    displayed_breakdown_total += other_display_total
    all_percentages_total = sum(displayed_percentages.values(), Decimal("0"))
    expected_ranking = [item.service for item in ranked]
    actual_ranking = [item.service for item in top_raw_services] + [item.service for item in other_raw_services]

    validation = CostReportValidation(
        allServiceAmountsTotal=_display_decimal(total_raw, _CENT),
        displayedBreakdownTotal=_display_decimal(displayed_breakdown_total, _CENT),
        allServicePercentagesTotal=_display_decimal(all_percentages_total, _PERCENT_TENTH),
        totalMatches=displayed_breakdown_total == total_display,
        rankingsMatch=actual_ranking == expected_ranking,
        percentagesMatch=all_percentages_total == percentage_target,
    )
    if not (validation.total_matches and validation.rankings_match and validation.percentages_match):
        raise CostReportError(
            "COST_REPORT_VALIDATION_FAILED",
            "The Cost Explorer snapshot did not pass deterministic validation. Retry the report.",
            retryable=True,
        )

    return CostReport(
        schemaVersion="1.0",
        reportId=report_id,
        source="AWS Cost Explorer",
        metric=metric,
        currency=currency,
        period=CostReportPeriod(
            start=start.isoformat(),
            endInclusive=end_inclusive.isoformat(),
            endExclusive=end_exclusive.isoformat(),
        ),
        queriedAt=queried_at,
        estimated=estimated,
        totalRaw=_plain_decimal(total_raw),
        total=_display_decimal(total_display, _CENT),
        topServices=top_services,
        otherServicesRawTotal=_plain_decimal(other_raw_total),
        otherServicesTotal=_display_decimal(other_display_total, _CENT),
        validation=validation,
        serviceScope=tuple(service_scope) if service_scope else None,
    )


def _default_cost_explorer_client() -> Any:
    return boto3.client("ce", region_name=AWS_REGION, config=BOTO3_CLIENT_CONFIG)


def _default_queried_at() -> datetime:
    return datetime.now(timezone.utc)


class CostReportService:
    """Fetch, validate, cache, and reuse deterministic Cost Explorer snapshots."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] = _default_cost_explorer_client,
        store: CostSnapshotStore | None = None,
        cache: CostReportCache | None = None,
        now: Callable[[], datetime] = _default_queried_at,
        report_id_factory: Callable[[], str] | None = None,
        ttl_seconds: int = COST_SNAPSHOT_TTL_SECONDS,
    ) -> None:
        self._client_factory = client_factory
        # Resolution order: an explicit store wins; an explicit legacy cache is
        # adapted for backwards-compatible local/test behavior; otherwise the
        # configured shared store (DynamoDB in the cloud, in-memory locally).
        if store is not None:
            self._store: CostSnapshotStore = store
        elif cache is not None:
            self._store = _LegacyCacheSnapshotStore(cache)
        else:
            self._store = build_default_snapshot_store()
        self._requires_trusted_scope = bool(getattr(self._store, "requires_trusted_scope", False))
        self._now = now
        self._report_id_factory = report_id_factory or (lambda: f"cost-{uuid.uuid4().hex}")
        self._ttl_seconds = ttl_seconds

    def _ensure_trusted_scope(self) -> None:
        """Reject an untrusted scope when the store requires one.

        A shared/DynamoDB store must not persist or resolve a report under the
        unscoped, empty, or anonymous actor. Raising here fails closed before any
        store call. The raw scope values are never logged.
        """
        if self._requires_trusted_scope and not is_trusted_scope(current_scope()):
            raise CostReportError(
                "COST_REPORT_SCOPE_REQUIRED",
                "A trusted, authenticated session is required to create or reuse a cost report.",
                retryable=False,
            )

    def create_report(
        self,
        start_date: str,
        end_date_inclusive: str,
        metric: str = "UnblendedCost",
    ) -> CostReportSnapshot:
        started_at = time.perf_counter()
        if not _fresh_reports_allowed.get():
            raise CostReportError(
                "FRESH_COST_REPORT_NOT_ALLOWED",
                "This request reuses an existing cost report, so no new Cost Explorer report was created. "
                "Ask for a new report without a report ID.",
                retryable=False,
            )
        self._ensure_trusted_scope()
        start, end_inclusive, end_exclusive = _parse_period(start_date, end_date_inclusive)
        if metric not in _SUPPORTED_METRICS:
            raise CostReportError(
                "UNSUPPORTED_COST_METRIC",
                f"Unsupported monetary metric '{metric}'. Use one of: {', '.join(sorted(_SUPPORTED_METRICS))}.",
                retryable=False,
            )

        query = {
            "TimePeriod": {"Start": start.isoformat(), "End": end_exclusive.isoformat()},
            "Granularity": "MONTHLY",
            "Metrics": [metric],
            "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
        }
        service_scope = _active_service_scope.get()
        if service_scope is not None:
            # Filter in Cost Explorer so only the asked-about services' line
            # items can reach the report (issue #922).
            query["Filter"] = {"Dimensions": {"Key": "SERVICE", "Values": list(service_scope.services)}}
        source_amounts: dict[str, list[str]] = {}
        units: set[str] = set()
        estimated = False
        page_count = 0
        next_page_token: str | None = None
        seen_tokens: set[str] = set()

        try:
            client = self._client_factory()
            while True:
                request = dict(query)
                if next_page_token:
                    request["NextPageToken"] = next_page_token
                response = client.get_cost_and_usage(**request)
                page_count += 1

                results = response.get("ResultsByTime")
                if not isinstance(results, list):
                    raise CostReportError(
                        "INVALID_COST_EXPLORER_RESPONSE",
                        "Cost Explorer omitted the grouped time results. Retry the report.",
                        retryable=True,
                    )

                for result in results:
                    groups = result.get("Groups")
                    if not isinstance(groups, list):
                        raise CostReportError(
                            "INVALID_COST_EXPLORER_RESPONSE",
                            "Cost Explorer omitted grouped service costs. Retry the report.",
                            retryable=True,
                        )
                    estimated = estimated or result.get("Estimated") is True
                    for group in groups:
                        keys = group.get("Keys")
                        if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], str) or not keys[0]:
                            raise CostReportError(
                                "INVALID_COST_EXPLORER_RESPONSE",
                                "Cost Explorer returned a cost group without a service name. Retry the report.",
                                retryable=True,
                            )
                        metric_value = group.get("Metrics", {}).get(metric)
                        if not isinstance(metric_value, dict):
                            raise CostReportError(
                                "INVALID_COST_EXPLORER_RESPONSE",
                                "Cost Explorer omitted the requested metric for a service. Retry the report.",
                                retryable=True,
                            )
                        amount_string = metric_value.get("Amount")
                        _decimal_from_api(amount_string)
                        unit = metric_value.get("Unit")
                        if not isinstance(unit, str) or not _CURRENCY_CODE.fullmatch(unit):
                            raise CostReportError(
                                "INVALID_COST_EXPLORER_RESPONSE",
                                "Cost Explorer omitted or returned an invalid currency for a service amount. Retry the report.",
                                retryable=True,
                            )
                        if service_scope is not None and keys[0] not in service_scope.services:
                            # The query was filtered to the scope, so a group
                            # outside it means the response cannot be trusted.
                            raise CostReportError(
                                "INVALID_COST_EXPLORER_RESPONSE",
                                "Cost Explorer returned a service outside the requested scope. Retry the report.",
                                retryable=True,
                            )
                        source_amounts.setdefault(keys[0], []).append(amount_string)
                        units.add(unit)

                next_page_token = response.get("NextPageToken")
                if not next_page_token:
                    break
                if not isinstance(next_page_token, str) or next_page_token in seen_tokens:
                    raise CostReportError(
                        "INVALID_COST_EXPLORER_RESPONSE",
                        "Cost Explorer returned an invalid pagination token. Retry the report.",
                        retryable=True,
                    )
                seen_tokens.add(next_page_token)
        except CostReportError:
            raise
        except Exception as exc:
            logger.exception("Cost Explorer request failed while building a deterministic report")
            raise CostReportError(
                "COST_EXPLORER_REQUEST_FAILED",
                "AWS Cost Explorer could not produce a validated report. Retry the request.",
                retryable=True,
            ) from exc

        if not source_amounts and service_scope is not None:
            raise CostReportError(
                "NO_SCOPED_COST_DATA",
                f"No verified {service_scope.label} cost was found in AWS Cost Explorer for "
                f"{start.isoformat()} through {end_inclusive.isoformat()}.",
                retryable=False,
            )
        if not source_amounts:
            raise CostReportError(
                "NO_COST_DATA",
                "Cost Explorer returned no grouped service costs for this period. Adjust the dates and try again.",
                retryable=False,
            )
        if len(units) != 1:
            raise CostReportError(
                "MULTIPLE_CURRENCIES",
                "Cost Explorer returned multiple currencies or units. No financial report was produced; retry the request.",
                retryable=True,
            )

        raw_services = tuple(
            RawServiceCost(
                service=service,
                source_amounts=tuple(amounts),
                amount=sum((_decimal_from_api(amount) for amount in amounts), Decimal("0")),
            )
            for service, amounts in source_amounts.items()
        )
        queried_at_datetime = self._now().astimezone(timezone.utc)
        queried_at = queried_at_datetime.isoformat(timespec="seconds").replace("+00:00", "Z")
        report = _build_report(
            raw_services,
            report_id=self._report_id_factory(),
            metric=metric,
            currency=next(iter(units)),
            start=start,
            end_inclusive=end_inclusive,
            end_exclusive=end_exclusive,
            queried_at=queried_at,
            estimated=estimated,
            service_scope=service_scope.services if service_scope is not None else None,
        )
        snapshot = CostReportSnapshot(report=report, raw_services=raw_services)
        expires_at = int(queried_at_datetime.timestamp()) + self._ttl_seconds
        record = SnapshotRecord(
            report_id=report.report_id,
            scope_hash=current_scope_hash(),
            snapshot=snapshot,
            expires_at=expires_at,
        )
        try:
            self._store.put(record)
        except CostSnapshotStoreError as exc:
            # Fail closed: do not hand back a report ID that was not durably
            # stored, since a follow-up would fail nondeterministically.
            raise CostReportError(
                "COST_REPORT_STORE_UNAVAILABLE",
                "The cost report could not be saved for reuse. Retry the request.",
                retryable=True,
            ) from exc

        latency_ms = round((time.perf_counter() - started_at) * 1000)
        logger.info(
            "Cost report generated "
            f"report_id={report.report_id} start={start.isoformat()} end_inclusive={end_inclusive.isoformat()} "
            f"queried_at={queried_at} validation=passed pages={page_count} latency_ms={latency_ms}"
        )
        return snapshot

    def reuse_report(self, report_id: str, service_names: list[str] | None = None) -> CostReport | CostReportSelection:
        self._ensure_trusted_scope()
        try:
            snapshot = self._store.get(report_id, current_scope_hash())
        except CostSnapshotStoreError as exc:
            # A store read failure is indistinguishable to the user from an
            # unknown report; fail closed with the generic not-found response.
            raise CostReportError(
                "COST_REPORT_NOT_FOUND",
                "That cost report snapshot is unavailable or expired. Run a new cost report and try again.",
                retryable=True,
            ) from exc
        if snapshot is None:
            raise CostReportError(
                "COST_REPORT_NOT_FOUND",
                "That cost report snapshot is unavailable or expired. Run a new cost report and try again.",
                retryable=True,
            )
        # Under an active scope the stored report must have exactly that scope,
        # for a bare reuse and for a selection alike. An account-wide report
        # would overstate a bare reuse, and a selection from it would show a
        # share whose denominator reveals the account total; a narrower report
        # would silently drop part of the question.
        active_scope = _active_service_scope.get()
        stored_scope = snapshot.report.service_scope
        if active_scope is not None and (stored_scope is None or set(stored_scope) != set(active_scope.services)):
            raise _scope_mismatch(active_scope)
        if not service_names:
            logger.info(
                f"Cost report reused report_id={report_id} start={snapshot.report.period.start} "
                f"end_inclusive={snapshot.report.period.end_inclusive} "
                f"queried_at={snapshot.report.queried_at} validation=passed"
            )
            return snapshot.report

        by_name = {item.service: item for item in snapshot.raw_services}
        resolution = resolve_service_selection(service_names, by_name.keys())
        if resolution.missing:
            raise CostReportError(
                "SERVICE_NOT_IN_REPORT",
                "One or more requested services are not present in that report snapshot. Check the service names and retry.",
                retryable=False,
            )
        if active_scope is not None and not set(resolution.resolved).issubset(active_scope.services):
            raise _scope_mismatch(active_scope)
        selected: list[RawServiceCost] = [by_name[name] for name in resolution.resolved]

        selected_raw = sum((item.amount for item in selected), Decimal("0"))
        total_raw = Decimal(snapshot.report.total_raw)
        percentage = Decimal("0") if total_raw == 0 else selected_raw * Decimal("100") / total_raw
        logger.info(
            f"Cost report selection reused report_id={report_id} service_count={len(selected)} "
            f"start={snapshot.report.period.start} end_inclusive={snapshot.report.period.end_inclusive} "
            f"queried_at={snapshot.report.queried_at} validation=passed"
        )
        return CostReportSelection(
            schemaVersion="1.0",
            reportId=report_id,
            source=snapshot.report.source,
            metric=snapshot.report.metric,
            currency=snapshot.report.currency,
            period=snapshot.report.period,
            queriedAt=snapshot.report.queried_at,
            estimated=snapshot.report.estimated,
            services=[item.service for item in selected],
            rawAmount=_plain_decimal(selected_raw),
            amount=_display_decimal(selected_raw, _CENT),
            percentage=_display_decimal(percentage, _PERCENT_TENTH),
            snapshotReused=True,
            serviceScope=snapshot.report.service_scope,
        )


def _scope_mismatch(scope: CostServiceScope) -> CostReportError:
    return CostReportError(
        "SCOPE_MISMATCH",
        f"That report snapshot is not limited to {scope.label}, so it cannot answer a {scope.label} cost "
        f"question. Ask for {scope.label} cost without a report ID, or name only {scope.label} services.",
        retryable=False,
    )


# Characters that can change the structure of the rendered Markdown. Service
# names come from Cost Explorer or a stored snapshot, so they are escaped before
# they reach a table cell or a list.
_MARKDOWN_SPECIAL = frozenset("\\`*_{}[]<>()#+!|~")


def _markdown_text(value: str) -> str:
    """Return ``value`` as inert single-line Markdown text."""
    escaped: list[str] = []
    for char in value:
        if char in "\r\n\t" or not char.isprintable():
            escaped.append(" ")
        elif char in _MARKDOWN_SPECIAL:
            escaped.append("\\" + char)
        else:
            escaped.append(char)
    return "".join(escaped)


def _cost_report_chart_fence(report: CostReport) -> str:
    """Build a deterministic ```chart fence for a validated cost report.

    The chart is produced directly from the same validated, displayed amounts
    that appear in the markdown table — the model never sees or reconstructs
    these numbers — so the visual is exactly consistent with the authoritative
    figures (issue #255). Returns "" if no chartable data or if the spec fails
    the shared contract (fail-closed).
    """
    labels = [service.service for service in report.top_services]
    values = [float(service.amount) for service in report.top_services]
    if Decimal(report.other_services_total) != 0:
        labels.append("Other services")
        values.append(float(report.other_services_total))
    if not labels:
        return ""

    leader = report.top_services[0] if report.top_services else None
    summary = (
        f"{leader.service} leads at {report.currency} {leader.amount} ({leader.percentage}% of total)."
        if leader
        else f"Total {report.currency} {report.total}."
    )
    spec = {
        "type": "bar",
        "version": CHART_CONTRACT_VERSION,
        "title": f"Top services by {report.metric} ({report.currency})",
        "summary": summary[:280],
        "unit": report.currency,
        "x": {"label": "Service", "values": labels},
        "y": {"label": report.currency},
        "series": [{"name": report.metric, "values": values}],
    }
    return render_chart_fence(spec)


def render_cost_report(report: CostReport) -> str:
    """Render the immutable user-facing financial section."""
    total_label = f"{_scope_label(report.service_scope)} total" if report.service_scope else "Total"
    share_label = f"Share of {total_label}" if report.service_scope else "Share"
    lines = [
        "## Validated AWS Cost Explorer Report",
        "",
        f"**Report ID:** `{report.report_id}`  ",
        f"**Source:** {report.source}  ",
        f"**Metric:** {report.metric}  ",
    ]
    if report.service_scope:
        lines.append(_scope_note(report.service_scope))
    lines += [
        f"**Period:** {report.period.start} through {report.period.end_inclusive} "
        f"(API end: {report.period.end_exclusive}, exclusive)  ",
        f"**Queried at:** {report.queried_at}  ",
        f"**Estimated:** {'Yes' if report.estimated else 'No'}",
        "",
        f"| Rank | Service | Amount | {share_label} |",
        "| ---: | --- | ---: | ---: |",
    ]
    lines.extend(
        f"| {service.rank} | {_markdown_text(service.service)} | {report.currency} {service.amount} "
        f"| {service.percentage}% |"
        for service in report.top_services
    )
    lines.append("")
    # A scoped report lists every in-scope service, so an empty "other" bucket
    # would only add a misleading zero line.
    if not report.service_scope or Decimal(report.other_services_total) != 0:
        lines.append(f"**Other services:** {report.currency} {report.other_services_total}  ")
    lines.extend(
        [
            f"**{total_label}:** {report.currency} {report.total}  ",
            "**Validation:** Passed; the displayed breakdown reconciles to the total and rankings and shares "
            "were calculated from the same raw snapshot.",
        ]
    )
    if report.estimated:
        lines.extend(
            [
                "",
                "*Cost Explorer marked this snapshot as estimated. It is internally consistent at the query "
                "timestamp, but AWS may revise open-period billing data.*",
            ]
        )
    chart_fence = _cost_report_chart_fence(report)
    if chart_fence:
        lines.extend(["", chart_fence])
    return "\n".join(lines)


def render_cost_report_selection(selection: CostReportSelection) -> str:
    """Render a deterministic follow-up calculation from a cached snapshot."""
    service_list = ", ".join(_markdown_text(service) for service in selection.services)
    share_label = (
        f"Combined share of {_scope_label(selection.service_scope)} total"
        if selection.service_scope
        else "Combined share"
    )
    lines = [
        "## Validated Cost Report Snapshot Calculation",
        "",
        f"**Report ID:** `{selection.report_id}`  ",
        f"**Source:** {selection.source}  ",
        f"**Period:** {selection.period.start} through {selection.period.end_inclusive}  ",
        f"**Queried at:** {selection.queried_at}  ",
        *([_scope_note(selection.service_scope)] if selection.service_scope else []),
        f"**Selected services:** {service_list}  ",
        f"**Combined amount:** {selection.currency} {selection.amount}  ",
        f"**{share_label}:** {selection.percentage}%  ",
        "**Snapshot reused:** Yes; no new Cost Explorer query was made.",
    ]
    if selection.estimated:
        lines.extend(
            [
                "",
                "*Cost Explorer marked the source snapshot as estimated. AWS may revise open-period billing data.*",
            ]
        )
    return "\n".join(lines)


def _render_error(error: CostReportError) -> str:
    retry_guidance = " Please retry." if error.retryable else ""
    return (
        f"## Cost Report Unavailable\n\n{error.message}{retry_guidance}\n\nNo unverified financial report was produced."
    )


_cost_report_service = CostReportService()


def create_cost_report_tool_bundle(
    service: CostReportService | None = None,
) -> tuple[list[Any], Callable[[str], str]]:
    """Create request-local tools and a finalizer that discards generated financial prose."""
    report_service = service or _cost_report_service
    authoritative_response: list[str] = []

    def record(
        response: str,
        start: str | None = None,
        end_inclusive: str | None = None,
        *,
        account_backed: bool = False,
        is_selection: bool = False,
    ) -> None:
        authoritative_response[:] = [response]
        _capture_authoritative_response(
            response, start, end_inclusive, account_backed=account_backed, is_selection=is_selection
        )

    @tool
    def get_cost_report(
        start_date: str,
        end_date_inclusive: str,
        metric: str = "UnblendedCost",
    ) -> dict[str, Any]:
        """Create a validated service cost report for an inclusive YYYY-MM-DD date range.

        Use this tool for actual cost totals, service rankings, and percentages. The tool performs all
        financial arithmetic. Return validatedFinancialSection exactly and do not calculate other values.
        """
        try:
            snapshot = report_service.create_report(start_date, end_date_inclusive, metric)
            rendered = render_cost_report(snapshot.report)
            record(
                rendered,
                snapshot.report.period.start,
                snapshot.report.period.end_inclusive,
                account_backed=snapshot.report.service_scope is None,
            )
            return {
                "report": snapshot.report.model_dump(by_alias=True, mode="json"),
                "validatedFinancialSection": rendered,
            }
        except CostReportError as error:
            # A refused fresh report must not replace a rendering this request
            # already produced, such as a successful reuse.
            # The orchestrator builds a new tool bundle for every cost-specialist
            # call, so check the request-level capture as well as this bundle.
            already_rendered = bool(authoritative_response) or _capture_has_rendering()
            if error.code != "FRESH_COST_REPORT_NOT_ALLOWED" or not already_rendered:
                record(_render_error(error), start_date, end_date_inclusive)
            return error.as_payload()

    @tool
    def reuse_cost_report(report_id: str, service_names: list[str] | None = None) -> dict[str, Any]:
        """Reuse a cached report ID, optionally calculating a combined share for named services.

        This tool never issues a new Cost Explorer query. Return validatedFinancialSection exactly and do not
        perform arithmetic in generated prose.
        """
        try:
            result = report_service.reuse_report(report_id, service_names)
            if isinstance(result, CostReport):
                rendered = render_cost_report(result)
                payload_key = "report"
            else:
                rendered = render_cost_report_selection(result)
                payload_key = "selection"
            record(
                rendered,
                result.period.start,
                result.period.end_inclusive,
                account_backed=result.service_scope is None,
                is_selection=isinstance(result, CostReportSelection),
            )
            return {
                payload_key: result.model_dump(by_alias=True, mode="json"),
                "validatedFinancialSection": rendered,
            }
        except CostReportError as error:
            rendered = _render_error(error)
            record(rendered)
            return error.as_payload()

    def finalize_response(model_response: str) -> str:
        return authoritative_response[-1] if authoritative_response else model_response

    return [get_cost_report, reuse_cost_report], finalize_response
