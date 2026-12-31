"""Unit tests for deterministic Cost Explorer reports."""

# Standard library
import contextvars
import json
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

# Third-party packages
import pytest

# Local modules
from agents.cost_report import (
    EKS_COST_SCOPE,
    GAMELIFT_COST_SCOPE,
    CostReport,
    CostReportCache,
    CostReportError,
    CostReportSelection,
    CostReportService,
    begin_cost_report_capture,
    combine_cost_service_scopes,
    create_cost_report_tool_bundle,
    finish_cost_report_capture,
    render_cost_report,
    render_cost_report_selection,
    reset_cost_service_scope,
    reset_fresh_cost_reports_allowed,
    set_cost_service_scope,
    set_fresh_cost_reports_allowed,
)
from agents.cost_snapshot_serialization import (
    ATTR_SCHEMA_VERSION,
    ATTR_SNAPSHOT,
    SNAPSHOT_SCHEMA_VERSION,
    SnapshotSerializationError,
    record_from_item,
    record_to_item,
    snapshot_from_json,
    snapshot_to_json,
)
from agents.cost_snapshot_store import SnapshotRecord
from agents.orchestrator import _requested_cost_service_scope
from agents.orchestrator import run_orchestrator as _real_run_orchestrator

pytestmark = pytest.mark.unit

_FIXED_NOW = datetime(2026, 5, 16, 12, 0, tzinfo=timezone.utc)


def _group(service: str, amount: str, unit: str = "USD", metric: str = "UnblendedCost") -> dict:
    return {
        "Keys": [service],
        "Metrics": {metric: {"Amount": amount, "Unit": unit}},
    }


def _page(groups: list[dict], *, estimated: bool = False, next_token: str | None = None) -> dict:
    page = {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": "2026-05-01", "End": "2026-05-16"},
                "Estimated": estimated,
                "Groups": groups,
            }
        ]
    }
    if next_token:
        page["NextPageToken"] = next_token
    return page


def _service(client: MagicMock, report_id: str = "cost-fixture-250") -> CostReportService:
    return CostReportService(
        client_factory=lambda: client,
        cache=CostReportCache(maxsize=8, ttl_seconds=300),
        now=lambda: _FIXED_NOW,
        report_id_factory=lambda: report_id,
    )


def _fictional_groups() -> list[dict]:
    return [
        _group("Amazon EKS", "80.00"),
        _group("Amazon Bedrock AgentCore", "65.00"),
        _group("Amazon Inspector", "35.00"),
        _group("Amazon GameLift", "25.00"),
        _group("Amazon Elastic Load Balancing", "15.00"),
        _group("Amazon CloudWatch", "10.00"),
        _group("AWS Key Management Service", "8.00"),
        _group("Amazon S3", "7.00"),
        _group("AWS Lambda", "5.00"),
    ]


class TestCostReportContract:
    def test_fictional_250_report_reconciles_and_reuses_snapshot(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups(), estimated=True)
        service = _service(client)

        snapshot = service.create_report("2026-05-01", "2026-05-15")
        report = snapshot.report

        client.get_cost_and_usage.assert_called_once_with(
            TimePeriod={"Start": "2026-05-01", "End": "2026-05-16"},
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
            GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
        )
        assert report.model_dump(by_alias=True, mode="json") == {
            "schemaVersion": "1.0",
            "reportId": "cost-fixture-250",
            "source": "AWS Cost Explorer",
            "metric": "UnblendedCost",
            "currency": "USD",
            "period": {
                "start": "2026-05-01",
                "endInclusive": "2026-05-15",
                "endExclusive": "2026-05-16",
            },
            "queriedAt": "2026-05-16T12:00:00Z",
            "estimated": True,
            "totalRaw": "250.00",
            "total": "250.00",
            "topServices": [
                {
                    "rank": 1,
                    "service": "Amazon EKS",
                    "rawAmount": "80.00",
                    "amount": "80.00",
                    "percentage": "32.0",
                },
                {
                    "rank": 2,
                    "service": "Amazon Bedrock AgentCore",
                    "rawAmount": "65.00",
                    "amount": "65.00",
                    "percentage": "26.0",
                },
                {
                    "rank": 3,
                    "service": "Amazon Inspector",
                    "rawAmount": "35.00",
                    "amount": "35.00",
                    "percentage": "14.0",
                },
                {
                    "rank": 4,
                    "service": "Amazon GameLift",
                    "rawAmount": "25.00",
                    "amount": "25.00",
                    "percentage": "10.0",
                },
                {
                    "rank": 5,
                    "service": "Amazon Elastic Load Balancing",
                    "rawAmount": "15.00",
                    "amount": "15.00",
                    "percentage": "6.0",
                },
            ],
            "otherServicesRawTotal": "30.00",
            "otherServicesTotal": "30.00",
            "validation": {
                "allServiceAmountsTotal": "250.00",
                "displayedBreakdownTotal": "250.00",
                "allServicePercentagesTotal": "100.0",
                "totalMatches": True,
                "rankingsMatch": True,
                "percentagesMatch": True,
            },
        }

        selection = service.reuse_report(
            report.report_id,
            ["Amazon EKS", "Amazon Bedrock AgentCore"],
        )
        assert selection.raw_amount == "145.00"
        assert selection.amount == "145.00"
        assert selection.percentage == "58.0"
        assert selection.snapshot_reused is True
        client.get_cost_and_usage.assert_called_once()

    def test_pagination_is_one_logical_query_and_aggregates_duplicate_services(self):
        client = MagicMock()
        client.get_cost_and_usage.side_effect = [
            _page([_group("Amazon EKS", "50.00")], next_token="page-2"),
            _page(
                [
                    _group("Amazon EKS", "30.00"),
                    _group("Amazon Bedrock AgentCore", "65.00"),
                ],
                estimated=True,
            ),
        ]
        service = _service(client, report_id="cost-paginated")

        report = service.create_report("2026-05-01", "2026-05-15").report

        assert report.total == "145.00"
        assert report.estimated is True
        assert [(item.service, item.raw_amount) for item in report.top_services] == [
            ("Amazon EKS", "80.00"),
            ("Amazon Bedrock AgentCore", "65.00"),
        ]
        assert client.get_cost_and_usage.call_count == 2
        first_request = client.get_cost_and_usage.call_args_list[0].kwargs
        second_request = client.get_cost_and_usage.call_args_list[1].kwargs
        assert second_request == {**first_request, "NextPageToken": "page-2"}

    def test_raw_ranking_ties_are_broken_by_service_name(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [
                _group("Zulu Service", "1.00"),
                _group("alpha service", "1.00"),
                _group("Alpha Service", "1.00"),
            ]
        )

        report = _service(client).create_report("2026-05-01", "2026-05-15").report

        assert [item.service for item in report.top_services] == [
            "Alpha Service",
            "alpha service",
            "Zulu Service",
        ]

    def test_fractional_cents_are_reconciled_after_display_rounding(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [
                _group("A Service", "0.005"),
                _group("B Service", "0.005"),
            ]
        )

        report = _service(client).create_report("2026-05-01", "2026-05-15").report

        assert report.total_raw == "0.010"
        assert report.total == "0.01"
        assert [(item.service, item.amount) for item in report.top_services] == [
            ("A Service", "0.00"),
            ("B Service", "0.01"),
        ]
        assert sum((Decimal(item.amount) for item in report.top_services), Decimal("0")) == Decimal(report.total)
        assert report.validation.total_matches is True

    def test_zero_cost_services_and_negative_credits_use_raw_total(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [
                _group("Positive Service", "10.00"),
                _group("Zero Service", "0.00"),
                _group("Credit Adjustment", "-2.00"),
            ]
        )

        report = _service(client).create_report("2026-05-01", "2026-05-15").report

        assert report.total == "8.00"
        assert [(item.service, item.amount, item.percentage) for item in report.top_services] == [
            ("Positive Service", "10.00", "125.0"),
            ("Zero Service", "0.00", "0.0"),
            ("Credit Adjustment", "-2.00", "-25.0"),
        ]
        assert report.validation.all_service_percentages_total == "100.0"


