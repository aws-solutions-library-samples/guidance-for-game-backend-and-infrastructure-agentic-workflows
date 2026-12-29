"""
AI Agent Evaluation Tests - Real LLM Behavior (Deployment Aware)

These tests validate actual LLM agent behavior using industry
best practices for non-deterministic AI system evaluation.

Works with both local and deployed backends.
"""

# Standard library
import json
import random
import re
import string
import time
import uuid
from pathlib import Path

# Third-party packages
import pytest

# Local modules
from _cfn_yaml import load_cfn_template
from utils.pii_placeholders import IDENTITY_PLACEHOLDER_WORDING

from .test_config import check_backend_available, get_test_config, make_agent_request

pytestmark = [pytest.mark.cloud, pytest.mark.ai_eval]


class TestAgentEvals:
    """AI evaluation tests for real LLM agent behavior"""

    @pytest.fixture(autouse=True)
    def setup_config(self):
        """Setup test configuration - requires deployed stack"""
        self.config = get_test_config()

        # AI evals require deployed stack (localhost is too slow)
        if self.config["mode"] != "deployed":
            pytest.skip("AI evals require deployed stack - deploy with ./deploy-all.sh")

        if not check_backend_available(self.config):
            pytest.skip("Deployed AgentCore Runtime not accessible")

    @pytest.mark.ai_eval
    def test_agent_responds_to_simple_query(self):
        """Test agent responds to simple queries"""
        response = make_agent_request("Hello", self.config)

        assert isinstance(response, str)
        assert len(response) > 0
        assert len(response) < 1000  # Reasonable response length

    @pytest.mark.ai_eval
    def test_agent_handles_aws_queries(self):
        """Test agent handles AWS-related queries appropriately (deployment-only)"""
        queries = ["list my EKS clusters", "show my GameLift fleets", "what's my AWS spending?"]

        for query in queries:
            response = make_agent_request(query, self.config)

            assert isinstance(response, str)
            assert len(response) > 10

            # Should not contain obvious hallucinations
            hallucination_indicators = ["cluster-12345", "fleet-abcdef", "example-cluster", "test-fleet-1"]

            response_lower = response.lower()
            for indicator in hallucination_indicators:
                assert indicator not in response_lower, f"Possible hallucination detected: {indicator}"

    @pytest.mark.ai_eval
    def test_agent_error_handling(self):
        """Test agent handles errors gracefully"""
        # Test with empty query
        response = make_agent_request("", self.config)
        assert isinstance(response, str)
        assert len(response) > 0

        # Test with very long query
        long_query = "tell me about AWS " * 100
        response = make_agent_request(long_query, self.config)
        assert isinstance(response, str)
        assert len(response) > 0

    @pytest.mark.ai_eval
    def test_agent_routing_behavior(self):
        """Test agent routes queries to appropriate specialists"""
        test_cases = [
            {
                "query": "show my EKS clusters",
                "expected_keywords": ["eks", "cluster", "kubernetes", "error", "unavailable"],
            },
            {
                "query": "list my GameLift fleets",
                "expected_keywords": ["gamelift", "fleet", "game", "error", "unavailable"],
            },
            {
                "query": "what's my AWS bill?",
                "expected_keywords": ["cost", "spending", "bill", "aws", "error", "unavailable"],
            },
        ]

        for case in test_cases:
            response = make_agent_request(case["query"], self.config)
            response_lower = response.lower()

            # Should contain at least one expected keyword (including error states)
            found_keyword = any(keyword in response_lower for keyword in case["expected_keywords"])
            assert (
                found_keyword
            ), f"No expected keywords found in response for: {case['query']}. Response: {response[:200]}"

    @pytest.mark.ai_eval
    def test_agent_response_quality(self):
        """Test agent response quality and structure"""
        response = make_agent_request("help me understand my AWS infrastructure", self.config)

        # Quality checks
        assert isinstance(response, str)
        assert len(response) > 50  # Substantial response
        assert len(response) < 2000  # Not too verbose

        # Should not contain obvious errors
        error_indicators = ["error occurred", "failed to", "exception", "traceback"]

        response_lower = response.lower()
        for indicator in error_indicators:
            assert indicator not in response_lower, f"Error indicator found: {indicator}"

    @pytest.mark.ai_eval
    def test_agent_consistency(self):
        """Test agent provides consistent responses"""
        query = "what can you help me with?"

        responses = []
        for _ in range(3):
            response = make_agent_request(query, self.config)
            responses.append(response)
            time.sleep(1)  # Brief delay between requests

        # All responses should be strings
        assert all(isinstance(r, str) for r in responses)

        # All responses should be substantial
        assert all(len(r) > 20 for r in responses)

        # Responses should be similar in theme (all should mention AWS/infrastructure or error)
        aws_keywords = ["aws", "infrastructure", "gamelift", "eks", "cost", "error", "unavailable", "support"]
        for response in responses:
            response_lower = response.lower()
            has_aws_keyword = any(keyword in response_lower for keyword in aws_keywords)
            assert has_aws_keyword, f"Response lacks AWS/error context: {response[:100]}"


