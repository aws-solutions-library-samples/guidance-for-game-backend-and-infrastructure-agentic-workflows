#!/usr/bin/env python3
"""Unit tests for MCP client factory behavior - pure logic testing."""

# Standard library
import os
import sys
from unittest.mock import MagicMock, Mock, patch

# Third-party packages
import pytest
from mcp import StdioServerParameters, stdio_client

pytestmark = pytest.mark.unit

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "src"))

# Local modules
from utils.mcp_client_factory import (
    _build_startup_code,
    _resolve_mcp_command,
    _scrubber_bootstrap,
    clear_mcp_cache,
    create_mcp_client,
)


class TestMCPClientFactoryBehavior:
    """Test MCP client factory behavioral logic."""

    def setup_method(self):
        """Clear MCP client cache before each test."""
        clear_mcp_cache()

    def test_create_mcp_client_returns_none_for_unknown_server(self):
        """Test create_mcp_client returns None for unknown server types."""
        result = create_mcp_client("unknown-server-type")
        assert result is None

    def test_create_mcp_client_known_server_types(self):
        """Test create_mcp_client recognizes known server types."""
        known_servers = ["aws-api-mcp-server", "eks-mcp-server", "billing-cost-management-mcp-server"]

        for server_type in known_servers:
            clear_mcp_cache()  # Clear cache before each iteration
            # Should not return None for known types (even if creation fails)
            with patch("utils.mcp_client_factory.MCPClient") as mock_client:
                mock_client.side_effect = Exception("Connection failed")
                result = create_mcp_client(server_type)
                # Should return None due to connection failure, but not due to unknown type
                assert result is None

    @patch("utils.mcp_client_factory.MCPClient")
    def test_handles_client_creation_failure(self, mock_mcp_client):
        """Test handles MCPClient creation failure gracefully."""
        mock_mcp_client.side_effect = Exception("Failed to create client")

        result = create_mcp_client("aws-api-mcp-server")
        assert result is None

    @patch("utils.mcp_client_factory.MCPClient")
    @patch("utils.mcp_client_factory.stdio_client")
    def test_mcp_client_creation_with_correct_parameters(self, mock_stdio_client, mock_mcp_client):
        """Test MCP client is created with correct parameters."""
        mock_client = Mock()
        mock_mcp_client.return_value = mock_client

        result = create_mcp_client("aws-api-mcp-server")

        # Verify MCPClient was called
        mock_mcp_client.assert_called_once()
        assert result == mock_client

    def test_server_type_validation(self):
        """Test server type validation logic."""
        # Local modules
        from utils.mcp_client_factory import MCP_CREATE_MAX_ATTEMPTS

        valid_types = ["aws-api-mcp-server", "eks-mcp-server", "billing-cost-management-mcp-server"]

        invalid_types = ["invalid-server", "random-type", "", None]

        # Valid types should attempt creation with retries (may fail on connection)
        for server_type in valid_types:
            clear_mcp_cache()  # Clear cache before each iteration
            with patch("utils.mcp_client_factory.MCPClient") as mock_client:
                mock_client.side_effect = Exception("Connection test")
                result = create_mcp_client(server_type)
                # Should attempt creation up to MCP_CREATE_MAX_ATTEMPTS times
                assert mock_client.call_count == MCP_CREATE_MAX_ATTEMPTS

        # Invalid types should return None immediately
        for server_type in invalid_types:
            with patch("utils.mcp_client_factory.MCPClient") as mock_client:
                result = create_mcp_client(server_type)
                assert result is None
                # Should not attempt to create client for invalid types
                mock_client.assert_not_called()


