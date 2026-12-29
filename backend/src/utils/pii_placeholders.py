"""Rewrite the output Guardrail's personal-identity placeholders in a final reply (#851).

The output Guardrail anonymizes ``USERNAME``, ``EMAIL``, and ``PHONE`` by
replacing the detected value with a literal ``{USERNAME}``, ``{EMAIL}``, or
``{PHONE}`` token. When the model repeats a name the user stated, the reply then
reads "You're {USERNAME}", which looks like a template bug. This module turns
those three tokens into fixed, code-owned wording after the Guardrail has run.

It only rewrites text the Guardrail already masked. It never restores, guesses,
or looks up the masked value, and it does not change what the Guardrail detects.
Every other placeholder, such as ``{IP_ADDRESS}`` or a custom-regex mask, is
left exactly as the Guardrail wrote it.

The wording says the detail was withheld rather than "your name": the same
token also appears when the Guardrail masks someone else's name or address in
an infrastructure answer (an IAM user, a notification email), so the wording
must not claim the value belongs to the person reading it.
"""

# Standard library
import re

# Guardrail PII entity type -> the wording that replaces its placeholder.
IDENTITY_PLACEHOLDER_WORDING: dict[str, str] = {
    "USERNAME": "(name withheld)",
    "EMAIL": "(email withheld)",
    "PHONE": "(phone number withheld)",
}

# Exactly ``{USERNAME}``, ``{EMAIL}`` or ``{PHONE}``. The guards skip code and
# template syntax the model may write on purpose: ``${USERNAME}`` (shell,
# CloudFormation ``!Sub``) and ``{{USERNAME}}`` (Jinja, Go and Helm templates).
_IDENTITY_PLACEHOLDER = re.compile(
    r"(?<![${])\{(" + "|".join(IDENTITY_PLACEHOLDER_WORDING) + r")\}(?!\})",
)


def neutralize_identity_placeholders(text: str) -> str:
    """Return ``text`` with each Guardrail identity placeholder replaced by neutral wording.

    Apply it to the complete reply, after every content block has been joined,
    so a placeholder split across blocks is still a whole token here.
    """
    if not isinstance(text, str) or "{" not in text:
        return text
    return _IDENTITY_PLACEHOLDER.sub(lambda match: IDENTITY_PLACEHOLDER_WORDING[match.group(1)], text)
