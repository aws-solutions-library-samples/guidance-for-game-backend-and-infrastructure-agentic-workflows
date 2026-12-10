"""
MCP Client Factory - Uses pre-installed AWS Labs MCP servers

Strands handles MCP client connection lifecycles via stdio transport.
AWS Labs MCP servers are pre-installed Python packages for maximum performance.

Note: AWS Labs MCP servers print diagnostic messages to stdout on startup,
which breaks JSON-RPC. We use a wrapper to filter non-JSON output to stderr.

Performance Optimization:
- MCP clients are cached at module level to avoid recreation overhead
- Cache is reused across specialist agent calls within the same process
- Reduces multi-agent query latency by ~100-400ms per cached client
"""

# Standard library
import importlib.metadata
import os
import subprocess
import sys
import sysconfig
import threading
import time
from typing import Dict, List, Optional, TextIO, Tuple

# Third-party packages
from mcp import StdioServerParameters, stdio_client

# MCPTransport is re-exported from the package root (strands.tools.mcp.__all__),
# so import it there rather than the internal mcp_types implementation module to
# avoid a runtime dependency on the package's internal layout.
from strands.tools.mcp import MCPClient, MCPTransport

# Local modules
from config.settings import AWS_REGION, RETRY_MAX_ATTEMPTS
from utils.logger import logger

# MCP client creation retries (fewer than general RETRY_MAX_ATTEMPTS since
# each attempt involves spawning a subprocess via stdio).
MCP_CREATE_MAX_ATTEMPTS = min(RETRY_MAX_ATTEMPTS, 2)
MCP_CREATE_RETRY_DELAY = 1.0  # seconds between attempts

# EKS specialist's two stdio MCP servers whose handlers log provider-/Kubernetes-
# authored error bodies at ERROR. We pin their loguru sink above ERROR so those
# bodies never reach our logs (issue #466). Billing is deliberately excluded — it
# manages its own FASTMCP_LOG_FILE and is unrelated to the EKS boundary.
_EKS_LOG_SUPPRESSED_SERVERS = frozenset({"aws-api-mcp-server", "eks-mcp-server"})


# ``mcp.stdio_client(server, errlog=...)`` wires the child transport's stderr to
# ``errlog`` (default ``sys.stderr``). ``mcp_wrapper.py`` forwards the provider
# child's stderr to its own stderr, so provider-/Kubernetes-authored error BODIES
# would otherwise reach the parent logs. For the two EKS stdio servers ONLY we
# pass an ``os.devnull`` handle so the kernel discards that stderr. The sink must
# be a real file: stdio_client passes errlog to subprocess.Popen, which calls
# ``fileno()`` (a pure-Python sink fails every spawn, issue #516). One handle is
# shared for the process lifetime, so transport re-creation never leaks fds. The
# ``FASTMCP_LOG_LEVEL=CRITICAL`` env pin remains as defense in depth.
_devnull_errlog: Optional[TextIO] = None
_devnull_errlog_lock = threading.Lock()


def _devnull_errlog_sink() -> TextIO:
    """Return the shared, process-lifetime ``os.devnull`` errlog handle."""
    global _devnull_errlog
    with _devnull_errlog_lock:
        if _devnull_errlog is None or _devnull_errlog.closed:
            _devnull_errlog = open(os.devnull, "w", encoding="utf-8")
        return _devnull_errlog


def _errlog_for(server_name: str) -> Optional[TextIO]:
    """Return the discarding errlog sink for the two EKS stdio servers, else None
    (meaning: use stdio_client's default of sys.stderr, e.g. for Billing)."""
    if server_name in _EKS_LOG_SUPPRESSED_SERVERS:
        return _devnull_errlog_sink()
    return None