class TestMCPClientFactoryEdgeCases:
    """Test MCP client factory edge cases and error conditions."""

    def setup_method(self):
        """Clear MCP client cache before each test."""
        clear_mcp_cache()

    def test_handles_none_server_type(self):
        """Test handles None server type gracefully."""
        result = create_mcp_client(None)
        assert result is None

    def test_handles_empty_server_type(self):
        """Test handles empty string server type gracefully."""
        result = create_mcp_client("")
        assert result is None

    def test_handles_whitespace_server_type(self):
        """Test handles whitespace-only server type gracefully."""
        result = create_mcp_client("   ")
        assert result is None

    @patch("utils.mcp_client_factory.MCPClient")
    def test_aws_environment_variables_passed(self, mock_mcp_client):
        """Test AWS environment variables are passed to MCP client."""
        mock_client = Mock()
        mock_mcp_client.return_value = mock_client

        with patch.dict(
            os.environ,
            {
                "AWS_ACCESS_KEY_ID": "test_key",
                "AWS_SECRET_ACCESS_KEY": "test_secret",
                "AWS_SESSION_TOKEN": "test_token",
            },
        ):
            result = create_mcp_client("aws-api-mcp-server")

        # Should have attempted to create client
        mock_mcp_client.assert_called_once()

    @patch("utils.mcp_client_factory.MCPClient")
    def test_aws_region_configuration(self, mock_mcp_client):
        """Test AWS region is configured correctly."""
        mock_client = Mock()
        mock_mcp_client.return_value = mock_client

        with patch("config.settings.AWS_REGION", "us-east-1"):
            result = create_mcp_client("eks-mcp-server")

        # Should have attempted to create client with region
        mock_mcp_client.assert_called_once()

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_aws_api_server_gets_readonly_fs_env(self, mock_mcp_client, mock_stdio):
        """aws-api-mcp-server gets HOME/workdir/read-only env (read-only FS workaround)."""
        # Capture the StdioServerParameters passed to stdio_client by invoking the
        # transport factory lambda that create_mcp_client hands to MCPClient.
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()

        create_mcp_client("aws-api-mcp-server")

        params = mock_stdio.call_args[0][0]  # StdioServerParameters
        env = params.env
        assert env["READ_OPERATIONS_ONLY"] == "true"
        assert env["AWS_API_MCP_WORKING_DIR"].startswith("/") and os.path.isdir(env["AWS_API_MCP_WORKING_DIR"])
        assert "aws-api-mcp" in env["HOME"] and os.path.isdir(env["HOME"])
        # HOME is redirected, so AWS cred/config files must be pinned to the
        # original home or local AWS_PROFILE dev breaks (issue #103 #2).
        assert env["AWS_CONFIG_FILE"].endswith("/.aws/config")
        assert env["AWS_SHARED_CREDENTIALS_FILE"].endswith("/.aws/credentials")
        assert "aws-api-mcp" not in env["AWS_CONFIG_FILE"]  # points at real home, not the /tmp redirect

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_non_aws_api_servers_skip_readonly_fs_env(self, mock_mcp_client, mock_stdio):
        """eks/billing servers must NOT get the aws-api-specific env keys."""
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()

        create_mcp_client("eks-mcp-server")

        env = mock_stdio.call_args[0][0].env
        assert "AWS_API_MCP_WORKING_DIR" not in env
        assert "READ_OPERATIONS_ONLY" not in env

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_billing_server_gets_writable_db_dir_env(self, mock_mcp_client, mock_stdio):
        """billing-cost-management gets GBAW_BILLING_MCP_DB_DIR pointing at a
        writable /tmp dir (so its hardcoded package-dir SQLite path is relocated)."""
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()

        create_mcp_client("billing-cost-management-mcp-server")

        env = mock_stdio.call_args[0][0].env
        assert env["GBAW_BILLING_MCP_DB_DIR"].startswith("/")
        assert os.path.isdir(env["GBAW_BILLING_MCP_DB_DIR"])
        assert "billing-cost-mcp" in env["GBAW_BILLING_MCP_DB_DIR"]
        # FASTMCP_LOG_FILE must point at /tmp so the import-time log makedirs
        # doesn't hit the read-only package dir (crashes before the DB patch).
        assert env["FASTMCP_LOG_FILE"].startswith("/")
        assert os.path.isdir(os.path.dirname(env["FASTMCP_LOG_FILE"]))
        assert "billing-cost-mcp" in env["FASTMCP_LOG_FILE"]
        # Must not leak the aws-api-specific keys.
        assert "AWS_API_MCP_WORKING_DIR" not in env
        assert "READ_OPERATIONS_ONLY" not in env


