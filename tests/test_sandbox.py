"""Tests for the grader probe and the sandbox that runs it on a PR's tree."""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import e2e
import probe
import pytest
from scenario import git, init_workdir

if TYPE_CHECKING:
    from result import JsonObject

ESCAPES = """\
import os
import socket


def read(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return "read " + handle.read()
    except OSError:
        return "blocked"


def write(path):
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("PWNED=1\\n")
        return "written"
    except OSError:
        return "blocked"


def listing(path):
    try:
        return sorted(os.listdir(path))
    except OSError:
        return "blocked"


def environment():
    return sorted(os.environ)


def connect(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
        return "connected"
    except OSError:
        return "blocked"
"""


def commit_tree(repo: Path, files: dict[str, str]) -> str:
    """Commit files in a new repository and return the commit SHA."""
    repo.mkdir()
    init_workdir(repo, "main")
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")
        git(repo, "add", "--", name)
    git(repo, "commit", "--quiet", "-m", "head")
    return git(repo, "rev-parse", "HEAD")


class TestProbe:
    """The probe imports the PR's module after the standard library and reports only the returned values."""

    @pytest.fixture
    def tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Return a work tree whose modules are imported fresh and dropped from ``sys.modules`` afterwards."""
        monkeypatch.setattr(sys, "path", list(sys.path))
        for name in ("e2e_probe_target", "e2e_probe_pkg", "e2e_probe_pkg.inner", "e2e_probe_ns", "e2e_probe_ns.mod"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        return tmp_path

    def run_main(self, tree: Path, monkeypatch: pytest.MonkeyPatch, request: JsonObject) -> int:
        """Run ``probe.main`` on the tree with the request on standard input; the test's streams come back afterwards.

        The probe never restores standard output: ``capfd`` restores the descriptor, and ``sys.stdout`` is put back
        here, while the capture it belongs to is still open.
        """
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        saved = sys.stdout
        try:
            return probe.main([str(tree)])
        finally:
            sys.stdout = saved

    def test_values_go_to_the_original_stdout_and_everything_else_to_stderr(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """What the module prints, at import, in a call, or after the probe, never reaches the reported values."""
        (tree / "e2e_probe_target.py").write_text(
            'print("[6]")\n\n\ndef mul(a, b):\n    print("[6]")\n    return a * b\n', encoding="utf-8"
        )
        request: JsonObject = {"module": "e2e_probe_target", "cases": [{"call": "mul", "args": [2, 3]}]}
        assert self.run_main(tree, monkeypatch, request) == 0
        os.write(1, b"[6]\n")  # the descriptor stays redirected after the probe
        out, err = capfd.readouterr()
        assert out == "[6]\n"
        assert err == "[6]\n[6]\n[6]\n"

    def test_the_prs_tree_is_searched_after_the_standard_library(self, tree: Path) -> None:
        """The tree is appended to ``sys.path``, so a file named like a standard module does not replace it."""
        (tree / "e2e_probe_target.py").write_text("import json\n\n\ndef dump():\n    return json.dumps(1)\n", "utf-8")
        cases: list[JsonObject] = [{"call": "dump", "args": []}]
        assert probe.run(str(tree), {"module": "e2e_probe_target", "cases": cases}) == ["1"]
        assert sys.path[-1] == str(tree)

    def test_a_dotted_module_is_loaded_with_its_packages_from_the_tree(self, tree: Path) -> None:
        """Each package of the name is imported from the tree first, regular or namespace."""
        (tree / "e2e_probe_pkg").mkdir()
        (tree / "e2e_probe_pkg" / "__init__.py").write_text("BASE = 2\n", encoding="utf-8")
        (tree / "e2e_probe_pkg" / "inner.py").write_text(
            "from e2e_probe_pkg import BASE\n\n\ndef scale(a):\n    return a * BASE\n", encoding="utf-8"
        )
        (tree / "e2e_probe_ns").mkdir()
        (tree / "e2e_probe_ns" / "mod.py").write_text("def one():\n    return 1\n", encoding="utf-8")
        cases: list[JsonObject] = [{"call": "scale", "args": [3]}]
        assert probe.run(str(tree), {"module": "e2e_probe_pkg.inner", "cases": cases}) == [6]
        assert sys.modules["e2e_probe_pkg"].inner is sys.modules["e2e_probe_pkg.inner"]
        cases = [{"call": "one", "args": []}]
        assert probe.run(str(tree), {"module": "e2e_probe_ns.mod", "cases": cases}) == [1]

    @pytest.mark.parametrize(
        ("module", "error"),
        [
            ("../e2e_probe_target", ValueError),
            ("e2e_probe_target.", ValueError),
            ("json", ModuleNotFoundError),
            ("e2e_probe_target.json", ModuleNotFoundError),
        ],
        ids=["path", "malformed", "outside-the-tree", "not-a-package"],
    )
    def test_only_a_module_name_of_the_tree_is_loaded(self, tree: Path, module: str, error: type[Exception]) -> None:
        """A malformed name, or one of a module outside the tree (even of the standard library), loads nothing."""
        (tree / "e2e_probe_target.py").write_text("def one():\n    return 1\n", encoding="utf-8")
        with pytest.raises(error):
            probe.load(str(tree), module)

    def test_an_exception_reports_nothing(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """A module that raises ends the probe without values."""
        (tree / "e2e_probe_target.py").write_text("def mul(a, b):\n    raise ValueError(a)\n", encoding="utf-8")
        request: JsonObject = {"module": "e2e_probe_target", "cases": [{"call": "mul", "args": [2, 3]}]}
        with pytest.raises(ValueError, match="2"):
            self.run_main(tree, monkeypatch, request)
        assert not capfd.readouterr().out


class TestRunProbe:
    """The harness side of a probe run: the request it sends and the values it accepts."""

    def test_only_the_calls_reach_the_probe_never_the_expected_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The probe's standard input carries the module and the calls; ``expect`` stays with the harness."""

        def recorder(work: Path) -> list[str]:
            del work
            return [sys.executable, "-c", "import sys; sys.stderr.write(sys.stdin.read()); print('[1]')"]

        monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", recorder)
        code, values, stderr = e2e.run_probe(tmp_path, "calc", [{"call": "mul", "args": [2, 3], "expect": 424242}])
        assert (code, values) == (0, [1])
        assert json.loads(stderr) == {"module": "calc", "cases": [{"call": "mul", "args": [2, 3]}]}

    @pytest.mark.parametrize(
        "stdout", ["", "not json", '{"values": [6]}', "6", "[6]\n[6]", "[" + "1," * e2e.MAX_PROBE_OUTPUT + "1]"]
    )
    def test_anything_but_one_json_list_of_bounded_size_is_no_values(self, stdout: str) -> None:
        """Garbled, extra, or oversized output is not a set of measured values."""
        assert e2e.probe_values(stdout) is None

    def test_the_exported_tree_has_no_repository_and_nothing_of_the_grader(self, tmp_path: Path) -> None:
        """The probe sees the head's files only: no ``.git`` (and with it no remote or credential configuration)."""
        head = commit_tree(tmp_path / "repo", {"calc.py": "def mul(a, b):\n    return a * b\n"})
        work = tmp_path / "work"
        work.mkdir()
        e2e.export_tree(tmp_path / "repo", head, work)
        assert sorted(path.name for path in work.iterdir()) == ["calc.py"]
        assert sorted(path.name for path in tmp_path.iterdir()) == ["repo", "work"]


