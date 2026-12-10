"""Tests for the MCP subprocess interpreter choice in ``utils.mcp_client_factory``.

On the AgentCore Python runtime, ``sys.executable`` (``.../bin/real/python3.13``)
cannot start on its own: the child fails to load ``libpython3.13.so.1.0``, so
every stdio MCP server exits before ``initialize``. These tests reproduce that
with a fake interpreter that only starts when its library directory is on
``LD_LIBRARY_PATH``, or only through a launcher next to its ``real`` directory.
"""

# Standard library
import os
import stat
import sys

# Third-party packages
import pytest

# Local modules
import utils.mcp_client_factory as factory

# Bound at import: the suite's autouse fixture patches the module attribute with a mock.
from utils.mcp_client_factory import create_mcp_client as real_create_mcp_client

LOADER_ERROR = "error while loading shared libraries: libpython3.13.so.1.0: cannot open shared object file"


@pytest.fixture(autouse=True)
def _reset_interpreter_choice():
    factory._subprocess_interpreter_choice = None
    yield
    factory._subprocess_interpreter_choice = None


def _write_script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _needs_library_dir(tmp_path, library_dir):
    """A ``bin/real/python3.13`` that starts the real Python only with ``library_dir`` on LD_LIBRARY_PATH."""
    return _write_script(
        tmp_path / "runtime" / "bin" / "real" / "python3.13",
        f'case ":$LD_LIBRARY_PATH:" in *":{library_dir}:"*) exec "{sys.executable}" "$@";; esac\n'
        f'echo "$0: {LOADER_ERROR}" >&2\nexit 127\n',
    )


def _never_starts(tmp_path):
    return _write_script(
        tmp_path / "runtime" / "bin" / "real" / "python3.13", f'echo "$0: {LOADER_ERROR}" >&2\nexit 127\n'
    )


def _answers_probe(path, base_prefix, prefix=None):
    """A stand-in interpreter that answers the probe with these prefixes and this version."""
    return _write_script(
        path,
        f'echo "{base_prefix}"\necho "{base_prefix if prefix is None else prefix}"\n'
        f"echo {sys.version_info[0]}.{sys.version_info[1]}\n",
    )


def _scripts_dir(monkeypatch, directory):
    """Point ``sysconfig.get_path("scripts")``, the last candidate's source, at ``directory``."""
    monkeypatch.setattr(factory.sysconfig, "get_path", lambda name: str(directory))


pytestmark = pytest.mark.skipif(os.name != "posix", reason="uses POSIX shell interpreter stand-ins")