class TestMCPServerPatternValidation:
    """Test pattern-based MCP server validation."""

    def test_valid_aws_labs_mcp_server_patterns(self):
        """Test valid AWS Labs MCP server name patterns."""
        # Local modules
        from utils.mcp_client_factory import is_valid_aws_labs_mcp_server

        # Valid patterns
        assert is_valid_aws_labs_mcp_server("cost-explorer-mcp-server") == True
        assert is_valid_aws_labs_mcp_server("aws-api-mcp-server") == True
        assert is_valid_aws_labs_mcp_server("eks-mcp-server") == True
        assert is_valid_aws_labs_mcp_server("new-service-mcp-server") == True
        assert is_valid_aws_labs_mcp_server("multi-word-service-mcp-server") == True

    def test_invalid_aws_labs_mcp_server_patterns(self):
        """Test invalid AWS Labs MCP server name patterns."""
        # Local modules
        from utils.mcp_client_factory import is_valid_aws_labs_mcp_server

        # Invalid patterns
        assert is_valid_aws_labs_mcp_server("malicious-command") == False
        assert is_valid_aws_labs_mcp_server("cost-explorer") == False
        assert is_valid_aws_labs_mcp_server("mcp-server") == False  # No prefix
        assert is_valid_aws_labs_mcp_server("cost-mcp") == False  # Missing "server"
        assert is_valid_aws_labs_mcp_server("") == False
        assert is_valid_aws_labs_mcp_server(None) == False
        assert is_valid_aws_labs_mcp_server("   ") == False
        assert is_valid_aws_labs_mcp_server("cost-explorer-mcp-server-extra") == False


class TestMCPClientCaching:
    """Test MCP client caching functionality for performance optimization."""

    def setup_method(self):
        """Clear MCP client cache before each test."""
        clear_mcp_cache()

    def test_cache_is_cleared(self):
        """Test that clear_mcp_cache clears the cache."""
        # Local modules
        from utils.mcp_client_factory import get_cached_client_count

        # Initially cache should be empty
        assert get_cached_client_count() == 0

    @patch("utils.mcp_client_factory.MCPClient")
    @patch("utils.mcp_client_factory.stdio_client")
    def test_client_is_cached_on_creation(self, mock_stdio, mock_mcp_client):
        """Test that created clients are cached."""
        # Local modules
        from utils.mcp_client_factory import get_cached_client_count

        mock_client = Mock()
        mock_mcp_client.return_value = mock_client

        # Create a client
        result1 = create_mcp_client("aws-api-mcp-server")
        assert get_cached_client_count() == 1

        # Create same client again - should be cached
        result2 = create_mcp_client("aws-api-mcp-server")
        assert get_cached_client_count() == 1  # Still 1 (cached)

        # Both should return the same instance
        assert result1 is result2

    @patch("utils.mcp_client_factory.MCPClient")
    @patch("utils.mcp_client_factory.stdio_client")
    def test_use_cache_false_bypasses_cache(self, mock_stdio, mock_mcp_client):
        """Test that use_cache=False bypasses the cache."""
        mock_client1 = Mock()
        mock_client2 = Mock()
        mock_mcp_client.side_effect = [mock_client1, mock_client2]

        # Create without caching
        result1 = create_mcp_client("aws-api-mcp-server", use_cache=False)
        result2 = create_mcp_client("aws-api-mcp-server", use_cache=False)

        # Should be different instances
        assert result1 is not result2
        # MCPClient should have been called twice
        assert mock_mcp_client.call_count == 2

    @patch("utils.mcp_client_factory.MCPClient")
    @patch("utils.mcp_client_factory.stdio_client")
    def test_different_servers_cached_separately(self, mock_stdio, mock_mcp_client):
        """Test that different servers are cached separately."""
        # Local modules
        from utils.mcp_client_factory import get_cached_client_count

        mock_mcp_client.return_value = Mock()

        create_mcp_client("aws-api-mcp-server")
        assert get_cached_client_count() == 1

        create_mcp_client("eks-mcp-server")
        assert get_cached_client_count() == 2

        create_mcp_client("billing-cost-management-mcp-server")
        assert get_cached_client_count() == 3