# MCP servers run as subprocesses of this interpreter. On the AgentCore Python
# runtime, ``sys.executable`` can be a binary that cannot start on its own: the
# runtime launches it with a private shared-library search path (for its
# ``libpython`` and libraries such as ``libffi``), but that path is not in the
# environment the process passes on. A child started from ``sys.executable``
# then fails with "error while loading shared libraries: libpython3.13.so.1.0",
# or later with "ImportError: libffi.so.6", and every stdio MCP server exits
# before it answers ``initialize``. ``_subprocess_interpreter`` probes the
# candidate launch paths once per process and uses the first one that starts the
# same Python and can load the extension modules that need shared libraries.
_INTERPRETER_PROBE_TIMEOUT_SECONDS = 10
# ctypes needs libffi and ssl needs the TLS library, so a launch path that only
# finds libpython fails this probe instead of failing later inside a server.
# Both prefixes are printed: ``base_prefix`` pins the installation and version,
# ``prefix`` pins the ``site-packages`` the subprocess imports from, which a venv
# interpreter of the same installation does not share.
_INTERPRETER_PROBE_CODE = (
    "import sys, ctypes, ssl; print(sys.base_prefix); print(sys.prefix); print('%d.%d' % sys.version_info[:2])"
)
# The probe runs the candidate with ``-I`` (no PYTHON* environment, no user
# site-packages) but NOT ``-S``: ``site`` is what applies a venv's ``pyvenv.cfg``,
# so under ``-S`` a venv interpreter reports its base installation as
# ``sys.prefix`` and the check above could never fail. Importing ``site`` costs
# about 2ms per candidate (a 31.7ms probe became 34.0ms against this repo's 418
# installed packages) and runs no code the servers would not run anyway: they are
# started as ``[interpreter, "-c", code]``, with ``site`` enabled, so the probe
# exercises the startup path it is there to validate.
_INTERPRETER_PROBE_ARGS = ("-I", "-c", _INTERPRETER_PROBE_CODE)
# A failed candidate's own output is the only evidence of why it failed, so a
# bounded single-line excerpt of it goes to the debug line and, when every
# candidate fails, to the warning as well: the hosted runtime logs at INFO
# (``settings.LOG_LEVEL`` defaults to it and the deploy scripts leave it there),
# so a reason only at debug never reaches its logs. That warning is emitted once
# per process and holds at most five reasons, one per candidate. The excerpt is
# the child's output only, never the environment it was given, so a private
# search path or a credential in that environment cannot reach the logs
# through it.
_PROBE_OUTPUT_EXCERPT_CHARS = 500
# Directories the dynamic loader searches by default; they never need adding.
_DEFAULT_LIBRARY_DIRS = frozenset({"/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/local/lib"})
_subprocess_interpreter_choice: Optional[Tuple[str, Dict[str, str]]] = None
_subprocess_interpreter_lock = threading.Lock()


def _libpython_dirs() -> List[str]:
    """Directories that hold this interpreter's shared ``libpython``, if it uses one."""
    soname = sysconfig.get_config_var("INSTSONAME")
    if not sysconfig.get_config_var("Py_ENABLE_SHARED") or not isinstance(soname, str) or not soname:
        return []
    candidates = [
        sysconfig.get_config_var("LIBDIR"),
        os.path.join(sys.base_prefix, "lib"),
        os.path.join(sys.base_exec_prefix, "lib"),
    ]
    found: List[str] = []
    for directory in candidates:
        if isinstance(directory, str) and directory not in found and os.path.isfile(os.path.join(directory, soname)):
            found.append(directory)
    return found


def _loaded_library_dirs(maps_path: str = "/proc/self/maps") -> List[str]:
    """Directories of the shared libraries (``lib*.so*``) this process has loaded.

    Read from ``/proc/self/maps`` on Linux; empty elsewhere. These are the
    directories the runtime's private search path resolved, so a child given
    them on ``LD_LIBRARY_PATH`` can load the same libraries.
    """
    found: List[str] = []
    try:
        with open(maps_path, encoding="utf-8", errors="replace") as maps:
            for line in maps:
                fields = line.split(None, 5)
                if len(fields) < 6:
                    continue
                path = fields[5].strip()
                name = os.path.basename(path)
                if not path.startswith("/") or not name.startswith("lib") or ".so" not in name:
                    continue
                directory = os.path.dirname(path)
                if directory not in found and directory not in _DEFAULT_LIBRARY_DIRS:
                    found.append(directory)
    except OSError:
        return []
    return found


def _library_search_dirs() -> List[str]:
    """``libpython``'s directory first, then the other loaded-library directories."""
    ordered: List[str] = []
    for directory in _libpython_dirs() + _loaded_library_dirs():
        if directory not in ordered:
            ordered.append(directory)
    return ordered