class TestInterpreterChoice:
    def test_working_sys_executable_is_used_as_is(self):
        assert factory._subprocess_interpreter() == (sys.executable, {})

    def test_libpython_dir_is_added_when_sys_executable_cannot_start_alone(self, tmp_path, monkeypatch):
        library_dir = str(tmp_path / "runtime" / "lib")
        fake = _needs_library_dir(tmp_path, library_dir)
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [library_dir])
        monkeypatch.setenv("LD_LIBRARY_PATH", "/existing")

        executable, extra_env = factory._subprocess_interpreter()

        assert executable == fake
        assert extra_env == {"LD_LIBRARY_PATH": library_dir + os.pathsep + "/existing"}

    def test_launcher_next_to_real_directory_is_used(self, tmp_path, monkeypatch):
        fake = _never_starts(tmp_path)
        launcher = _write_script(tmp_path / "runtime" / "bin" / "python3.13", f'exec "{sys.executable}" "$@"\n')
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])

        assert factory._subprocess_interpreter() == (launcher, {})

    def test_an_interpreter_in_the_scripts_directory_is_used(self, tmp_path, monkeypatch):
        fake = _never_starts(tmp_path)
        scripts = tmp_path / "scripts"
        found = _answers_probe(scripts / "python3.13", sys.base_prefix, sys.prefix)
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, scripts)

        assert factory._subprocess_interpreter() == (found, {})

    def test_a_different_python_in_the_scripts_directory_is_rejected(self, tmp_path, monkeypatch):
        fake = _never_starts(tmp_path)
        scripts = tmp_path / "scripts"
        _answers_probe(scripts / "python3.13", "/some/other/prefix")  # wrong base_prefix: other packages
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, scripts)

        assert factory._subprocess_interpreter() == (fake, {})

    def test_a_venv_sharing_this_base_prefix_is_rejected(self, tmp_path, monkeypatch):
        # Same installation and version, but another ``sys.prefix``: the server
        # would import from another site-packages and miss its own package.
        fake = _never_starts(tmp_path)
        scripts = tmp_path / "scripts"
        _answers_probe(scripts / "python3.13", sys.base_prefix, str(tmp_path / "other-venv"))
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, scripts)

        assert factory._subprocess_interpreter() == (fake, {})

    def test_an_interpreter_only_on_path_is_not_a_candidate(self, tmp_path, monkeypatch):
        # Candidates come from this installation's scripts directory, so a $PATH
        # entry never gets the parent environment from the probe.
        fake = _never_starts(tmp_path)
        on_path = tmp_path / "path-only"
        _answers_probe(on_path / "python3.13", sys.base_prefix, sys.prefix)
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, tmp_path / "no-scripts")
        monkeypatch.setenv("PATH", str(on_path) + os.pathsep + os.environ.get("PATH", ""))

        assert factory._subprocess_interpreter() == (fake, {})

    def test_a_base_prefix_containing_a_space_is_accepted(self, tmp_path, monkeypatch):
        # Parsing the probe output with ``split()`` broke the prefix at its space,
        # so on such a runtime every candidate failed and none could be used.
        prefix = str(tmp_path / "python runtime 3.13")
        fake = _never_starts(tmp_path)
        scripts = tmp_path / "scripts"
        found = _answers_probe(scripts / "python3.13", prefix)
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(sys, "base_prefix", prefix)
        monkeypatch.setattr(sys, "prefix", prefix)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, scripts)

        assert factory._subprocess_interpreter() == (found, {})

    def test_every_failed_candidate_logs_a_bounded_one_line_reason(self, tmp_path, monkeypatch):
        # Without this the "no candidate" warning carries no reason, and the next
        # runtime change cannot be diagnosed from the hosted logs.
        noisy = _write_script(
            tmp_path / "runtime" / "bin" / "real" / "python3.13",
            f'echo "$0: {LOADER_ERROR}" >&2\necho "{"filler " * 200}" >&2\nexit 127\n',
        )
        scripts = tmp_path / "scripts"
        _answers_probe(scripts / "python3.13", "/some/other/prefix")
        monkeypatch.setattr(sys, "executable", noisy)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, scripts)
        messages = []
        monkeypatch.setattr(factory.logger, "debug", lambda message: messages.append(message))

        assert factory._subprocess_interpreter() == (noisy, {})

        failures = [message for message in messages if "failed the probe" in message]
        assert len(failures) == 2
        assert "sys.executable" in failures[0] and "scripts python3.13" in failures[1]
        for message in failures:
            reason = message.split("failed the probe: ", 1)[1]
            assert "\n" not in reason
            assert len(reason) <= len("exit 127: ") + factory._PROBE_OUTPUT_EXCERPT_CHARS
        assert LOADER_ERROR in failures[0] and "exit 127" in failures[0]  # from stderr
        assert "/some/other/prefix" in failures[1] and "exit 0" in failures[1]  # clean exit: from stdout

    def test_no_working_candidate_falls_back_and_warns_with_every_reason(self, tmp_path, monkeypatch):
        # The hosted runtime logs at INFO, so a reason that only reaches the
        # debug lines is absent from its logs: this one warning carries them all.
        fake = _never_starts(tmp_path)  # exit 127: libpython is missing
        _write_script(
            tmp_path / "runtime" / "bin" / "python3.13",
            'echo "ImportError: libffi.so.6: cannot open shared object file" >&2\nexit 1\n',
        )
        scripts = tmp_path / "scripts"
        _answers_probe(scripts / "python3.13", "/some/other/prefix")  # exit 0: another Python
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [])
        _scripts_dir(monkeypatch, scripts)
        warnings = []
        monkeypatch.setattr(factory.logger, "warning", lambda message: warnings.append(message))

        assert factory._subprocess_interpreter() == (fake, {})

        assert len(warnings) == 1
        assert "no candidate started this Python" in warnings[0]
        assert "sys.executable (exit 127: " in warnings[0] and LOADER_ERROR in warnings[0]
        assert "launcher (exit 1: ImportError: libffi.so.6: cannot open shared object file)" in warnings[0]
        version = f"{sys.version_info[0]}.{sys.version_info[1]}"
        assert f"scripts python3.13 (exit 0: /some/other/prefix /some/other/prefix {version})" in warnings[0]

    def test_the_no_candidate_warning_stays_bounded(self, tmp_path, monkeypatch):
        # Its reasons are the candidates' own output, so its size has to come
        # from the caps and the candidate count, not from how much they print.
        noise = "filler " * 2000
        fake = _write_script(tmp_path / "runtime" / "bin" / "real" / "python3.13", f'echo "{noise}" >&2\nexit 127\n')
        _write_script(tmp_path / "runtime" / "bin" / "python3.13", f'echo "{noise}" >&2\nexit 1\n')
        scripts = tmp_path / "scripts"
        for name in ("python3.13", "python3"):
            _write_script(scripts / name, f'echo "{noise}" >&2\nexit 2\n')
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [str(tmp_path / "runtime" / "lib")])
        _scripts_dir(monkeypatch, scripts)
        warnings = []
        monkeypatch.setattr(factory.logger, "warning", lambda message: warnings.append(message))

        assert factory._subprocess_interpreter() == (fake, {})

        assert len(warnings) == 1 and "\n" not in warnings[0]
        for strategy in ("sys.executable", "launcher", "sys.executable+LD_LIBRARY_PATH", "scripts python3.13"):
            assert f"{strategy} (exit " in warnings[0]
        assert "scripts python3 (exit " in warnings[0]
        # The two caps the bound rests on: five candidates, one excerpt each.
        assert len(factory._interpreter_candidates()) == 5
        assert len(warnings[0]) <= 5 * (factory._PROBE_OUTPUT_EXCERPT_CHARS + 64) + 128

    def test_choice_is_probed_once_per_process(self, monkeypatch):
        calls = []
        real = factory._starts_this_python
        monkeypatch.setattr(factory, "_starts_this_python", lambda exe, env: calls.append(exe) or real(exe, env))

        first = factory._subprocess_interpreter()
        second = factory._subprocess_interpreter()

        assert first == second
        assert len(calls) == 1

    def test_libpython_dirs_only_lists_directories_holding_the_library(self, tmp_path, monkeypatch):
        holder, empty = tmp_path / "holder", tmp_path / "empty"
        holder.mkdir()
        empty.mkdir()
        (holder / "libpython3.13.so.1.0").write_text("")
        values = {"Py_ENABLE_SHARED": 1, "INSTSONAME": "libpython3.13.so.1.0", "LIBDIR": str(empty)}
        monkeypatch.setattr(factory.sysconfig, "get_config_var", values.get)
        monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "missing"))
        monkeypatch.setattr(sys, "base_exec_prefix", str(tmp_path))
        (tmp_path / "lib").mkdir()
        (tmp_path / "lib" / "libpython3.13.so.1.0").write_text("")

        assert factory._libpython_dirs() == [str(tmp_path / "lib")]

    def test_static_interpreter_needs_no_library_dir(self, monkeypatch):
        monkeypatch.setattr(factory.sysconfig, "get_config_var", {"Py_ENABLE_SHARED": 0}.get)

        assert factory._libpython_dirs() == []


