"""Guard the docutils override: awscli declares docutils<=0.19 but runs with a newer release.

These tests drive awscli's own help pipeline (reST generation through bcdoc, then the
docutils manpage writer used on POSIX and awscli's TextWriter used on Windows) and the
AWS API MCP server's help tool, so a docutils release that breaks either fails here.
"""

# Standard library
import unittest

# Third-party packages
import docutils
from awscli import help as awscli_help
from awscli.clidriver import create_clidriver
from awslabs.aws_api_mcp_server.core.common.help_command import generate_help_document
from docutils.core import publish_string
from docutils.writers import manpage

SERVICE = "ec2"
OPERATION = "run-instances"


def _operation_help_rst() -> str:
    """Generate the reST that `aws ec2 run-instances help` would render."""
    driver = create_clidriver()
    service = driver._get_command_table()[SERVICE]
    help_command = service._get_command_table()[OPERATION].create_help_command()
    handler = help_command.EventHandlerClass(help_command)
    try:
        awscli_help.docevents.generate_events(help_command.session, help_command)
        return help_command.doc.getvalue().decode("utf-8")
    finally:
        handler.unregister()


class AwsCliDocutilsCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rst = _operation_help_rst()

    def test_locked_docutils_is_the_patched_series(self) -> None:
        major, minor = (int(part) for part in docutils.__version__.split(".")[:2])
        self.assertGreaterEqual((major, minor), (0, 23))

    def test_awscli_generates_operation_help_source(self) -> None:
        self.assertIn(OPERATION, self.rst)
        self.assertIn("--image-id", self.rst)

    def test_posix_manpage_writer_renders_awscli_help(self) -> None:
        rendered = publish_string(
            self.rst,
            writer=manpage.Writer(),
            settings_overrides=awscli_help.PagingHelpRenderer._DEFAULT_DOCUTILS_SETTINGS_OVERRIDES,
        )
        self.assertIn(b".TH", rendered)
        self.assertIn(b"image\\-id", rendered)

    def test_windows_text_writer_renders_awscli_help(self) -> None:
        rendered = awscli_help.WindowsHelpRenderer()._convert_doc_content(self.rst)
        self.assertIn(b"--image-id", rendered)
        self.assertGreater(len(rendered), 1000)

    def test_aws_api_mcp_server_help_tool_documents_an_operation(self) -> None:
        document = generate_help_document(SERVICE, OPERATION)
        self.assertIsNotNone(document)
        assert document is not None
        self.assertEqual(document["command"], f"aws {SERVICE} {OPERATION}")
        self.assertTrue(document["description"])
        self.assertIn("--image-id", document["parameters"]["image-id"])