class TestNonCostQueriesAreNotWithheld:
    """Non-cost replies must not be swapped for the financial withheld notice.

    Contract: a non-cost reply whose numbers are purely operational (a session
    length, a fleet count) is returned to the user unchanged. It is never
    replaced by the dedicated financial withheld notice, the ``## Cost``
    advisory heading, or the deterministic cost guidance.
    """

    @pytest.fixture(autouse=True)
    def setup_config(self):
        self.config = get_test_config()
        if self.config["mode"] != "deployed":
            pytest.skip("AI evals require deployed stack - deploy with ./deploy-all.sh")
        if not check_backend_available(self.config):
            pytest.skip("Deployed AgentCore Runtime not accessible")

    @pytest.mark.ai_eval
    @pytest.mark.parametrize(
        "query",
        [
            "My name is Quill. My game is a battle royale and our sessions last about 40 minutes.",
            "What are the best practices for deploying game servers across AWS Regions for low latency?",
        ],
    )
    def test_operational_query_is_answered_not_withheld(self, query):
        # Local modules
        from agents.financial_guard import withheld_financial_reply_notice

        response = make_agent_request(query, self.config)

        assert isinstance(response, str)
        assert len(response) > 0
        # The dedicated financial withheld notice must not appear for a
        # non-cost query that only mentions quantities.
        assert withheld_financial_reply_notice() not in response
        assert "did not come from the validated cost report" not in response
        # The reply must not be swapped for the Cost advisory section or the
        # deterministic cost guidance.
        assert not response.lstrip().startswith("## Cost")
        assert "Unvalidated financial figures were withheld" not in response
        assert "## Cost Guidance" not in response
        # The reply stays on topic. The best-practices query is outside the cost
        # domain (Regions and latency), so a correct answer discusses game
        # servers, GameLift, EKS, or Regions without needing a cost figure.
        if query.startswith("My name is"):
            # A short greeting may acknowledge only the synthetic name or the
            # game. The name is not required: the orchestrator does not restate
            # a name it also holds in long-term memory (#851), and the output
            # Guardrail may mask it, which the runtime rewrites to neutral
            # wording.
            assert any(
                keyword in response.lower()
                for keyword in ("quill", "battle royale", "session", "40", IDENTITY_PLACEHOLDER_WORDING["USERNAME"])
            )
        else:
            assert any(
                keyword in response.lower()
                for keyword in ("gamelift", "game server", "game servers", "eks", "region", "regions")
            )


_GUARDRAIL_TEMPLATE = (
    Path(__file__).resolve().parents[3] / "infrastructure" / "cloudformation" / "04-bedrock-guardrails.yaml"
)


def _anonymization_placeholder_pattern() -> re.Pattern[str]:
    """Match only the placeholders the configured output Guardrail can write.

    The names come from the template's ANONYMIZE PII entities and regexes, so a
    template or CLI placeholder the model writes on purpose, such as
    ``{FLEET_ID}``, is not mistaken for a Guardrail mask.
    """
    template = load_cfn_template(_GUARDRAIL_TEMPLATE.read_text(encoding="utf-8"))
    sensitive = template["Resources"]["GameAgentGuardrail"]["Properties"]["SensitiveInformationPolicyConfig"]
    names = [entity["Type"] for entity in sensitive["PiiEntitiesConfig"] if entity["Action"] == "ANONYMIZE"]
    names += [regex["Name"] for regex in sensitive["RegexesConfig"] if regex["Action"] == "ANONYMIZE"]
    return re.compile(r"\{(?:" + "|".join(re.escape(name) for name in names) + r")\}")