def _interpreter_candidates() -> List[Tuple[str, str, Dict[str, str]]]:
    """Return ``(strategy, executable, extra_env)`` launch candidates, most direct first."""
    executable = sys.executable
    candidates: List[Tuple[str, str, Dict[str, str]]] = [("sys.executable", executable, {})]
    # A launcher next to a ``real`` directory (``bin/python3.13`` for ``bin/real/python3.13``).
    parent = os.path.dirname(executable)
    if os.path.basename(parent) == "real":
        sibling = os.path.join(os.path.dirname(parent), os.path.basename(executable))
        if os.path.isfile(sibling) and os.access(sibling, os.X_OK):
            candidates.append(("launcher", sibling, {}))
    library_dirs = _library_search_dirs()
    if library_dirs:
        existing = os.environ.get("LD_LIBRARY_PATH", "")
        library_path = os.pathsep.join(library_dirs + ([existing] if existing else []))
        candidates.append(("sys.executable+LD_LIBRARY_PATH", executable, {"LD_LIBRARY_PATH": library_path}))
    # This installation's own scripts directory, NOT ``$PATH``: a ``$PATH`` lookup
    # resolves whatever interpreter the environment points at, and the probe hands
    # the candidate the parent environment before it is validated.
    scripts_dir = sysconfig.get_path("scripts")
    seen = {path for _, path, candidate_env in candidates if not candidate_env}
    for name in (f"python{sys.version_info[0]}.{sys.version_info[1]}", f"python{sys.version_info[0]}"):
        found = os.path.join(scripts_dir, name)
        if found not in seen and os.path.isfile(found) and os.access(found, os.X_OK):
            seen.add(found)
            candidates.append((f"scripts {name}", found, {}))
    return candidates


def _probe_excerpt(text: str) -> str:
    """``text`` as one bounded line, for a debug log (see ``_PROBE_OUTPUT_EXCERPT_CHARS``)."""
    return " ".join(text.split())[:_PROBE_OUTPUT_EXCERPT_CHARS]


def _starts_this_python(executable: str, extra_env: Dict[str, str]) -> Tuple[bool, str]:
    """Whether ``executable`` (with ``extra_env``) starts the same Python as this process.

    Returns that answer and, when it is no, a bounded one-line excerpt of the
    candidate's own output, which is the only evidence of why it failed.
    """
    try:
        result = subprocess.run(
            [executable, *_INTERPRETER_PROBE_ARGS],
            env={**os.environ, **extra_env},
            capture_output=True,
            text=True,
            timeout=_INTERPRETER_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, _probe_excerpt(f"{type(e).__name__}: {e}")
    expected = [sys.base_prefix, sys.prefix, "%d.%d" % sys.version_info[:2]]
    if result.returncode == 0 and result.stdout.splitlines() == expected:
        return True, ""
    # stdout on a clean exit: the candidate started another Python, and the
    # prefixes it printed are what identify it.
    excerpt = _probe_excerpt(result.stderr or result.stdout)
    return False, f"exit {result.returncode}" + (f": {excerpt}" if excerpt else "")


def _subprocess_interpreter() -> Tuple[str, Dict[str, str]]:
    """Return the interpreter and extra environment for MCP server subprocesses.

    Probes the candidates from ``_interpreter_candidates`` once per process and
    caches the first that starts the same Python (same ``sys.base_prefix``,
    ``sys.prefix`` and version, so the subprocess sees the same packages) and
    imports ``ctypes`` and ``ssl``. Each candidate that fails logs why at debug,
    and when none starts this Python the warning below carries every candidate's
    reason, so it can be diagnosed from the hosted logs alone. It then falls back
    to ``sys.executable``, so a server that cannot start still reports through
    the normal MCP fallback path.
    """
    global _subprocess_interpreter_choice
    with _subprocess_interpreter_lock:
        if _subprocess_interpreter_choice is not None:
            return _subprocess_interpreter_choice
        tried: List[str] = []
        for strategy, executable, extra_env in _interpreter_candidates():
            started, reason = _starts_this_python(executable, extra_env)
            if not started:
                logger.debug(f"MCP subprocess interpreter: {strategy} ({executable}) failed the probe: {reason}")
                tried.append(f"{strategy} ({reason})" if reason else strategy)
                continue
            if strategy != "sys.executable":
                detail = f" {extra_env['LD_LIBRARY_PATH']}" if "LD_LIBRARY_PATH" in extra_env else ""
                logger.info(f"MCP subprocess interpreter: using {strategy}{detail} (sys.executable cannot start alone)")
            _subprocess_interpreter_choice = (executable, extra_env)
            return _subprocess_interpreter_choice
        logger.warning(f"MCP subprocess interpreter: no candidate started this Python (tried: {', '.join(tried)})")
        _subprocess_interpreter_choice = (sys.executable, {})
        return _subprocess_interpreter_choice


# Module-level MCP client cache for performance
# Thread-safe cache to reuse MCP clients across specialist calls
_mcp_client_cache: Dict[str, MCPClient] = {}
_cache_lock = threading.Lock()


def is_valid_aws_labs_mcp_server(server_name: str) -> bool:
    """Validate AWS Labs MCP server name pattern for security."""
    if not server_name or not isinstance(server_name, str):
        return False

    server_name = server_name.strip()
    if not server_name.endswith("-mcp-server"):
        return False

    parts = server_name.split("-")
    if len(parts) < 3 or parts[-2] != "mcp" or parts[-1] != "server":
        return False

    prefix_parts = parts[:-2]
    for part in prefix_parts:
        if not part or not part.replace("-", "").isalnum():
            return False

    return True


# Self-contained module that scrubs free-text AWS SDK error content from exported
# spans (#578). Each MCP server subprocess loads it by file path, so the server
# never sees the application's packages on sys.path.
SPAN_ERROR_SCRUBBER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "span_error_scrubber.py")