class TestLibraryDirs:
    MAPS = (
        "aaaa-bbbb r-xp 00000000 08:01 1 /opt/runtime/python3.13/bin/real/python3.13\n"
        "aaaa-bbbb r-xp 00000000 08:01 2 /opt/runtime/python3.13/lib/libpython3.13.so.1.0\n"
        "aaaa-bbbb r-xp 00000000 08:01 3 /opt/runtime/deps/lib64/libffi.so.6.0.4\n"
        "aaaa-bbbb r--p 00000000 08:01 3 /opt/runtime/deps/lib64/libffi.so.6.0.4\n"
        "aaaa-bbbb r-xp 00000000 08:01 4 /usr/lib64/libc.so.6\n"
        "aaaa-bbbb r-xp 00000000 08:01 5 /var/task/_cffi_backend.cpython-313-aarch64-linux-gnu.so\n"
        "aaaa-bbbb rw-p 00000000 00:00 0 [heap]\n"
        "aaaa-bbbb rw-p 00000000 00:00 0\n"
    )

    def test_loaded_library_dirs_lists_private_library_dirs_once(self, tmp_path):
        maps = tmp_path / "maps"
        maps.write_text(self.MAPS)

        assert factory._loaded_library_dirs(str(maps)) == ["/opt/runtime/python3.13/lib", "/opt/runtime/deps/lib64"]

    def test_loaded_library_dirs_is_empty_without_proc(self, tmp_path):
        assert factory._loaded_library_dirs(str(tmp_path / "missing")) == []

    @pytest.mark.skipif(not os.path.exists("/proc/self/maps"), reason="Linux /proc only")
    def test_loaded_library_dirs_reads_this_process(self):
        assert all(os.path.isabs(directory) for directory in factory._loaded_library_dirs())

    def test_search_dirs_put_libpython_first_without_duplicates(self, monkeypatch):
        monkeypatch.setattr(factory, "_libpython_dirs", lambda: ["/opt/runtime/python3.13/lib"])
        monkeypatch.setattr(
            factory, "_loaded_library_dirs", lambda: ["/opt/runtime/deps/lib64", "/opt/runtime/python3.13/lib"]
        )

        assert factory._library_search_dirs() == ["/opt/runtime/python3.13/lib", "/opt/runtime/deps/lib64"]

    def test_every_library_dir_reaches_the_child(self, tmp_path, monkeypatch):
        # The runtime's private search path covers libpython AND libffi; a child
        # that gets only libpython's directory starts, then fails importing ctypes.
        python_lib, deps_lib = str(tmp_path / "python-lib"), str(tmp_path / "deps-lib")
        fake = _write_script(
            tmp_path / "runtime" / "bin" / "real" / "python3.13",
            f'case ":$LD_LIBRARY_PATH:" in *":{python_lib}:"*) ;; *) echo "$0: {LOADER_ERROR}" >&2; exit 127;; esac\n'
            f'case ":$LD_LIBRARY_PATH:" in *":{deps_lib}:"*) exec "{sys.executable}" "$@";; esac\n'
            'case "$*" in *ctypes*) echo "ImportError: libffi.so.6: cannot open shared object file" >&2; exit 1;; esac\n'
            f'exec "{sys.executable}" "$@"\n',
        )
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
        _scripts_dir(monkeypatch, tmp_path / "no-scripts")

        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [python_lib])
        assert factory._subprocess_interpreter() == (fake, {}), "a libpython-only path must fail the probe"

        factory._subprocess_interpreter_choice = None
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [python_lib, deps_lib])
        assert factory._subprocess_interpreter() == (fake, {"LD_LIBRARY_PATH": python_lib + os.pathsep + deps_lib})