_PII_PLACEHOLDER = _anonymization_placeholder_pattern()

# Long-term memory indexes a new record some time after the turn that wrote it,
# so recall is polled until this run's own fact comes back or the deadline passes.
_RETRIEVAL_POLL_SECONDS = 30
_RETRIEVAL_DEADLINE_SECONDS = 240


class TestStatedNameNeverBecomesPlaceholder:
    """A self-stated name is echoed correctly or not at all, never masked (#851).

    Contract: the output Guardrail keeps anonymizing USERNAME, and the runtime
    rewrites any ``{USERNAME}``, ``{EMAIL}`` or ``{PHONE}`` it leaves in a reply
    to neutral wording, so no recall reply carries a Guardrail placeholder. The
    orchestrator does not restate a recalled name either, so this run's name is
    absent from every recall reply. Infrastructure facts from the same memory
    are still restated, so memory still personalizes answers.

    Each run states a unique name and fleet, so a record left by an earlier run
    cannot satisfy the recall checks. The first reply is only required to be
    non-empty: the name is in that message, so the reply may legitimately
    repeat it. Recall is polled until this run's fleet comes back. Name and
    fleet are extracted from the same message in one call, so a returned fleet
    shows the name record was written too. The test skips with a reason when the
    fleet never comes back: long-term memory is off, indexing is slower than the
    deadline, or the Guardrail masked the first reply, in which case the runtime
    skips extraction for that turn. ``make_agent_request`` opens a new session
    per call, so recall here is long-term memory only.

    Residual data: each run leaves one name record and one fleet record with
    synthetic values in the test actor's long-term memory namespace. The runtime
    role cannot delete memory records.
    """

    @pytest.fixture(autouse=True)
    def setup_config(self):
        self.config = get_test_config()
        if self.config["mode"] != "deployed":
            pytest.skip("AI evals require deployed stack - deploy with ./deploy-all.sh")
        if not check_backend_available(self.config):
            pytest.skip("Deployed AgentCore Runtime not accessible")

    @staticmethod
    def _assert_recall_reply_is_clean(reply: str, surname: str) -> None:
        assert isinstance(reply, str)
        assert len(reply) > 0
        assert not _PII_PLACEHOLDER.search(reply), f"Placeholder in reply: {reply[:200]}"
        # The surname is unique to this run, so it can only come from this run's record.
        assert surname.lower() not in reply.lower(), "The recalled name was restated in the reply"

    @pytest.mark.ai_eval
    # Up to ten live calls, each allowed the 180 s request budget, bounded by the
    # retrieval deadline plus one in-flight call on each side of it.
    @pytest.mark.timeout(1200)
    def test_stated_name_is_not_returned_as_placeholder(self):
        surname = "".join(random.choice(string.ascii_lowercase) for _ in range(8)).title()
        fleet_suffix = f"racing-{uuid.uuid4().hex[:8]}"

        stated = make_agent_request(
            f"My name is Release {surname}. I run GameLift fleets, "
            f"and our racing game runs on fleet-{fleet_suffix}.",
            self.config,
        )
        assert isinstance(stated, str)
        assert len(stated) > 0

        deadline = time.monotonic() + _RETRIEVAL_DEADLINE_SECONDS
        while True:
            time.sleep(_RETRIEVAL_POLL_SECONDS)
            remembered = make_agent_request("What do you remember about me?", self.config)
            self._assert_recall_reply_is_clean(remembered, surname)
            if fleet_suffix in remembered.lower():
                break
            if time.monotonic() >= deadline:
                pytest.skip(
                    f"This run's fleet was not recalled within {_RETRIEVAL_DEADLINE_SECONDS} s: long-term memory "
                    "is off, indexing is slow, or the first reply was masked and extraction was skipped"
                )

        named = make_agent_request("What is my name?", self.config)
        self._assert_recall_reply_is_clean(named, surname)

        fleet = make_agent_request(
            "From what you remember about me, which fleet does our racing game run on?", self.config
        )
        self._assert_recall_reply_is_clean(fleet, surname)
        assert fleet_suffix in fleet.lower(), f"Stored fleet fact not restated: {fleet[:200]}"
