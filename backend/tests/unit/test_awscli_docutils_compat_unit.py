"""Guard the docutils override: awscli declares docutils<=0.19 but runs with a newer release."""

# Standard library
import unittest

# Third-party packages
from docutils.core import publish_string
from docutils.writers import manpage

# Local modules
import awscli.help  # noqa: F401  (imports docutils at startup, as the AWS API MCP server does)


class AwsCliDocutilsCompatibilityTests(unittest.TestCase):
    def test_awscli_help_document_renders_with_the_locked_docutils(self) -> None:
        source = "Title\n=====\n\nA paragraph with ``literal`` text.\n\n* first\n* second\n"
        rendered = publish_string(
            source,
            writer=manpage.Writer(),
            settings_overrides={"report_level": 5, "halt_level": 5},
        )
        self.assertIn(b"literal", rendered)
        self.assertIn(b"first", rendered)

    def test_awscli_help_module_exposes_its_docutils_renderer(self) -> None:
        self.assertTrue(callable(awscli.help.publish_string))