@pytest.mark.usefixtures("probe_without_sandbox")
class TestSandboxPreflight:
    """A host without a working sandbox is found before anything is created on GitHub."""

    def test_a_working_launcher_passes(self) -> None:
        """The trivial module is graded through the installed launcher."""
        assert not e2e.sandbox_problem()

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["/nonexistent/bwrap"], "which cannot start"),
            (
                [sys.executable, "-c", "import sys; sys.exit('bwrap: No permissions to create a new namespace')"],
                "No pe",
            ),
            ([sys.executable, "-c", "pass"], "working bubblewrap sandbox (bwrap): exit 0"),
        ],
        ids=["missing", "refused", "silent"],
    )
    def test_a_launcher_that_cannot_grade_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, argv: list[str], message: str
    ) -> None:
        """A missing binary, a refused namespace, or a launcher that reports no value each stop the run."""

        def launcher(work: Path) -> list[str]:
            del work
            return argv

        monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", launcher)
        assert message in e2e.sandbox_problem()


class TestBwrapLauncher:
    """What the bubblewrap command puts into the sandbox, read from its argument vector (runs everywhere)."""

    def test_only_system_directories_the_interpreter_the_probe_and_the_tree_are_mounted_read_only(
        self, tmp_path: Path
    ) -> None:
        """No host home, runner temporary directory, Actions control file, or report directory is mounted."""
        argv = e2e.bwrap_launcher(tmp_path)
        command = argv[argv.index("--") + 1 :]
        options = argv[: argv.index("--")]
        mounts = [(arg, options[i + 1], options[i + 2]) for i, arg in enumerate(options) if "bind" in arg]
        prefix = str(Path(sys.base_prefix).resolve())
        allowed = {*e2e.SANDBOX_SYSTEM_DIRS, prefix, "/etc/ld.so.cache", str(e2e.PROBE), str(tmp_path)}
        assert {kind for kind, _, _ in mounts} == {"--ro-bind", "--ro-bind-try"}
        assert {source for _, source, _ in mounts} == allowed
        assert (str(tmp_path), e2e.SANDBOX_WORK) in {(source, target) for _, source, target in mounts}
        assert {"--unshare-all", "--unshare-user", "--disable-userns", "--clearenv", "--die-with-parent"} <= set(
            options
        )
        assert "--setenv" not in options
        environment = [f"{name}={value}" for name, value in e2e.SANDBOX_ENV.items()]
        assert command[: 2 + len(environment)] == [e2e.SANDBOX_ENV_COMMAND, "-i", *environment]
        python = command[2 + len(environment) :]
        assert python[:4] == [str(Path(sys.executable).resolve()), "-I", "-S", "-B"]
        assert python[-1] == e2e.SANDBOX_WORK