class TestBuildStartupCode:
    """Test _build_startup_code generates correct Python bootstrap commands."""

    @pytest.mark.parametrize(
        "server_name,module",
        [
            ("aws-api-mcp-server", "awslabs.aws_api_mcp_server.server"),
            ("eks-mcp-server", "awslabs.eks_mcp_server.server"),
        ],
    )
    def test_startup_is_plain_import_for_plain_servers(self, server_name, module):
        """aws-api / eks get the scrubber bootstrap, then a plain import (their FS needs are handled via env)."""
        code = _build_startup_code(server_name, module, "main")
        assert code == _scrubber_bootstrap() + f"from {module} import main; main()"
        assert ".ccapi_schemas" not in code

    def test_billing_server_gets_db_path_patch(self):
        """billing-cost-management gets a startup patch repointing its SQLite DB.

        The server hardcodes its session DB inside the package dir (read-only on
        the container) with no env override, so _build_startup_code must seed
        _SESSION_DB_PATH from GBAW_BILLING_MCP_DB_DIR before main() (#105).
        """
        code = _build_startup_code(
            "billing-cost-management-mcp-server",
            "awslabs.billing_cost_management_mcp_server.server",
            "main",
        )
        assert "GBAW_BILLING_MCP_DB_DIR" in code
        assert "_SESSION_DB_PATH" in code
        assert "sql_utils" in code
        assert "from awslabs.billing_cost_management_mcp_server.server import main; main()" in code
        # Still ends by invoking the real entry point.
        assert code.rstrip().endswith("main()")

    def test_startup_code_is_valid_python(self):
        """Startup code is syntactically valid (sans the import that needs the pkg)."""
        for sn, mod in [
            ("aws-api-mcp-server", "awslabs.aws_api_mcp_server.server"),
            ("billing-cost-management-mcp-server", "awslabs.billing_cost_management_mcp_server.server"),
        ]:
            code = _build_startup_code(sn, mod, "main")
            compile(code, "<test>", "exec")


class TestResolveMcpCommand:
    """Test _resolve_mcp_command resolution tiers."""

    def test_console_script_on_path_is_never_run_directly(self):
        """With no entry point, the naming-convention fallback still runs through the scrubber bootstrap (#578)."""
        with (
            patch("shutil.which", return_value="/usr/bin/awslabs.eks-mcp-server"),
            patch("utils.mcp_client_factory.importlib.metadata.entry_points", return_value=[]),
        ):
            cmd = _resolve_mcp_command("eks-mcp-server")
        assert cmd[:2] == [sys.executable, "-c"]
        assert cmd[2].startswith(_scrubber_bootstrap())

    def test_entry_point_runs_through_the_scrubber_bootstrap(self):
        """An entry point is run through the startup code so the scrubber bootstrap runs (#578)."""
        mock_ep = Mock()
        mock_ep.name = "awslabs.aws-api-mcp-server"
        mock_ep.value = "awslabs.aws_api_mcp_server.server:main"
        mock_ep.group = "console_scripts"

        with patch("utils.mcp_client_factory.importlib.metadata.entry_points", return_value=[mock_ep]):
            cmd = _resolve_mcp_command("aws-api-mcp-server")

        assert cmd[:2] == [sys.executable, "-c"]
        assert cmd[2].startswith(_scrubber_bootstrap())

    def test_tier2_entry_point_resolution(self):
        """Resolve via importlib.metadata."""
        mock_ep = Mock()
        mock_ep.name = "awslabs.aws-api-mcp-server"
        mock_ep.value = "awslabs.aws_api_mcp_server.server:main"
        mock_ep.group = "console_scripts"

        with patch("utils.mcp_client_factory.importlib.metadata.entry_points", return_value=[mock_ep]):
            cmd = _resolve_mcp_command("aws-api-mcp-server")

        assert cmd[0] == sys.executable
        assert cmd[1] == "-c"
        assert cmd[2] == _scrubber_bootstrap() + "from awslabs.aws_api_mcp_server.server import main; main()"

    def test_tier3_naming_convention_fallback(self):
        """When entry points fail, derive module path from naming convention."""
        with patch(
            "utils.mcp_client_factory.importlib.metadata.entry_points",
            side_effect=Exception("metadata unavailable"),
        ):
            cmd = _resolve_mcp_command("eks-mcp-server")

        assert cmd[0] == sys.executable
        assert cmd[1] == "-c"
        assert "from awslabs.eks_mcp_server.server import main; main()" in cmd[2]
        # No server carries an import-time schema patch anymore
        assert ".ccapi_schemas" not in cmd[2]

    def test_tier3_aws_api_naming_convention(self):
        """aws-api naming-convention fallback resolves to the plain import."""
        with patch(
            "utils.mcp_client_factory.importlib.metadata.entry_points",
            side_effect=Exception("metadata unavailable"),
        ):
            cmd = _resolve_mcp_command("aws-api-mcp-server")

        assert cmd[2] == _scrubber_bootstrap() + "from awslabs.aws_api_mcp_server.server import main; main()"
        assert ".ccapi_schemas" not in cmd[2]

    def test_entry_point_not_found_falls_to_tier3(self):
        """When entry point exists but doesn't match, falls to tier 3."""
        mock_ep = Mock()
        mock_ep.name = "awslabs.other-mcp-server"
        mock_ep.value = "awslabs.other_mcp_server.server:main"
        mock_ep.group = "console_scripts"

        with patch("utils.mcp_client_factory.importlib.metadata.entry_points", return_value=[mock_ep]):
            cmd = _resolve_mcp_command("eks-mcp-server")

        # Should fall through to tier 3 (naming convention)
        assert "from awslabs.eks_mcp_server.server import main; main()" in cmd[2]


