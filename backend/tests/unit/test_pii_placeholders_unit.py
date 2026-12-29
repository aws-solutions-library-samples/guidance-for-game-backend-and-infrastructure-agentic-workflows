"""The final reply never carries a Guardrail identity placeholder (#851).

The output Guardrail anonymizes USERNAME, EMAIL and PHONE as literal
``{USERNAME}``, ``{EMAIL}`` and ``{PHONE}`` tokens. ``invoke_agent`` rewrites
exactly those tokens into neutral wording after the reply is assembled. It never
restores a masked value, and it leaves every other placeholder and any
template syntax the model wrote on purpose untouched.
"""

# Standard library
import uuid
from pathlib import Path
from unittest.mock import patch

# Third-party packages
import pytest
from bedrock_agentcore.runtime.context import RequestContext

# Local modules
from _cfn_yaml import load_cfn_template
from _guard_state import telemetry_guard_isolation
from utils.pii_placeholders import IDENTITY_PLACEHOLDER_WORDING, neutralize_identity_placeholders
from utils.response_parser import ResponseParser

pytestmark = [pytest.mark.unit]

TEMPLATE = Path(__file__).resolve().parents[3] / "infrastructure" / "cloudformation" / "04-bedrock-guardrails.yaml"

# The rewritten wording. Inputs below are plain strings holding the literal
# Guardrail tokens; expected values are f-strings that interpolate this wording.
NAME = IDENTITY_PLACEHOLDER_WORDING["USERNAME"]
EMAIL = IDENTITY_PLACEHOLDER_WORDING["EMAIL"]
PHONE = IDENTITY_PLACEHOLDER_WORDING["PHONE"]


class TestRewrite:
    @pytest.mark.parametrize(
        ("masked", "expected"),
        [
            ("You're **{USERNAME}**.", f"You're **{NAME}**."),
            ("Your contact is {EMAIL}.", f"Your contact is {EMAIL}."),
            ("Call {PHONE} for support.", f"Call {PHONE} for support."),
        ],
    )
    def test_each_identity_placeholder_becomes_neutral_wording(self, masked, expected):
        assert neutralize_identity_placeholders(masked) == expected

    def test_replies_from_the_issue_no_longer_show_a_placeholder(self):
        first = "You're **{USERNAME}** (the name on record for your account)."
        second = 'Your profile lists two names, "{USERNAME} Tester" and "Quill."'

        assert neutralize_identity_placeholders(first) == f"You're **{NAME}** (the name on record for your account)."
        assert neutralize_identity_placeholders(second) == f'Your profile lists two names, "{NAME} Tester" and "Quill."'

    def test_repeated_and_mixed_placeholders_are_all_rewritten(self):
        masked = "{USERNAME}, {USERNAME}{USERNAME}: reach {EMAIL} or {PHONE}, then {EMAIL} again."

        assert neutralize_identity_placeholders(masked) == (
            f"{NAME}, {NAME}{NAME}: reach {EMAIL} or {PHONE}, then {EMAIL} again."
        )

    def test_placeholders_at_the_start_end_and_across_lines_are_rewritten(self):
        masked = "{USERNAME}\n- email: {EMAIL}\n- phone: {PHONE}"

        assert neutralize_identity_placeholders(masked) == f"{NAME}\n- email: {EMAIL}\n- phone: {PHONE}"

    def test_rewrite_is_idempotent(self):
        once = neutralize_identity_placeholders("Hi {USERNAME}, your email is {EMAIL}.")

        assert neutralize_identity_placeholders(once) == once

    def test_neutral_wording_never_reintroduces_a_placeholder_or_brace(self):
        for wording in IDENTITY_PLACEHOLDER_WORDING.values():
            assert "{" not in wording
            assert "}" not in wording


class TestNoFalseRewrites:
    @pytest.mark.parametrize(
        "text",
        [
            # Other Guardrail masks stay as the Guardrail wrote them.
            "Inbound rule IpRange: {IP_ADDRESS}",
            "Account {AWS Account ID} owns the fleet.",
            "Host {Internal Hostnames} is private.",
            # Template and code syntax the model may write on purpose.
            "aws iam get-user --user-name ${USERNAME}",
            "!Sub 'arn:aws:iam::${AWS::AccountId}:user/${USERNAME}'",
            "Helm value: {{USERNAME}}",
            "Jinja: {{ USERNAME }}",
            # Near misses that are not the Guardrail's tokens.
            "{username} {Username} {USERNAMES} {USERNAME_ID} {EMAIL_ADDRESS} {PHONE_NUMBER}",
            "{ USERNAME } and {USER NAME}",
            "USERNAME, EMAIL and PHONE without braces",
            # Fragments of a token are not a token.
            "{USER",
            "NAME}",
            "",
            "No braces at all.",
            '{"fleet": "fleet-racing-01", "status": "ACTIVE"}',
        ],
    )
    def test_text_without_a_guardrail_identity_token_is_unchanged(self, text):
        assert neutralize_identity_placeholders(text) == text

    def test_ip_placeholder_next_to_a_rewritten_one_is_kept(self):
        masked = "{USERNAME} connects from {IP_ADDRESS}."

        assert neutralize_identity_placeholders(masked) == f"{NAME} connects from {{IP_ADDRESS}}."

    def test_non_string_values_pass_through(self):
        assert neutralize_identity_placeholders(None) is None  # type: ignore[arg-type]