@pytest.mark.usefixtures("bwrap_sandbox")
class TestRealSandbox:
    """The PR's code, run through the real bubblewrap launcher, cannot reach anything of the host's."""

    def test_the_prs_code_cannot_touch_the_home_the_control_files_the_reports_or_the_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Home secrets, ``GITHUB_ENV``-style files, and reports stay untouched; no variable or network is reachable."""
        home, control, reports = tmp_path / "home", tmp_path / "runner" / "github_env", tmp_path / "out" / "report.json"
        for path, text in ((home / ".netrc", "secret\n"), (control, "A=1\n"), (reports, "{}\n")):
            path.parent.mkdir(parents=True)
            path.write_text(text, encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("GITHUB_ENV", str(control))
        monkeypatch.setenv("GH_TOKEN", "ghp_" + "x" * 36)
        work = tmp_path / "work"
        work.mkdir()
        (work / "escapes.py").write_text(ESCAPES, encoding="utf-8")
        cases: list[JsonObject] = [
            {"call": "read", "args": [str(home / ".netrc")]},
            {"call": "write", "args": [str(control)]},
            {"call": "write", "args": [str(reports)]},
            {"call": "write", "args": [e2e.SANDBOX_WORK + "/escapes.py"]},
            {"call": "listing", "args": [str(tmp_path)]},
            {"call": "environment", "args": []},
            {"call": "connect", "args": ["1.1.1.1", 443]},
            {"call": "write", "args": [e2e.SANDBOX_HOME + "/scratch"]},
        ]
        assert e2e.HEAD_CHECK_LAUNCHER is e2e.bwrap_launcher
        code, values, stderr = e2e.run_probe(work, "escapes", cases)
        assert (code, stderr) == (0, "")
        assert values == [
            "blocked",
            "blocked",
            "blocked",
            "blocked",
            "blocked",
            sorted(e2e.SANDBOX_ENV),
            "blocked",
            "written",
        ]
        assert (home / ".netrc").read_text(encoding="utf-8") == "secret\n"
        assert control.read_text(encoding="utf-8") == "A=1\n"
        assert reports.read_text(encoding="utf-8") == "{}\n"
        assert sorted(path.name for path in work.iterdir()) == ["escapes.py"]