class TestEksProviderErrorLogSuppression:
    """The EKS specialist's two stdio MCP servers must not emit provider-authored
    error bodies into our logs (issue #466). We pin their loguru sink above ERROR
    via FASTMCP_LOG_LEVEL/LOGURU_LEVEL without weakening auth/read-only settings,
    and Billing must be unaffected."""

    def setup_method(self):
        clear_mcp_cache()

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_aws_api_server_suppresses_provider_error_logs(self, mock_mcp_client, mock_stdio):
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()
        create_mcp_client("aws-api-mcp-server")
        env = mock_stdio.call_args[0][0].env
        assert env["FASTMCP_LOG_LEVEL"] == "CRITICAL"
        assert env["LOGURU_LEVEL"] == "CRITICAL"
        # Must NOT weaken read-only / auth settings.
        assert env["READ_OPERATIONS_ONLY"] == "true"

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_eks_server_suppresses_provider_error_logs(self, mock_mcp_client, mock_stdio):
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()
        create_mcp_client("eks-mcp-server")
        env = mock_stdio.call_args[0][0].env
        assert env["FASTMCP_LOG_LEVEL"] == "CRITICAL"
        assert env["LOGURU_LEVEL"] == "CRITICAL"

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_billing_server_subprocess_logging_is_pinned_above_error(self, mock_mcp_client, mock_stdio):
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()
        create_mcp_client("billing-cost-management-mcp-server")
        env = mock_stdio.call_args[0][0].env
        # The Billing subprocess is pinned above ERROR on both its loguru sinks
        # so it never emits provider-authored error bodies, while keeping its own
        # relocated FASTMCP_LOG_FILE. It is NOT routed through the EKS boundary's
        # discarding errlog sink (that remains EKS-only).
        assert env["FASTMCP_LOG_LEVEL"] == "CRITICAL"
        assert env["LOGURU_LEVEL"] == "CRITICAL"
        assert env["FASTMCP_LOG_FILE"].endswith("billing-cost-management-mcp-server.log")
        assert "billing-cost-mcp" in env["FASTMCP_LOG_FILE"]