class _AgentResultLike:
    """The Strands ``AgentResult`` shape ``ResponseParser`` reads: a message with content blocks."""

    def __init__(self, *texts: str) -> None:
        self.message = {"role": "assistant", "content": [{"text": text} for text in texts]}


class TestSplitAcrossContentBlocks:
    @pytest.mark.parametrize(
        "blocks",
        [
            ("You're {", "USERNAME}."),
            ("You're {USER", "NAME}."),
            ("You're {USERNAME", "}."),
            ("You're ", "{", "U", "SERNAME", "}", "."),
        ],
    )
    def test_a_placeholder_split_across_blocks_is_rewritten_after_join(self, blocks):
        joined = ResponseParser.parse(_AgentResultLike(*blocks))

        assert neutralize_identity_placeholders(joined) == f"You're {NAME}."

    def test_split_blocks_with_several_placeholders(self):
        joined = ResponseParser.parse(_AgentResultLike("{USERNAME} at {EM", "AIL}; {PHO", "NE} and {IP_ADD", "RESS}"))

        assert neutralize_identity_placeholders(joined) == f"{NAME} at {EMAIL}; {PHONE} and {{IP_ADDRESS}}"


class TestGuardrailContract:
    """The rewritten tokens are exactly entities the output Guardrail anonymizes."""

    @staticmethod
    def _pii_actions() -> dict[str, str]:
        template = load_cfn_template(TEMPLATE.read_text(encoding="utf-8"))
        sensitive = template["Resources"]["GameAgentGuardrail"]["Properties"]["SensitiveInformationPolicyConfig"]
        return {entity["Type"]: entity["Action"] for entity in sensitive["PiiEntitiesConfig"]}

    def test_every_rewritten_entity_is_still_anonymized_by_the_guardrail(self):
        actions = self._pii_actions()

        for entity in IDENTITY_PLACEHOLDER_WORDING:
            assert actions.get(entity) == "ANONYMIZE", entity

    def test_only_identity_entities_are_rewritten(self):
        anonymized = {entity for entity, action in self._pii_actions().items() if action == "ANONYMIZE"}

        assert set(IDENTITY_PLACEHOLDER_WORDING) == {"USERNAME", "EMAIL", "PHONE"}
        assert anonymized - set(IDENTITY_PLACEHOLDER_WORDING) == {"IP_ADDRESS"}


@pytest.fixture
def _isolate_telemetry_guard_state():
    """Restore the content guard's process-wide state after importing agentcore_main."""
    yield from telemetry_guard_isolation()


def _verified_identity():
    # Local modules
    from runtime_identity import RuntimeIdentity

    # A unique synthetic subject per invocation keeps the per-user rate limiter out of the way.
    return RuntimeIdentity(
        subject_id=f"placeholder-test-{uuid.uuid4().hex}",
        client_id="web-client",
        groups=frozenset({"users"}),
        scopes=frozenset({"openid"}),
    )


@pytest.mark.usefixtures("_isolate_telemetry_guard_state")
class TestInvokeAgentReturnsNoIdentityPlaceholder:
    """The rewrite runs on the one string ``invoke_agent`` returns for every orchestrator reply."""

    @staticmethod
    def _invoke(orchestrator_reply) -> str:
        # Local modules
        import agentcore_main

        context = RequestContext(
            session_id="synthetic-runtime-session-0123456789abcdef0123",
            request_headers={"Authorization": "Bearer test-token"},
        )
        with (
            patch.object(agentcore_main, "run_orchestrator", return_value=orchestrator_reply),
            patch.object(agentcore_main, "ALLOW_LOCAL_IDENTITY_BYPASS", False),
            patch.object(agentcore_main, "verify_cognito_runtime_identity", return_value=_verified_identity()),
        ):
            return agentcore_main.invoke_agent({"prompt": "What is my name?"}, context=context)

    def test_model_reply_split_across_blocks_is_rewritten(self):
        reply = self._invoke(_AgentResultLike("You're **{USER", "NAME}**. Reach you at {EMAIL}."))

        assert reply == f"You're **{NAME}**. Reach you at {EMAIL}."

    def test_composed_string_reply_is_rewritten(self):
        # A composed specialist or cost answer reaches invoke_agent as a plain string.
        reply = self._invoke("## GameLift\nFleet owner: {USERNAME}\n\n## Cost\nNo report.")

        assert reply == f"## GameLift\nFleet owner: {NAME}\n\n## Cost\nNo report."

    def test_other_placeholders_and_plain_replies_are_returned_unchanged(self):
        assert self._invoke("Open {IP_ADDRESS} on UDP 7777.") == "Open {IP_ADDRESS} on UDP 7777."
        assert self._invoke("Your racing game runs on fleet-racing-01.") == "Your racing game runs on fleet-racing-01."