class TestCostReportFailures:
    @pytest.mark.parametrize(
        ("start", "end", "code"),
        [
            ("not-a-date", "2026-05-15", "INVALID_DATE"),
            ("20260501", "2026-05-15", "INVALID_DATE"),
            ("2026-05-16", "2026-05-15", "INVALID_DATE_RANGE"),
        ],
    )
    def test_invalid_dates_fail_without_query(self, start: str, end: str, code: str):
        client = MagicMock()
        service = _service(client)

        with pytest.raises(CostReportError, match="date") as raised:
            service.create_report(start, end)

        assert raised.value.code == code
        assert raised.value.retryable is False
        client.get_cost_and_usage.assert_not_called()

    def test_missing_service_name_fails_closed(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [{"Keys": [], "Metrics": {"UnblendedCost": {"Amount": "1.00", "Unit": "USD"}}}]
        )

        with pytest.raises(CostReportError) as raised:
            _service(client).create_report("2026-05-01", "2026-05-15")

        assert raised.value.code == "INVALID_COST_EXPLORER_RESPONSE"
        assert raised.value.retryable is True

    def test_multiple_currencies_fail_closed(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [
                _group("USD Service", "1.00", "USD"),
                _group("EUR Service", "1.00", "EUR"),
            ]
        )

        with pytest.raises(CostReportError) as raised:
            _service(client).create_report("2026-05-01", "2026-05-15")

        assert raised.value.code == "MULTIPLE_CURRENCIES"
        assert raised.value.retryable is True

    def test_cost_explorer_api_errors_are_safe_and_retryable(self):
        client = MagicMock()
        client.get_cost_and_usage.side_effect = RuntimeError("secret-bearing upstream detail")

        with pytest.raises(CostReportError) as raised:
            _service(client).create_report("2026-05-01", "2026-05-15")

        assert raised.value.code == "COST_EXPLORER_REQUEST_FAILED"
        assert raised.value.retryable is True
        assert "secret-bearing" not in raised.value.message

    def test_expired_or_unknown_snapshot_does_not_issue_query(self):
        client = MagicMock()
        service = _service(client)

        with pytest.raises(CostReportError) as raised:
            service.reuse_report("missing-report", ["Amazon EKS"])

        assert raised.value.code == "COST_REPORT_NOT_FOUND"
        client.get_cost_and_usage.assert_not_called()