class TestServersStartThroughTheChosenInterpreter:
    """End to end: a real MCP server starts when sys.executable cannot start alone."""

    def test_server_command_and_wrapper_use_the_chosen_interpreter(self, tmp_path, monkeypatch):
        library_dir = str(tmp_path / "runtime" / "lib")
        fake = _needs_library_dir(tmp_path, library_dir)
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [library_dir])

        command = factory._resolve_mcp_command("eks-mcp-server")

        assert command[0] == fake
        assert command[1] == "-c"

    def test_real_server_initializes_with_the_library_dir_reaching_both_hops(self, tmp_path, monkeypatch):
        # Before the fix the wrapper was started from the fake sys.executable
        # without the library directory, exited 127 and the client saw
        # "Connection closed".
        library_dir = str(tmp_path / "runtime" / "lib")
        fake = _needs_library_dir(tmp_path, library_dir)
        monkeypatch.setattr(sys, "executable", fake)
        monkeypatch.setattr(factory, "_library_search_dirs", lambda: [library_dir])
        monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
        monkeypatch.setenv("AWS_REGION", "us-west-2")
        monkeypatch.setenv("TMPDIR", str(tmp_path))

        client = real_create_mcp_client("eks-mcp-server", use_cache=False)
        assert client is not None
        with client:
            tools = client.list_tools_sync()

        assert len(tools) > 0