def _scrubber_bootstrap() -> str:
    """Startup code that installs the span error-text scrubber in an MCP subprocess.

    An auto-instrumented subprocess builds its own tracer provider and exporter
    before this code runs. The loaded module wraps that exporter, or, if it cannot,
    stops the provider exporting so the subprocess exports no spans (fail closed).
    If the module itself cannot be loaded, this code does the same directly: it
    detaches the provider's span processors, discards queued spans and shuts each
    processor down on its own, then shuts the provider down. It never stops the
    server from starting.
    """
    return (
        "try:\n"
        "    import importlib.util as _gbaw_u\n"
        f"    _gbaw_s = _gbaw_u.spec_from_file_location('_gbaw_span_error_scrubber', {SPAN_ERROR_SCRUBBER_PATH!r})\n"
        "    _gbaw_m = _gbaw_u.module_from_spec(_gbaw_s)\n"
        "    _gbaw_s.loader.exec_module(_gbaw_m)\n"
        "    _gbaw_m.install_in_subprocess()\n"
        "except Exception:\n"
        "    try:\n"
        "        from opentelemetry import trace as _gbaw_t\n"
        "        _gbaw_p = _gbaw_t.get_tracer_provider()\n"
        "        _gbaw_a = getattr(_gbaw_p, '_active_span_processor', None)\n"
        "        _gbaw_ps = getattr(_gbaw_a, '_span_processors', None)\n"
        "        if isinstance(_gbaw_ps, tuple):\n"
        "            _gbaw_a._span_processors = ()\n"
        "            for _gbaw_x in _gbaw_ps:\n"
        "                try:\n"
        "                    getattr(getattr(_gbaw_x, '_batch_processor', None), '_queue', []).clear()\n"
        "                except Exception:\n"
        "                    pass\n"
        "                try:\n"
        "                    _gbaw_x.shutdown()\n"
        "                except Exception:\n"
        "                    pass\n"
        "        getattr(_gbaw_p, 'shutdown', lambda: None)()\n"
        "    except Exception:\n"
        "        pass\n"
    )


def _build_startup_code(server_name: str, module: str, func: str) -> str:
    """
    Build Python startup code for an MCP server entry point.

    Every server's startup code first installs the span error-text scrubber
    (``_scrubber_bootstrap``, #578). Most servers then just import+call their
    entry point; read-only-filesystem needs
    are handled via env vars in create_mcp_client. The billing-cost-management
    server is the exception: it writes a SQLite session DB to a path hardcoded
    relative to its own package dir (utilities/sql_utils.py:get_session_db_path),
    with NO env/CLI override, so on the read-only AgentCore container it crashes
    on first SQL-tool use. We pin its session-DB path into a writable /tmp dir
    (from GBAW_BILLING_MCP_DB_DIR, set in create_mcp_client) by pre-seeding the
    module's _SESSION_DB_PATH global before main() runs. Guarded so an upstream
    refactor degrades gracefully rather than hard-failing startup.
    """
    bootstrap = _scrubber_bootstrap()
    if "billing-cost-management" in server_name:
        return bootstrap + (
            "import os, uuid\n"
            "try:\n"
            "    from awslabs.billing_cost_management_mcp_server.utilities import sql_utils as _sql\n"
            "    _dir = os.environ.get('GBAW_BILLING_MCP_DB_DIR', os.path.join(os.environ.get('TMPDIR', '/tmp'), 'billing-cost-mcp'))\n"
            "    os.makedirs(_dir, exist_ok=True)\n"
            "    _sql._SESSION_DB_PATH = os.path.join(_dir, f'session_{uuid.uuid4().hex[:8]}.db')\n"
            "except Exception as _e:\n"
            "    import sys as _sys; print(f'billing-mcp db-path patch skipped: {_e}', file=_sys.stderr)\n"
            f"from {module} import {func}; {func}()"
        )
    return bootstrap + f"from {module} import {func}; {func}()"