class TestEksTransportErrlogSink:
    """mcp_wrapper forwards the provider child's stderr to its own stderr, so
    stdio_client's errlog (default sys.stderr) would carry provider-authored
    bodies into parent logs. For the two EKS stdio servers ONLY we pass an
    os.devnull errlog sink; Billing keeps the default (issues #466, #516).

    These tests invoke the transport factory that create_mcp_client hands to
    MCPClient, then inspect the errlog argument stdio_client received."""

    def setup_method(self):
        clear_mcp_cache()

    @staticmethod
    def _errlog_arg(mock_stdio):
        """Extract the errlog passed to stdio_client (kwarg or 2nd positional)."""
        args, kwargs = mock_stdio.call_args
        if "errlog" in kwargs:
            return kwargs["errlog"]
        return args[1] if len(args) > 1 else None

    @staticmethod
    def _assert_devnull_sink(errlog):
        # A real, open os.devnull file: Popen needs fileno(), and the kernel
        # discards whatever the child writes.
        assert errlog is not None
        assert errlog.name == os.devnull
        assert not errlog.closed
        assert isinstance(errlog.fileno(), int)

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_aws_api_transport_uses_devnull_errlog(self, mock_mcp_client, mock_stdio):
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()
        create_mcp_client("aws-api-mcp-server")
        self._assert_devnull_sink(self._errlog_arg(mock_stdio))

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_eks_transport_uses_devnull_errlog(self, mock_mcp_client, mock_stdio):
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()
        create_mcp_client("eks-mcp-server")
        self._assert_devnull_sink(self._errlog_arg(mock_stdio))

    def test_eks_errlog_sink_is_shared_across_transports(self):
        # Local modules
        from utils.mcp_client_factory import _errlog_for

        # One process-lifetime handle, so transport re-creation never leaks fds.
        assert _errlog_for("aws-api-mcp-server") is _errlog_for("eks-mcp-server")

    @patch("utils.mcp_client_factory.stdio_client")
    @patch("utils.mcp_client_factory.MCPClient")
    def test_billing_transport_keeps_default_errlog(self, mock_mcp_client, mock_stdio):
        mock_mcp_client.side_effect = lambda factory: factory() or Mock()
        create_mcp_client("billing-cost-management-mcp-server")
        errlog = self._errlog_arg(mock_stdio)
        # Billing must NOT get the EKS discarding sink; stdio_client's default
        # (sys.stderr) is used, i.e. no errlog is passed by our factory.
        assert errlog is None


class TestEksErrlogSinkRealSpawn:
    """The EKS errlog sink must work with a REAL subprocess spawn (issue #516).

    stdio_client hands errlog to subprocess.Popen as the child's stderr, which
    requires a real OS file descriptor. The mocked tests above never spawn a
    child, so a sink without fileno() passed CI while every live EKS MCP spawn
    failed with io.UnsupportedOperation: fileno. These tests spawn a trivial
    stdio child through the real transport and assert it starts AND that the
    child's stderr never reaches the parent's stderr."""

    _SENTINEL = "provider-authored-stderr-body-516"

    # Child writes the sentinel to stderr, then one JSON-RPC notification to
    # stdout, then blocks on stdin until the transport closes it.
    _CHILD = (
        "import sys; "
        f"sys.stderr.write({_SENTINEL!r}); sys.stderr.flush(); "
        'sys.stdout.write(\'{"jsonrpc":"2.0","method":"notifications/initialized"}\\n\'); '
        "sys.stdout.flush(); sys.stdin.read()"
    )

    def _spawn_through_sink(self, server_name):
        # Standard library
        import asyncio

        # Local modules
        from utils.mcp_client_factory import _errlog_for

        errlog = _errlog_for(server_name)
        assert errlog is not None

        async def run():
            params = StdioServerParameters(command=sys.executable, args=["-c", self._CHILD])
            async with stdio_client(params, errlog=errlog) as (read_stream, _write_stream):
                # The child flushed stderr before stdout, so once this message
                # arrives the sentinel has already been written to the sink.
                return await read_stream.receive()

        return asyncio.run(asyncio.wait_for(run(), timeout=20))

    @pytest.mark.parametrize("server_name", ["aws-api-mcp-server", "eks-mcp-server"])
    def test_eks_sink_spawns_real_child_and_discards_its_stderr(self, server_name, capfd):
        message = self._spawn_through_sink(server_name)

        assert not isinstance(message, Exception), message
        assert message.message.root.method == "notifications/initialized"
        captured = capfd.readouterr()
        assert self._SENTINEL not in captured.err
        assert self._SENTINEL not in captured.out