class TestCostReportRenderingPath:
    def test_tool_bundle_returns_typed_data_and_overrides_generated_prose(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups(), estimated=True)
        tools, finalize_response = create_cost_report_tool_bundle(_service(client))

        payload = tools[0]("2026-05-01", "2026-05-15")
        validated_section = payload["validatedFinancialSection"]

        assert payload["report"]["total"] == "250.00"
        assert "USD 250.00" in validated_section
        assert "marked this snapshot as estimated" in validated_section
        assert finalize_response("The model independently changed the total to USD 999.00.") == validated_section
        assert "999.00" not in finalize_response("USD 999.00")

    def test_orchestrator_capture_receives_tool_rendering(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        tools, _ = create_cost_report_tool_bundle(_service(client))
        capture = begin_cost_report_capture()

        payload = tools[0]("2026-05-01", "2026-05-15")
        captured = finish_cost_report_capture(capture)

        assert captured == payload["validatedFinancialSection"]
        assert "USD 250.00" in captured

    def test_validation_error_tool_response_contains_no_financial_section(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [
                _group("USD Service", "1.00", "USD"),
                _group("EUR Service", "1.00", "EUR"),
            ]
        )
        tools, finalize_response = create_cost_report_tool_bundle(_service(client))

        payload = tools[0]("2026-05-01", "2026-05-15")
        rendered = finalize_response("Model-generated fallback with USD 2.00")

        assert payload == {
            "error": {
                "code": "MULTIPLE_CURRENCIES",
                "message": (
                    "Cost Explorer returned multiple currencies or units. "
                    "No financial report was produced; retry the request."
                ),
                "retryable": True,
            }
        }
        assert "No unverified financial report was produced." in rendered
        assert "USD 2.00" not in rendered


_EKS_SERVICE = "Amazon Elastic Container Service for Kubernetes"


class TestCostReportServiceScope:
    """A service-scoped cost question never shows the account total (issue #922)."""

    def _create(self, client: MagicMock, scope):
        token = set_cost_service_scope(scope)
        try:
            tools, _ = create_cost_report_tool_bundle(_service(client))
            return tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_cost_service_scope(token)

    def test_eks_scope_filters_the_query_and_labels_the_report(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "12.34")])

        payload = self._create(client, EKS_COST_SCOPE)

        client.get_cost_and_usage.assert_called_once_with(
            TimePeriod={"Start": "2026-05-01", "End": "2026-05-16"},
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
            GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
            Filter={"Dimensions": {"Key": "SERVICE", "Values": [_EKS_SERVICE]}},
        )
        assert payload["report"]["serviceScope"] == [_EKS_SERVICE]
        assert payload["report"]["total"] == "12.34"
        section = payload["validatedFinancialSection"]
        assert "**Service scope:** EKS only" in section
        assert (
            "EKS node compute (EC2 or Fargate), storage and load balancers bill under other services "
            "and are not included." in section
        )
        assert "| Rank | Service | Amount | Share of EKS total |" in section
        assert "**EKS total:** USD 12.34" in section
        assert "**Total:**" not in section
        assert "Other services" not in section

    @pytest.mark.parametrize(("scope", "label"), [(EKS_COST_SCOPE, "EKS"), (GAMELIFT_COST_SCOPE, "GameLift")])
    def test_zero_scoped_line_items_say_no_verified_cost_and_show_no_total(self, scope, label):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([])

        payload = self._create(client, scope)

        assert payload["error"]["code"] == "NO_SCOPED_COST_DATA"
        assert payload["error"]["message"] == (
            f"No verified {label} cost was found in AWS Cost Explorer for 2026-05-01 through 2026-05-15."
        )
        assert "validatedFinancialSection" not in payload
        request = client.get_cost_and_usage.call_args.kwargs
        assert request["Filter"] == {"Dimensions": {"Key": "SERVICE", "Values": list(scope.services)}}

    def test_gamelift_scope_filters_the_query(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group("Amazon GameLift", "25.00")])

        payload = self._create(client, GAMELIFT_COST_SCOPE)

        request = client.get_cost_and_usage.call_args.kwargs
        assert request["Filter"] == {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon GameLift"]}}
        section = payload["validatedFinancialSection"]
        assert "**GameLift total:** USD 25.00" in section
        assert "**Service scope:** GameLift only" in section
        assert "node compute" not in section
        assert "GameLift FleetIQ game server groups run on EC2 instances" in section

    def test_account_wide_report_is_unchanged(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        payload = self._create(client, None)

        assert "Filter" not in client.get_cost_and_usage.call_args.kwargs
        assert "serviceScope" not in payload["report"]
        section = payload["validatedFinancialSection"]
        assert "Service scope" not in section
        assert "| Rank | Service | Amount | Share |" in section
        assert "**Other services:** USD 30.00" in section
        assert "**Total:** USD 250.00" in section

    def test_scoped_report_round_trips_through_its_payload(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "1.00")])

        payload = self._create(client, EKS_COST_SCOPE)
        restored = CostReport.model_validate(payload["report"])

        assert restored.service_scope == (_EKS_SERVICE,)
        assert render_cost_report(restored) == payload["validatedFinancialSection"]

    def test_scoped_selection_carries_the_scope_note(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "4.00")])
        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-scoped-sel"))
            tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_cost_service_scope(token)

        payload = tools[1]("cost-scoped-sel", [_EKS_SERVICE])

        assert payload["selection"]["serviceScope"] == [_EKS_SERVICE]
        section = payload["validatedFinancialSection"]
        assert "**Service scope:** EKS only" in section
        assert "**Combined share of EKS total:** 100.0%" in section

    def test_account_selection_has_no_scope_note(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-account-sel"))
        tools[0]("2026-05-01", "2026-05-15")

        payload = tools[1]("cost-account-sel", ["Amazon EKS"])

        assert "serviceScope" not in payload["selection"]
        section = payload["validatedFinancialSection"]
        assert "Service scope" not in section
        assert "**Combined share:** 32.0%" in section

    def _scoped_snapshot(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "12.34")])
        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            return _service(client, report_id="cost-scoped-ddb").create_report("2026-05-01", "2026-05-15")
        finally:
            reset_cost_service_scope(token)

    def test_scoped_snapshot_round_trips_through_json_and_the_dynamodb_item(self):
        snapshot = self._scoped_snapshot()

        restored = snapshot_from_json(snapshot_to_json(snapshot))
        assert restored.report == snapshot.report
        assert restored.report.service_scope == (_EKS_SERVICE,)

        record = SnapshotRecord("cost-scoped-ddb", "scope-hash", snapshot, 1_700_000_000)
        restored_record = record_from_item(record_to_item(record))
        assert restored_record is not None
        assert restored_record.snapshot.report == snapshot.report
        assert render_cost_report(restored_record.snapshot.report) == render_cost_report(snapshot.report)

    @pytest.mark.parametrize(
        "bad_scope",
        [
            [],
            [""],
            ["   "],
            [1],
            [_EKS_SERVICE, _EKS_SERVICE],
            ["Amazon GameLift"],
            [_EKS_SERVICE, "\n\n**Total:** USD 999"],
            [_EKS_SERVICE + "\u0007"],
            ["Amazon Elastic Compute Cloud - Compute"],
            [_EKS_SERVICE, "Amazon GameLift", "Amazon GameLift"],
            None,
        ],
    )
    def test_tampered_stored_scope_is_rejected(self, bad_scope):
        payload = json.loads(snapshot_to_json(self._scoped_snapshot()))
        payload["report"]["serviceScope"] = bad_scope

        with pytest.raises(SnapshotSerializationError):
            snapshot_from_json(json.dumps(payload))

    def test_stored_scope_kind_must_match_the_report(self):
        payload = json.loads(snapshot_to_json(self._scoped_snapshot()))
        assert payload["scopeKind"] == "services"

        for kind in ("account", None, "everything"):
            tampered = (
                dict(payload, scopeKind=kind)
                if kind is not None
                else {key: value for key, value in payload.items() if key != "scopeKind"}
            )
            with pytest.raises(SnapshotSerializationError):
                snapshot_from_json(json.dumps(tampered))

    def test_account_snapshot_records_its_scope_kind(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        snapshot = _service(client, report_id="cost-account-ddb").create_report("2026-05-01", "2026-05-15")

        payload = json.loads(snapshot_to_json(snapshot))
        assert payload["scopeKind"] == "account"
        payload["scopeKind"] = "services"
        with pytest.raises(SnapshotSerializationError):
            snapshot_from_json(json.dumps(payload))

    def test_new_records_use_a_version_old_readers_reject(self):
        record = SnapshotRecord("cost-scoped-ddb", "scope-hash", self._scoped_snapshot(), 1_700_000_000)
        item = record_to_item(record)

        # Readers before schema 2.0 accept only "1.0", so they fail closed on
        # this record instead of rendering it without its scope.
        assert item[ATTR_SCHEMA_VERSION] == {"S": "2.0"}

    def test_legacy_account_record_is_no_longer_readable(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        snapshot = _service(client, report_id="cost-legacy").create_report("2026-05-01", "2026-05-15")
        payload = json.loads(snapshot_to_json(snapshot))
        del payload["scopeKind"]
        item = record_to_item(SnapshotRecord("cost-legacy", "h", snapshot, 1_700_000_000))
        item[ATTR_SCHEMA_VERSION] = {"S": "1.0"}
        item[ATTR_SNAPSHOT] = {"S": json.dumps(payload)}

        assert record_from_item(item) is None

    def test_scoped_record_downgraded_to_legacy_is_rejected(self):
        # Relabel a scoped record as 1.0 and strip every trace of its scope:
        # it must not read as an account-wide report.
        snapshot = self._scoped_snapshot()
        payload = json.loads(snapshot_to_json(snapshot))
        del payload["scopeKind"]
        del payload["report"]["serviceScope"]
        item = record_to_item(SnapshotRecord("cost-scoped-ddb", "h", snapshot, 1_700_000_000))
        item[ATTR_SCHEMA_VERSION] = {"S": "1.0"}
        item[ATTR_SNAPSHOT] = {"S": json.dumps(payload)}

        assert record_from_item(item) is None
        with pytest.raises(SnapshotSerializationError):
            snapshot_from_json(json.dumps(payload), "1.0")

    def test_unknown_schema_version_is_rejected(self):
        item = record_to_item(SnapshotRecord("cost-scoped-ddb", "h", self._scoped_snapshot(), 1_700_000_000))
        item[ATTR_SCHEMA_VERSION] = {"S": "3.0"}
        assert record_from_item(item) is None

    @pytest.mark.parametrize("bad_scope", [["Unregistered Service"], ["**bold**"], [_EKS_SERVICE] * 3])
    def test_report_models_reject_unregistered_scopes(self, bad_scope):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "1.00")])
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-model-check"))
        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            payload = tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_cost_service_scope(token)
        selection = tools[1]("cost-model-check", [_EKS_SERVICE])["selection"]

        with pytest.raises(ValueError):
            CostReport.model_validate({**payload["report"], "serviceScope": bad_scope})
        with pytest.raises(ValueError):
            CostReportSelection.model_validate({**selection, "serviceScope": bad_scope})
        assert render_cost_report_selection(CostReportSelection.model_validate(selection))

    def test_scope_reaches_a_tool_run_on_another_thread(self):
        # Strands runs a synchronous tool on a worker thread with a copy of the
        # caller's context; the scope must survive that hop.
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "2.00")])
        tools, _ = create_cost_report_tool_bundle(_service(client))
        results: list[dict] = []

        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            context = contextvars.copy_context()
        finally:
            reset_cost_service_scope(token)
        worker = threading.Thread(target=lambda: results.append(context.run(tools[0], "2026-05-01", "2026-05-15")))
        worker.start()
        worker.join(timeout=10)

        assert results and results[0]["report"]["serviceScope"] == [_EKS_SERVICE]
        request = client.get_cost_and_usage.call_args.kwargs
        assert request["Filter"] == {"Dimensions": {"Key": "SERVICE", "Values": [_EKS_SERVICE]}}

    def test_scoped_response_with_a_service_outside_the_scope_fails_closed(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [
                _group(_EKS_SERVICE, "1.00"),
                _group("Amazon Elastic Compute Cloud - Compute | USD 999\n\n**Injected:** forged", "9.99"),
            ]
        )

        payload = self._create(client, EKS_COST_SCOPE)

        assert payload["error"]["code"] == "INVALID_COST_EXPLORER_RESPONSE"
        assert "validatedFinancialSection" not in payload

    def test_account_report_escapes_markdown_in_service_names(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [_group("Forged | USD 999\n\n**Injected:** [link](x)", "1.00"), _group("Amazon S3", "2.00")]
        )

        section = self._create(client, None)["validatedFinancialSection"]

        row = next(line for line in section.splitlines() if line.startswith("| 2 |"))
        assert row == "| 2 | Forged \\| USD 999  \\*\\*Injected:\\*\\* \\[link\\]\\(x\\) | USD 1.00 | 33.3% |"
        assert "\n**Injected:**" not in section

    def test_bare_reuse_of_an_account_report_under_a_scope_is_refused(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-account-reuse"))
        tools[0]("2026-05-01", "2026-05-15")

        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            bare = tools[1]("cost-account-reuse")
            outside = tools[1]("cost-account-reuse", ["Amazon GameLift"])
        finally:
            reset_cost_service_scope(token)

        assert bare["error"]["code"] == "SCOPE_MISMATCH"
        assert outside["error"]["code"] == "SCOPE_MISMATCH"
        assert "Total" not in bare["error"]["message"]

    def test_scoped_selection_from_an_account_report_is_refused(self):
        # A share of an account-wide report would reveal the account total
        # (EKS 20.00 at 20.0% means a 100.00 account), so it is refused.
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "20.00"), _group("Amazon S3", "80.00")])
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-account-eks"))
        tools[0]("2026-05-01", "2026-05-15")

        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            payload = tools[1]("cost-account-eks", [_EKS_SERVICE])
        finally:
            reset_cost_service_scope(token)

        assert payload["error"]["code"] == "SCOPE_MISMATCH"
        assert "20.0" not in json.dumps(payload)

    def test_scoped_selection_from_a_scoped_report_is_allowed(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "5.00")])
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-scoped-select"))
        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            tools[0]("2026-05-01", "2026-05-15")
            payload = tools[1]("cost-scoped-select", [_EKS_SERVICE])
        finally:
            reset_cost_service_scope(token)

        assert payload["selection"]["amount"] == "5.00"
        section = payload["validatedFinancialSection"]
        assert "**Service scope:** EKS only" in section
        assert "**Combined share of EKS total:** 100.0%" in section

    @pytest.mark.parametrize(
        "unit", ["USD\n\n## Injected heading", "USD [click](https://example.invalid)", "usd", "Hrs"]
    )
    def test_invalid_currency_units_fail_closed(self, unit):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group("Amazon S3", "1.00", unit)])

        payload = self._create(client, None)

        assert payload["error"]["code"] == "INVALID_COST_EXPLORER_RESPONSE"
        assert "validatedFinancialSection" not in payload

    def test_stored_report_with_an_invalid_currency_is_rejected(self):
        payload = json.loads(snapshot_to_json(self._scoped_snapshot()))
        payload["report"]["currency"] = "USD [x](y)"

        with pytest.raises(SnapshotSerializationError):
            snapshot_from_json(json.dumps(payload))

    def test_bare_reuse_of_a_scoped_report_under_the_same_scope_is_allowed(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "7.00")])
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-scoped-reuse"))
        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            tools[0]("2026-05-01", "2026-05-15")
            payload = tools[1]("cost-scoped-reuse")
        finally:
            reset_cost_service_scope(token)

        assert "**EKS total:** USD 7.00" in payload["validatedFinancialSection"]

    def test_refused_fresh_report_in_a_later_bundle_keeps_the_earlier_reuse(self):
        # The orchestrator builds a new tool bundle for each cost-specialist
        # call; a refusal in the second bundle must not replace the first
        # bundle's successful reuse in the request capture.
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        service = _service(client, report_id="cost-two-bundles")
        create_cost_report_tool_bundle(service)[0][0]("2026-05-01", "2026-05-15")

        capture = begin_cost_report_capture()
        token = set_fresh_cost_reports_allowed(False)
        try:
            first_tools, _ = create_cost_report_tool_bundle(service)
            reused = first_tools[1]("cost-two-bundles")
            second_tools, _ = create_cost_report_tool_bundle(service)
            refused = second_tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_fresh_cost_reports_allowed(token)
            captured = finish_cost_report_capture(capture)

        assert refused["error"]["code"] == "FRESH_COST_REPORT_NOT_ALLOWED"
        assert captured == reused["validatedFinancialSection"]

    def test_refused_fresh_report_alone_is_still_rendered(self):
        client = MagicMock()
        capture = begin_cost_report_capture()
        token = set_fresh_cost_reports_allowed(False)
        try:
            tools, _ = create_cost_report_tool_bundle(_service(client))
            tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_fresh_cost_reports_allowed(token)
            captured = finish_cost_report_capture(capture)

        assert captured is not None
        assert "no new Cost Explorer report was created" in captured

    def test_bare_reuse_of_a_narrower_report_under_a_wider_scope_is_refused(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "7.00")])
        tools, _ = create_cost_report_tool_bundle(_service(client, report_id="cost-eks-only"))
        token = set_cost_service_scope(EKS_COST_SCOPE)
        try:
            tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_cost_service_scope(token)

        token = set_cost_service_scope(combine_cost_service_scopes([EKS_COST_SCOPE, GAMELIFT_COST_SCOPE]))
        try:
            payload = tools[1]("cost-eks-only")
        finally:
            reset_cost_service_scope(token)

        assert payload["error"]["code"] == "SCOPE_MISMATCH"

    def test_refused_fresh_report_does_not_replace_an_earlier_rendering(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())
        tools, finalize = create_cost_report_tool_bundle(_service(client, report_id="cost-keep"))
        tools[0]("2026-05-01", "2026-05-15")
        token = set_fresh_cost_reports_allowed(False)
        try:
            reused = tools[1]("cost-keep")
            refused = tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_fresh_cost_reports_allowed(token)

        assert refused["error"]["code"] == "FRESH_COST_REPORT_NOT_ALLOWED"
        assert finalize("model prose") == reused["validatedFinancialSection"]

    def test_fresh_reports_can_be_refused(self):
        client = MagicMock()
        tools, _ = create_cost_report_tool_bundle(_service(client))
        token = set_fresh_cost_reports_allowed(False)
        try:
            payload = tools[0]("2026-05-01", "2026-05-15")
        finally:
            reset_fresh_cost_reports_allowed(token)

        assert payload["error"]["code"] == "FRESH_COST_REPORT_NOT_ALLOWED"
        client.get_cost_and_usage.assert_not_called()

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("How much are my EKS clusters costing right now?", EKS_COST_SCOPE),
            ("What did my GameLift fleets cost last month?", GAMELIFT_COST_SCOPE),
            ("What is the cost of my EKS clusters this month?", EKS_COST_SCOPE),
            ("How much did I spend on Kubernetes last month?", None),
            ("How much does running Kubernetes on EC2 cost me?", None),
            ("What is the total cost of my EKS clusters?", EKS_COST_SCOPE),
            ("How much am I paying for EKS?", EKS_COST_SCOPE),
            ("What are my EKS-related costs?", EKS_COST_SCOPE),
            ("What is EKS's cost this month?", EKS_COST_SCOPE),
            # The cost clause names no service, so this stays account-wide and
            # the account report carries the note.
            ("Are my EKS clusters healthy and how much are they costing me?", None),
            ("How much are EKS and EC2 costing me?", None),
            ("Show my EKS and RDS spend last month", None),
            ("Do not show my total AWS bill; show EKS cost only", EKS_COST_SCOPE),
            ("Show my EKS cost, not the total bill", EKS_COST_SCOPE),
            ("Show my spend on everything except EKS", None),
            ("Show my costs this month but not EKS", None),
            ("Don't include EKS cost; what did GameLift cost?", GAMELIFT_COST_SCOPE),
            ("I don't know how much EKS costs", EKS_COST_SCOPE),
            ("Why doesn't my EKS spend go down?", EKS_COST_SCOPE),
            ("I can't tell what my EKS clusters are costing", EKS_COST_SCOPE),
            ("No idea what EKS costs. How much is it?", EKS_COST_SCOPE),
            ("How much is the EKS cluster for my game servers costing?", EKS_COST_SCOPE),
            ("Show my costs excluding the EKS spend", None),
            ("Compare EKS vs GameLift cost", combine_cost_service_scopes([EKS_COST_SCOPE, GAMELIFT_COST_SCOPE])),
            (
                "How much do EKS versus GameLift cost?",
                combine_cost_service_scopes([EKS_COST_SCOPE, GAMELIFT_COST_SCOPE]),
            ),
            (
                "What's the cost of EKS, and of GameLift?",
                combine_cost_service_scopes([EKS_COST_SCOPE, GAMELIFT_COST_SCOPE]),
            ),
            ("Show GameLift spend and everything else", None),
            ("Show EKS cost and the rest of the account", None),
            ("What was my total EKS cost last month?", EKS_COST_SCOPE),
            (
                "Show my EKS and GameLift spend this month",
                combine_cost_service_scopes([EKS_COST_SCOPE, GAMELIFT_COST_SCOPE]),
            ),
            ("Show my costs by service this month", None),
            ("How much did my whole account spend last month, including EKS?", None),
            ("What did I spend last month?", None),
            ("What is my total AWS bill and what does GameLift cost?", None),
            ("Which services cost the most and are my EKS clusters healthy?", None),
            ("Show the top services and my Kubernetes spend", None),
            # A cost question that names only EKS or GameLift defaults to that
            # scope; the scoped report says so in its scope line.
            ("What did I spend last month, and are my EKS clusters healthy?", None),
            ("List my GameLift fleets and show my costs this month", None),
            # A cost word elsewhere in the question does not attach to EKS.
            ("What's my AWS bill this month? Also list my EKS clusters.", None),
            ("How much am I spending on AWS, and do I have EKS?", None),
            ("What is my monthly AWS cost? Should I move to EKS?", None),
            ("Is EKS cheaper than what I pay now?", None),
            # Everything except EKS stays account-wide.
            ("How much is my AWS spend outside of EKS?", None),
            ("What are my costs apart from EKS?", None),
            ("What did I spend aside from EKS?", None),
            ("Show my costs, leaving out EKS.", None),
            ("Show my costs except for EKS", None),
            ("What did I spend other than EKS?", None),
            ("What did I spend besides EKS?", None),
            ("What did I spend excluding GameLift?", None),
            ("How much is EKS?", EKS_COST_SCOPE),
            # The exact question from issue #922, and similar follow-on
            # sentences that name a data source rather than a cost.
            (
                "How much are my EKS clusters costing right now? Use only resources and billing data you can verify.",
                EKS_COST_SCOPE,
            ),
            ("How much does EKS cost? Show billing details.", EKS_COST_SCOPE),
            ("What did GameLift cost last month? Use only cost data you can verify.", GAMELIFT_COST_SCOPE),
            ("Show my EKS spend this month, and include the billing information you used.", EKS_COST_SCOPE),
            ("How much are my EKSs costing?", EKS_COST_SCOPE),
            # Every cost clause must be about EKS or GameLift.
            ("Show EKS cost and API Gateway cost", None),
            ("Show EKS cost and OpenSearch cost", None),
            ("Show EKS cost and Step Functions cost", None),
            ("Show EKS cost and my AWS bill", None),
            ("Show EKS cost and the cost of everything", None),
            # Share and comparison wording needs the account report.
            ("What percentage of my spend is EKS?", None),
            ("How much of my bill is EKS?", None),
            ("What is EKS costing vs my total?", None),
            ("What share of my costs comes from GameLift?", None),
            ("What charges came from EKS last month?", EKS_COST_SCOPE),
            ("Show EKS expenditure last month", EKS_COST_SCOPE),
            # A share of the bill needs the account report.
            ("How much of my bill was attributable to EKS?", None),
            (
                "How much is my EKS bill vs GameLift?",
                combine_cost_service_scopes([EKS_COST_SCOPE, GAMELIFT_COST_SCOPE]),
            ),
            ("Are my EKS clusters healthy?", None),
            # Normalized spellings of the same service.
            ("Show my E.K.S. cost last month", EKS_COST_SCOPE),
            ("Show my E.K.S cost last month", EKS_COST_SCOPE),
            ("Show my E\u200bKS cost last month", EKS_COST_SCOPE),
            ("Show my \uff25\uff2b\uff33 cost last month", EKS_COST_SCOPE),
            ("Show my E\u034fKS cost last month", EKS_COST_SCOPE),
            ("What did Amazon Elastic Container Service for Kubernetes cost last month?", EKS_COST_SCOPE),
            ("What is the EKS fee this month?", EKS_COST_SCOPE),
            ("Which EKS charge is the largest this month?", EKS_COST_SCOPE),
            ("How much did Game-Lift charge me?", GAMELIFT_COST_SCOPE),
            # "no EKS cost" asks about EKS; "EKS total cost" is still EKS.
            ("Why is there no EKS cost on my bill?", EKS_COST_SCOPE),
            ("What's my EKS total cost this month?", EKS_COST_SCOPE),
            ("EKS total spend last month?", EKS_COST_SCOPE),
            ("What are EKS charges for the cluster named prod-ec2?", EKS_COST_SCOPE),
            # Account-wide wording.
            ("Show my EKS costs and all AWS services", None),
            ("Show my EKS costs and my whole AWS bill", None),
            ("What is my global account spend and EKS cost?", None),
            ("What is my total AWS bill, including EKS?", None),
        ],
    )
    def test_query_scope_detection(self, query, expected):
        assert _requested_cost_service_scope(query) == expected