def _resolve_mcp_command(server_name: str) -> List[str]:
    """
    Resolve MCP server to a runnable command.

    Resolves the installed entry point via importlib.metadata and runs it through
    ``_build_startup_code``, so the subprocess installs the span error-text
    scrubber before the server starts (#578). This works everywhere the server
    package is installed, including AgentCore direct_code_deploy, where console
    scripts aren't on PATH. The fallback derives the module from the AWS Labs
    naming convention and uses the same startup code. A console script is never
    run directly: it would start the server without the scrubber bootstrap.
    """
    executable_name = f"awslabs.{server_name}"

    # Resolve via importlib.metadata entry points
    try:
        eps = importlib.metadata.entry_points()
        # Python 3.9-3.11: entry_points() returns a dict keyed by group; Python
        # 3.12+ returns an EntryPoints collection that is iterable but has no
        # .get(). Branch on the concrete type with an if/else (not a ternary) so
        # the .get() call is scoped to the narrowed dict type and type-checks
        # cleanly under both mypy versions we run.
        if isinstance(eps, dict):
            console_scripts = eps.get("console_scripts", [])
        else:
            console_scripts = [ep for ep in eps if ep.group == "console_scripts"]
        for ep in console_scripts:
            if ep.name == executable_name:
                module, func = ep.value.rsplit(":", 1)
                logger.debug(f"📍 {server_name}: using entry point {module}:{func}")
                return [_subprocess_interpreter()[0], "-c", _build_startup_code(server_name, module, func)]
    except Exception as e:
        logger.debug(f"📍 {server_name}: entry point lookup failed: {e}")

    # Last resort: derive module path from AWS Labs naming convention
    # e.g., aws-api-mcp-server -> awslabs.aws_api_mcp_server.server:main
    module_name = f"awslabs.{server_name.replace('-', '_')}.server"
    logger.debug(f"📍 {server_name}: using naming convention {module_name}:main")
    return [_subprocess_interpreter()[0], "-c", _build_startup_code(server_name, module_name, "main")]


def create_mcp_client(server_name: str, use_cache: bool = True) -> Optional[MCPClient]:
    """
    Create or retrieve cached MCP client using pre-installed AWS Labs MCP servers.

    Args:
        server_name: MCP server name (e.g., "aws-api-mcp-server")
        use_cache: If True, return cached client if available (default: True)

    Returns:
        MCPClient instance or None if failed
    """
    if not is_valid_aws_labs_mcp_server(server_name):
        logger.warning(f"❌ Invalid server name: {server_name}")
        return None

    # Check cache first (thread-safe)
    if use_cache:
        with _cache_lock:
            if server_name in _mcp_client_cache:
                logger.debug(f"♻️ Reusing cached {server_name} MCP client")
                return _mcp_client_cache[server_name]

    # Retry loop for transient stdio startup failures (Well-Architected: Reliability 5.2)
    last_error = None
    for attempt in range(1, MCP_CREATE_MAX_ATTEMPTS + 1):
        try:
            logger.debug(f"🚀 Creating {server_name} MCP client (attempt {attempt}/{MCP_CREATE_MAX_ATTEMPTS})")

            # Resolve the MCP server command (entry point first, see _resolve_mcp_command)
            mcp_cmd = _resolve_mcp_command(server_name)

            # Build environment - inherit parent env for IAM role credentials
            env = dict(os.environ)
            # The interpreter's extra environment (for example the libpython
            # directory on the AgentCore runtime) must reach the wrapper and,
            # through it, the server it starts.
            interpreter, interpreter_env = _subprocess_interpreter()
            env.update(interpreter_env)
            env["AWS_REGION"] = AWS_REGION
            env["AWS_DEFAULT_REGION"] = AWS_REGION

            # aws-api-mcp-server writes a log under $HOME/.aws/aws-api-mcp and
            # requires an existing working dir. On the read-only AgentCore
            # container both would fail, so redirect them to writable /tmp. There
            # is no env to relocate the log other than HOME. READ_OPERATIONS_ONLY
            # caps it to read calls (the EKS specialist only does discovery, e.g.
            # `aws eks list-clusters`). Both dirs MUST exist before launch.
            if "aws-api" in server_name:
                tmp_base = os.path.join(os.environ.get("TMPDIR", "/tmp"), "aws-api-mcp")
                aws_api_home = os.path.join(tmp_base, "home")
                aws_api_workdir = os.path.join(tmp_base, "workdir")
                os.makedirs(aws_api_home, exist_ok=True)
                os.makedirs(aws_api_workdir, exist_ok=True)
                # Redirecting HOME relocates the server's $HOME/.aws/aws-api-mcp
                # log off the read-only container FS. But it also hides
                # ~/.aws/{config,credentials} from the subprocess. Deployed
                # AgentCore uses container-role env creds (unaffected), but local
                # AWS_PROFILE-based dev would break — so pin the AWS cred/config
                # files to the ORIGINAL home (only if not already set explicitly).
                original_home = os.environ.get("HOME")
                if original_home:
                    env.setdefault("AWS_CONFIG_FILE", os.path.join(original_home, ".aws", "config"))
                    env.setdefault("AWS_SHARED_CREDENTIALS_FILE", os.path.join(original_home, ".aws", "credentials"))
                env["HOME"] = aws_api_home
                env["AWS_API_MCP_WORKING_DIR"] = aws_api_workdir
                # Read-only: the EKS specialist only needs discovery (eks list/
                # describe). NOTE: aws-api-mcp-server classifies read vs write via a
                # service-reference lookup; if that lookup can't be reached in a
                # restricted-egress runtime it falls back to rejecting all calls.
                env["READ_OPERATIONS_ONLY"] = "true"

            # EKS specialist provider-error log suppression (issue #466).
            #
            # The eks-mcp-server and aws-api-mcp-server handlers log provider- and
            # Kubernetes-authored error BODIES at ERROR via loguru
            # (e.g. k8s_handler "Failed to list ...: <raw>", aws-api service
            # "Error while ...: <raw>"). Their loguru stderr sink level is taken
            # from FASTMCP_LOG_LEVEL. mcp_wrapper.py forwards child stderr to the
            # parent, so those bodies would land in our logs. Pin these two stdio
            # subprocesses to a level ABOVE ERROR so provider-authored error text
            # is never emitted. This is a log-verbosity setting only: it does NOT
            # touch READ_OPERATIONS_ONLY, auth, or any behavior, and it is scoped
            # by server name; the Billing subprocess receives the same loguru
            # level pin in its own env block below. The EKS-owned guard remains
            # the source of typed, sanitized outcomes the model sees.
            if server_name in _EKS_LOG_SUPPRESSED_SERVERS:
                env["FASTMCP_LOG_LEVEL"] = "CRITICAL"
                env["LOGURU_LEVEL"] = "CRITICAL"

            # billing-cost-management-mcp-server writes to its own package dir in
            # TWO places that fail on the read-only container:
            #   1) a log file under <pkg>/logs at IMPORT time (logging_utils) — but
            #      it honors FASTMCP_LOG_FILE, so point that at /tmp to skip the
            #      package-dir makedirs entirely.
            #   2) a SQLite session DB under <pkg>/sessions (sql_utils) with no env
            #      override — relocated by the _build_startup_code patch, which
            #      reads GBAW_BILLING_MCP_DB_DIR (set here).
            # FASTMCP_LOG_FILE must be set or the import-time log makedirs crashes
            # BEFORE the DB patch can run.
            if "billing-cost-management" in server_name:
                billing_base = os.path.join(os.environ.get("TMPDIR", "/tmp"), "billing-cost-mcp")
                billing_db_dir = os.path.join(billing_base, "sessions")
                billing_log_dir = os.path.join(billing_base, "logs")
                os.makedirs(billing_db_dir, exist_ok=True)
                os.makedirs(billing_log_dir, exist_ok=True)
                env["GBAW_BILLING_MCP_DB_DIR"] = billing_db_dir
                env["FASTMCP_LOG_FILE"] = os.path.join(billing_log_dir, "billing-cost-management-mcp-server.log")
                # The Billing MCP server's handlers log raw provider error bodies
                # (ARNs, account IDs) at INFO/ERROR via loguru on BOTH its stderr
                # and file sinks, whose level is taken from FASTMCP_LOG_LEVEL.
                # mcp_wrapper.py forwards the child's stderr to the parent, so
                # those bodies would reach the runtime's logs. Pin the subprocess
                # above ERROR so the server never emits provider-authored error
                # text (issue #465). This is a log-verbosity setting only; it does
                # not change behavior. LOGURU_LEVEL is set as defense in depth.
                env["FASTMCP_LOG_LEVEL"] = "CRITICAL"
                env["LOGURU_LEVEL"] = "CRITICAL"

            # Use wrapper to filter non-JSON stdout (AWS Labs MCP servers print diagnostics)
            wrapper_path = os.path.join(os.path.dirname(__file__), "mcp_wrapper.py")

            # MCPClient wants a zero-arg transport factory (Callable[[], MCPTransport]).
            # A lambda with snapshot default args can't be matched to that signature by
            # mypy ("Cannot infer type of lambda"); a plain closure has the right arity.
            # Closing over the loop locals is safe here — we return immediately below,
            # so they can't be rebound before the factory is first called.
            def _transport() -> MCPTransport:
                # For the two EKS stdio servers, route the child transport's
                # stderr to os.devnull so provider-authored error bodies cannot
                # enter parent logs (issues #466, #516). Other servers (Billing)
                # keep stdio_client's default (sys.stderr).
                errlog = _errlog_for(server_name)
                if errlog is not None:
                    return stdio_client(
                        StdioServerParameters(command=interpreter, args=[wrapper_path] + mcp_cmd, env=env),
                        errlog=errlog,
                    )
                return stdio_client(StdioServerParameters(command=interpreter, args=[wrapper_path] + mcp_cmd, env=env))

            client = MCPClient(_transport)

            # Cache the client (thread-safe)
            if use_cache:
                with _cache_lock:
                    _mcp_client_cache[server_name] = client
                    logger.debug(f"💾 Cached {server_name} MCP client")

            logger.debug(f"✅ {server_name} MCP client created")
            return client

        except Exception as e:
            last_error = e
            # For the two EKS stdio servers, a startup/transport exception can
            # embed provider-/Kubernetes-authored child text; log a TYPE-ONLY
            # fixed message so that text never enters parent logs (issue #466).
            # Billing (and any other server) keeps its existing diagnostic text.
            suppress_text = server_name in _EKS_LOG_SUPPRESSED_SERVERS
            if attempt < MCP_CREATE_MAX_ATTEMPTS:
                if suppress_text:
                    logger.warning(
                        f"⚠️ {server_name} MCP client attempt {attempt}/{MCP_CREATE_MAX_ATTEMPTS} "
                        f"failed ({type(e).__name__}), retrying in {MCP_CREATE_RETRY_DELAY}s"
                    )
                else:
                    logger.warning(
                        f"⚠️ {server_name} MCP client attempt {attempt}/{MCP_CREATE_MAX_ATTEMPTS} "
                        f"failed: {e}, retrying in {MCP_CREATE_RETRY_DELAY}s"
                    )
                time.sleep(MCP_CREATE_RETRY_DELAY)
            else:
                if suppress_text:
                    logger.error(
                        f"❌ Failed to create {server_name} MCP client after "
                        f"{MCP_CREATE_MAX_ATTEMPTS} attempts ({type(e).__name__})"
                    )
                else:
                    logger.error(
                        f"❌ Failed to create {server_name} MCP client after {MCP_CREATE_MAX_ATTEMPTS} attempts: {e}"
                    )

    return None


def clear_mcp_cache() -> None:
    """Clear the MCP client cache. Useful for testing or cleanup."""
    with _cache_lock:
        _mcp_client_cache.clear()
        logger.debug("🗑️ MCP client cache cleared")


def get_cached_client_count() -> int:
    """Get the number of cached MCP clients. Useful for monitoring."""
    with _cache_lock:
        return len(_mcp_client_cache)