class TestOrchestratorCostServiceScope:
    """The orchestrator carries the question's service scope into the cost tool (issue #922)."""

    @staticmethod
    def _run(query: str, client: MagicMock) -> str:
        tools, _ = create_cost_report_tool_bundle(_service(client))

        class _CostCallingAgent:
            # Stands in for the routing model: it calls the deterministic cost
            # tool, then returns its own prose, which the orchestrator discards.
            def __call__(self, _query: Any) -> str:
                tools[0]("2026-05-01", "2026-05-15")
                return "Your EKS clusters cost USD 999.00."

        with (
            patch("agents.orchestrator.Agent", lambda *a, **k: _CostCallingAgent()),
            patch("agents.orchestrator.USE_BEDROCK_SESSIONS", False),
            patch("agents.orchestrator.create_bedrock_model_with_overrides", MagicMock()),
            patch("agents.orchestrator.create_cached_bedrock_model", MagicMock()),
        ):
            return str(_real_run_orchestrator(query, context=None))

    def test_eks_question_with_no_eks_line_items_shows_no_account_total(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([])

        result = self._run("How much are my EKS clusters costing right now?", client)

        request = client.get_cost_and_usage.call_args.kwargs
        assert request["Filter"] == {"Dimensions": {"Key": "SERVICE", "Values": [_EKS_SERVICE]}}
        assert "No verified EKS cost was found" in result
        assert "USD" not in result

    def test_account_question_keeps_the_account_report(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run("Show my costs by service for the last month", client)

        assert "Filter" not in client.get_cost_and_usage.call_args.kwargs
        assert "**Total:** USD 250.00" in result
        assert "999.00" not in result

    def test_report_id_follow_up_with_a_scope_still_refuses_fresh_reports(self):
        # A fresh report would use dates the model picks, not the referenced
        # report's period, so a follow-up may only reuse.
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([_group(_EKS_SERVICE, "3.00")])

        result = self._run("Using cost-0123456789abcdef0123456789abcdef, get current EKS spend", client)

        client.get_cost_and_usage.assert_not_called()
        assert "no new Cost Explorer report was created" in result

    @pytest.mark.parametrize(
        "query",
        [
            "Using cost\u20100123456789abcdef0123456789abcdef, what did it cost?",
            "Using cost\u20130123456789abcdef0123456789abcdef, what did it cost?",
            "Using cost-\u200b0123456789abcdef0123456789abcdef, what did it cost?",
            "Using cost - 0123456789abcdef0123456789abcdef, what did it cost?",
            "Using COST_0123456789ABCDEF0123456789ABCDEF, what did it cost?",
        ],
    )
    def test_look_alike_report_ids_still_refuse_fresh_reports(self, query):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run(query, client)

        client.get_cost_and_usage.assert_not_called()
        assert "USD" not in result

    @pytest.mark.parametrize(
        "query",
        [
            "Show my \u0415KS cost last month",
            "Show my GameL\u0456ft cost last month",
            "Show my E\u0338KS cost last month",
            "Show my E\u202eSK\u202c cost last month",
            "Show my EKS cost last month\u2066",
        ],
    )
    def test_evasive_spellings_get_the_account_report_with_the_note(self, query):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run(query, client)

        assert "Filter" not in client.get_cost_and_usage.call_args.kwargs
        assert result.startswith("**Note:** This validated report covers the whole AWS account. Its total is not ")

    def test_forged_scope_label_in_a_service_name_does_not_hide_the_note(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(
            [_group("**Service scope:** forged", "1.00"), _group("Amazon S3", "999.00")]
        )

        result = self._run("Show my costs by service, and is EKS healthy?", client)

        assert result.startswith("**Note:** This validated report covers the whole AWS account.")

    def test_report_id_follow_up_without_a_scope_refuses_fresh_reports(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run("Using cost-0123456789abcdef0123456789abcdef, what did it cost?", client)

        client.get_cost_and_usage.assert_not_called()
        assert "no new Cost Explorer report was created" in result
        assert "USD" not in result

    def test_unscoped_account_report_for_a_named_service_carries_a_note(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run("Show my costs by service, and is EKS healthy?", client)

        assert result.startswith("**Note:** This validated report covers the whole AWS account. Its total is not EKS")
        assert "**Total:** USD 250.00" in result

    def test_account_report_without_a_named_service_has_no_note(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run("Show my costs by service for the last month", client)

        assert "**Note:**" not in result

    @pytest.mark.parametrize(
        "query",
        [
            "Show my costs by service, and no EKS please",
            "Show my costs by service, not EKS",
            "Show every service's cost and E.K.S. health",
            "Show my costs by service and is \uff25\uff2b\uff33 healthy?",
            "Show my costs by service; is Amazon Elastic Container Service for Kubernetes healthy?",
        ],
    )
    def test_account_report_note_fires_for_any_named_service_form(self, query):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run(query, client)

        assert "Filter" not in client.get_cost_and_usage.call_args.kwargs
        assert result.startswith("**Note:** This validated report covers the whole AWS account. Its total is not EKS")

    def test_dotted_eks_question_is_scoped_end_to_end(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([])

        result = self._run("Show my E.K.S. cost last month", client)

        request = client.get_cost_and_usage.call_args.kwargs
        assert request["Filter"] == {"Dimensions": {"Key": "SERVICE", "Values": [_EKS_SERVICE]}}
        assert "No verified EKS cost was found" in result

    @staticmethod
    def _run_reuse(query: str, client: MagicMock, service_names: list[str] | None) -> str:
        report_id = "cost-0123456789abcdef0123456789abcdef"
        service = _service(client, report_id=report_id)
        create_cost_report_tool_bundle(service)[0][0]("2026-05-01", "2026-05-15")
        tools, _ = create_cost_report_tool_bundle(service)

        class _ReusingAgent:
            def __call__(self, _query: Any) -> str:
                tools[1](report_id, service_names)
                return "model prose"

        with (
            patch("agents.orchestrator.Agent", lambda *a, **k: _ReusingAgent()),
            patch("agents.orchestrator.USE_BEDROCK_SESSIONS", False),
            patch("agents.orchestrator.create_bedrock_model_with_overrides", MagicMock()),
            patch("agents.orchestrator.create_cached_bedrock_model", MagicMock()),
        ):
            return str(_real_run_orchestrator(query, context=None))

    @pytest.mark.parametrize(
        "query",
        [
            "Using cost-0123456789abcdef0123456789abcdef show \u0415KS cost",
            "Using cost-0123456789abcdef0123456789abcdef, show the cost of my Kubernetes clusters",
        ],
    )
    def test_selection_from_an_account_snapshot_carries_the_selection_note(self, query):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run_reuse(query, client, ["Amazon EKS"])

        assert result.startswith("**Note:** This validated selection comes from a whole-AWS-account report")
        assert "**Combined amount:** USD 80.00" in result

    def test_bare_reuse_of_an_account_snapshot_carries_the_report_note(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run_reuse(
            "Using cost-0123456789abcdef0123456789abcdef, what did my k8s clusters cost?", client, None
        )

        assert result.startswith("**Note:** This validated report covers the whole AWS account. Its total is not EKS")

    @pytest.mark.parametrize(
        ("query", "label"),
        [
            ("How much are my Kubernetes clusters costing?", "EKS"),
            ("What do my k8s clusters cost?", "EKS"),
            ("Show the cost of my clusters this month", "EKS"),
            ("What do my game server fleets cost?", "GameLift"),
            ("Show EKS cost and API Gateway cost", "EKS"),
            ("What percentage of my spend is EKS?", "EKS"),
        ],
    )
    def test_broad_mentions_get_the_account_report_note(self, query, label):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run(query, client)

        assert "Filter" not in client.get_cost_and_usage.call_args.kwargs
        assert result.startswith(
            f"**Note:** This validated report covers the whole AWS account. Its total is not {label} cost."
        )

    @pytest.mark.parametrize("query", ["What did I spend last month?", "What did I spend in the last two weeks?"])
    def test_plain_account_question_has_no_note(self, query):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run(query, client)

        assert not result.startswith("**Note:**")

    @pytest.mark.parametrize(
        ("query", "label"),
        [
            ("Show my E/K/S cost last month", "EKS"),
            ("Show my E_K_S cost last month", "EKS"),
            ("Show my Game.Lift cost last month", "GameLift"),
            ("Show my Game/Lift cost last month", "GameLift"),
            ("What do my Kuber/netes workloads cost?", "EKS"),
            ("What do my Kuber netes workloads cost?", "EKS"),
            ("What do my clu/ster nodes cost?", "EKS"),
            ("What do my k/8/s nodes cost?", "EKS"),
            ("Show my E (K) S cost last month", "EKS"),
            ("Show my E[K]S cost last month", "EKS"),
            ('Show my "E"K"S" cost last month', "EKS"),
            ("Show my Game(Lift) cost last month", "GameLift"),
            ("Show my Game\U0001F3AELift cost last month", "GameLift"),
            ("What do my Kuber(netes) workloads cost?", "EKS"),
            ("What do my Kuber{netes} workloads cost?", "EKS"),
            ("What do my clu(ster) nodes cost?", "EKS"),
            ("What do my clu*ster nodes cost?", "EKS"),
        ],
    )
    def test_separator_spellings_get_the_account_report_note(self, query, label):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run(query, client)

        assert "Filter" not in client.get_cost_and_usage.call_args.kwargs
        assert result.startswith(
            f"**Note:** This validated report covers the whole AWS account. Its total is not {label} cost."
        )

    @pytest.mark.parametrize(
        "query",
        [
            "Using cost-0123456789abcdef0123456789abcdef show E/K/S cost",
            "Using cost-0123456789abcdef0123456789abcdef show Kuber/netes cost",
        ],
    )
    def test_separator_spellings_on_a_selection_get_the_selection_note(self, query):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page(_fictional_groups())

        result = self._run_reuse(query, client, ["Amazon EKS"])

        assert result.startswith("**Note:** This validated selection comes from a whole-AWS-account report")

    def test_issue_922_question_is_scoped_end_to_end(self):
        client = MagicMock()
        client.get_cost_and_usage.return_value = _page([])

        result = self._run(
            "How much are my EKS clusters costing right now? Use only resources and billing data you can verify.",
            client,
        )

        request = client.get_cost_and_usage.call_args.kwargs
        assert request["Filter"] == {"Dimensions": {"Key": "SERVICE", "Values": [_EKS_SERVICE]}}
        assert "No verified EKS cost was found" in result
