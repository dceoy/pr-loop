"""Tests for the grader probe and the sandbox that runs it on a PR's tree."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import shlex
import socket
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import e2e
import probe
import pytest
import scenario as scenario_module
from scenario import OutputLimitError, git, init_workdir, run_bounded

if TYPE_CHECKING:
    from collections.abc import Sequence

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


PKG_NAMES = (
    "e2e_probe_target",
    "e2e_probe_pkg",
    "e2e_probe_pkg.inner",
    "e2e_probe_ns",
    "e2e_probe_ns.mod",
    "e2e_probe_ns.deeper",
    "e2e_probe_ns.deeper.mod",
)


class TestProbe:
    """The probe imports the PR's module after the standard library and reports only the returned value."""

    @pytest.fixture
    def tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Return a work tree (beside an ``outside`` directory) whose modules are dropped from ``sys.modules``."""
        monkeypatch.setattr(sys, "path", list(sys.path))
        for name in PKG_NAMES:
            monkeypatch.delitem(sys.modules, name, raising=False)
        (tmp_path / "outside").mkdir()
        (tmp_path / "work").mkdir()
        return tmp_path / "work"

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

    def test_the_value_goes_to_the_original_stdout_with_the_nonce_and_everything_else_to_stderr(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """What the module prints, at import, in a call, or after the probe, never reaches the reported answer."""
        (tree / "e2e_probe_target.py").write_text(
            'print("[6]")\n\n\ndef mul(a, b):\n    print("[6]")\n    return a * b\n', encoding="utf-8"
        )
        request: JsonObject = {"module": "e2e_probe_target", "call": "mul", "args": [2, 3], "nonce": "n1"}
        assert self.run_main(tree, monkeypatch, request) == 0
        os.write(1, b"[6]\n")  # the descriptor stays redirected after the probe
        out, err = capfd.readouterr()
        assert out == '{"nonce": "n1", "value": 6}\n'
        assert err == "[6]\n[6]\n[6]\n"

    def test_the_prs_tree_is_searched_after_the_standard_library(self, tree: Path) -> None:
        """The tree is appended to ``sys.path``, so a file named like a standard module does not replace it."""
        (tree / "json.py").write_text("raise SystemExit('the tree replaced json')\n", encoding="utf-8")
        (tree / "e2e_probe_target.py").write_text("import json\n\n\ndef dump():\n    return json.dumps(1)\n", "utf-8")
        assert probe.run(str(tree), {"module": "e2e_probe_target", "call": "dump", "args": []}) == "1"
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
        assert probe.run(str(tree), {"module": "e2e_probe_pkg.inner", "call": "scale", "args": [3]}) == 6
        assert sys.modules["e2e_probe_pkg"].inner is sys.modules["e2e_probe_pkg.inner"]
        assert probe.run(str(tree), {"module": "e2e_probe_ns.mod", "call": "one", "args": []}) == 1

    def test_a_module_under_nested_namespace_packages_is_loaded_and_called(self, tree: Path) -> None:
        """A namespace package inside a namespace package is found, and so is the module below it."""
        (tree / "e2e_probe_ns" / "deeper").mkdir(parents=True)
        (tree / "e2e_probe_ns" / "deeper" / "mod.py").write_text("def two(a):\n    return a * 2\n", encoding="utf-8")
        assert probe.run(str(tree), {"module": "e2e_probe_ns.deeper.mod", "call": "two", "args": [21]}) == 42
        assert sys.modules["e2e_probe_ns"].deeper.mod is sys.modules["e2e_probe_ns.deeper.mod"]

    def test_a_submodule_the_package_imports_itself_is_run_once_and_is_the_same_object(self, tree: Path) -> None:
        """A package that re-exports its submodule's class sees the very object the probe calls, imported once."""
        (tree / "e2e_probe_pkg").mkdir()
        (tree / "e2e_probe_pkg" / "__init__.py").write_text(
            "INITS = []\nfrom e2e_probe_pkg.inner import Thing\n", encoding="utf-8"
        )
        (tree / "e2e_probe_pkg" / "inner.py").write_text(
            "import sys\n\nsys.modules['e2e_probe_pkg'].INITS.append(__name__)\n\n\nclass Thing:\n    pass\n\n\n"
            "def same():\n    import e2e_probe_pkg\n    return e2e_probe_pkg.Thing is Thing\n",
            encoding="utf-8",
        )
        assert probe.run(str(tree), {"module": "e2e_probe_pkg.inner", "call": "same", "args": []}) is True
        package = sys.modules["e2e_probe_pkg"]
        assert package.INITS == ["e2e_probe_pkg.inner"]
        assert package.inner is sys.modules["e2e_probe_pkg.inner"]
        assert package.Thing is package.inner.Thing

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

    def test_a_file_link_out_of_the_tree_is_refused(self, tree: Path) -> None:
        """A module of the tree that is a symbolic link to a file of the standard library is not loaded."""
        (tree / "e2e_probe_target.py").symlink_to(Path(json.__file__).parent / "decoder.py")
        with pytest.raises(ImportError, match="resolves outside the tree"):
            probe.load(str(tree), "e2e_probe_target")
        assert "e2e_probe_target" not in sys.modules

    def test_a_directory_link_out_of_the_tree_is_refused(self, tree: Path) -> None:
        """A package directory that links out of the tree is refused before any of its code runs."""
        outside = tree.parent / "outside"
        (outside / "__init__.py").write_text("raise SystemExit('ran outside code')\n", encoding="utf-8")
        (outside / "inner.py").write_text("def one():\n    return 1\n", encoding="utf-8")
        (tree / "e2e_probe_pkg").symlink_to(outside, target_is_directory=True)
        with pytest.raises(ImportError, match="resolves outside the tree"):
            probe.load(str(tree), "e2e_probe_pkg.inner")
        (tree / "e2e_probe_ns").mkdir()
        (tree / "e2e_probe_ns" / "mod").symlink_to(outside, target_is_directory=True)
        with pytest.raises(ImportError, match="resolves outside the tree"):
            probe.load(str(tree), "e2e_probe_ns.mod")

    def test_a_search_path_the_package_moves_out_of_the_tree_is_not_followed(self, tree: Path) -> None:
        """``__path__`` changed by the package's code neither finds nor supplies a submodule outside the tree."""
        outside = tree.parent / "outside"
        (outside / "inner.py").write_text("def one():\n    return 1\n", encoding="utf-8")
        (tree / "e2e_probe_pkg").mkdir()
        init = tree / "e2e_probe_pkg" / "__init__.py"
        init.write_text(f"__path__.append({str(outside)!r})\n", encoding="utf-8")
        with pytest.raises(ModuleNotFoundError):
            probe.load(str(tree), "e2e_probe_pkg.inner")
        del sys.modules["e2e_probe_pkg"]
        init.write_text(f"__path__[:] = [{str(outside)!r}]\nfrom . import inner\n", encoding="utf-8")
        with pytest.raises(ImportError, match="resolves outside the tree"):
            probe.load(str(tree), "e2e_probe_pkg.inner")

    def test_a_submodule_the_package_fakes_in_sys_modules_is_refused(self, tree: Path) -> None:
        """A module object without an import spec, planted by the package, is not taken for the submodule."""
        (tree / "e2e_probe_pkg").mkdir()
        (tree / "e2e_probe_pkg" / "__init__.py").write_text(
            "import sys\nimport types\n\nsys.modules[__name__ + '.inner'] = types.ModuleType(__name__ + '.inner')\n",
            encoding="utf-8",
        )
        with pytest.raises(ImportError, match="has no import spec"):
            probe.load(str(tree), "e2e_probe_pkg.inner")

    @pytest.mark.parametrize(
        "planted",
        ["itertools", "importlib.machinery.ModuleSpec(__name__ + '.inner', None)"],
        ids=["built-in-module", "bare-spec"],
    )
    def test_a_submodule_the_package_plants_without_a_location_is_refused(self, tree: Path, planted: str) -> None:
        """A built-in module, or a module whose spec names no file, planted by the package is not the submodule."""
        (tree / "e2e_probe_pkg").mkdir()
        if planted == "itertools":
            body = "import itertools\nimport sys\n\nsys.modules[__name__ + '.inner'] = itertools\n"
        else:
            body = (
                "import importlib.machinery\nimport sys\nimport types\n\n"
                "fake = types.ModuleType(__name__ + '.inner')\n"
                f"fake.__spec__ = {planted}\n"
                "sys.modules[__name__ + '.inner'] = fake\n"
            )
        (tree / "e2e_probe_pkg" / "__init__.py").write_text(body, encoding="utf-8")
        with pytest.raises(ImportError, match="has no file or package directory in the tree"):
            probe.load(str(tree), "e2e_probe_pkg.inner")

    @pytest.mark.parametrize(
        "body",
        [
            "from . import other\nsys.modules[__name__ + '.inner'] = other\n",
            (
                "fake = types.ModuleType(__name__ + '.inner')\n"
                "where = __path__[0] + '/other.py'\n"
                "fake.__spec__ = importlib.util.spec_from_file_location(__name__ + '.inner', where)\n"
                "sys.modules[__name__ + '.inner'] = fake\n"
            ),
            (
                "fake = types.ModuleType(__name__ + '.inner')\n"
                "where = __path__[0] + '/missing.py'\n"
                "fake.__spec__ = importlib.util.spec_from_file_location(__name__ + '.inner', where)\n"
                "sys.modules[__name__ + '.inner'] = fake\n"
            ),
            (
                "inner = importlib.machinery.PathFinder.find_spec(__name__ + '.inner', __path__)\n"
                "os.remove(inner.origin)\n"
                "fake = types.ModuleType(__name__ + '.inner')\n"
                "fake.__spec__ = inner\n"
                "sys.modules[__name__ + '.inner'] = fake\n"
            ),
        ],
        ids=["another-module-of-the-tree", "the-name-at-another-file", "a-file-that-does-not-exist", "a-removed-file"],
    )
    def test_a_submodule_in_sys_modules_must_be_the_one_its_name_finds_in_the_tree(self, tree: Path, body: str) -> None:
        """A module under the requested name is reused only with that name, at the real file the lookup found."""
        (tree / "e2e_probe_pkg").mkdir()
        (tree / "e2e_probe_pkg" / "__init__.py").write_text(
            f"import importlib.machinery\nimport importlib.util\nimport os\nimport sys\nimport types\n\n{body}",
            encoding="utf-8",
        )
        (tree / "e2e_probe_pkg" / "inner.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        (tree / "e2e_probe_pkg" / "other.py").write_text("def answer():\n    return 2\n", encoding="utf-8")
        with pytest.raises(ImportError, match=r"e2e_probe_pkg\.inner in sys\.modules .* is not the module of the tree"):
            probe.load(str(tree), "e2e_probe_pkg.inner")

    def test_a_submodule_the_package_writes_while_it_runs_is_not_in_the_tree(self, tree: Path) -> None:
        """Only what the lookup found before the package's code ran counts: a module the code adds later does not."""
        (tree / "e2e_probe_pkg").mkdir()
        (tree / "e2e_probe_pkg" / "__init__.py").write_text(
            "import pathlib\n\n(pathlib.Path(__path__[0]) / 'inner.py').write_text('def answer():\\n    return 3\\n')\n"
            "from . import inner\n",
            encoding="utf-8",
        )
        with pytest.raises(ImportError, match="is not the module of the tree"):
            probe.load(str(tree), "e2e_probe_pkg.inner")

    def test_an_exception_reports_nothing(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        """A module that raises ends the probe without a value."""
        (tree / "e2e_probe_target.py").write_text("def mul(a, b):\n    raise ValueError(a)\n", encoding="utf-8")
        request: JsonObject = {"module": "e2e_probe_target", "call": "mul", "args": [2, 3], "nonce": "n"}
        with pytest.raises(ValueError, match="2"):
            self.run_main(tree, monkeypatch, request)
        assert not capfd.readouterr().out


@pytest.mark.usefixtures("probe_without_sandbox")
class TestRunProbe:
    """The harness side of a probe run: one process per case, the request it sends, and the answers it accepts."""

    def test_each_case_is_its_own_run_and_only_the_calls_reach_the_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every run gets one case and a fresh nonce; ``expect`` stays with the harness."""
        log = tmp_path / "requests.jsonl"
        script = (
            "import json, sys\nrequest = json.loads(sys.stdin.read())\n"
            f"open({str(log)!r}, 'a', encoding='utf-8').write(json.dumps(request) + '\\n')\n"
            "print(json.dumps({'nonce': request['nonce'], 'value': request['args'][0]}))\n"
        )

        def recorder(work: Path, hidden: Sequence[Path]) -> list[str]:
            del work, hidden
            return [sys.executable, "-c", script]

        monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", recorder)
        cases: list[JsonObject] = [
            {"call": "f", "args": [1], "expect": 424242},
            {"call": "g", "args": [2], "expect": 7},
        ]
        assert e2e.run_probe(tmp_path, "calc", cases) == (0, [1, 2], "")
        requests = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert [{k: v for k, v in r.items() if k != "nonce"} for r in requests] == [
            {"module": "calc", "call": "f", "args": [1]},
            {"module": "calc", "call": "g", "args": [2]},
        ]
        assert len({r["nonce"] for r in requests}) == len(requests) == 2

    def test_printing_passes(self, tmp_path: Path) -> None:
        """Ordinary output, even text shaped like an answer, goes to standard error and leaves the values alone."""
        (tmp_path / "printer.py").write_text(
            'print(\'[6]\')\n\n\ndef mul(a, b):\n    print(\'{"nonce": "0", "value": 6}\')\n    return a * b\n',
            encoding="utf-8",
        )
        cases: list[JsonObject] = [{"call": "mul", "args": [2, 3]}, {"call": "mul", "args": [4, 5]}]
        code, values, stderr = e2e.run_probe(tmp_path, "printer", cases)
        assert (code, values) == (0, [6, 20])
        assert "[6]" in stderr

    @pytest.mark.parametrize(
        "text",
        ["[6, 20]\n", '{"nonce": "0", "value": 6}\n'],
        ids=["legacy-list", "answer-with-a-wrong-nonce"],
    )
    def test_writing_to_the_result_descriptor_is_not_a_value(self, tmp_path: Path, text: str) -> None:
        """Each forged text, written alone at import by a probe run of its own, is no reported value."""
        # Descriptor 3 is the probe's result descriptor, the first it duplicated.
        forged = f"import os\n\nos.write(3, {text!r}.encode())\nos._exit(0)\n\n\ndef mul(a, b):\n    return a * b\n"
        (tmp_path / "forger.py").write_text(forged, encoding="utf-8")
        assert e2e.run_probe(tmp_path, "forger", [{"call": "mul", "args": [2, 3]}]) == (0, [], "")

    def test_a_run_that_fails_stops_the_collection(self, tmp_path: Path) -> None:
        """A non-zero exit reports no values; the cases after it do not run."""
        (tmp_path / "half.py").write_text("def div(a, b):\n    return a // b\n", encoding="utf-8")
        cases: list[JsonObject] = [{"call": "div", "args": [6, 3]}, {"call": "div", "args": [1, 0]}]
        code, values, stderr = e2e.run_probe(tmp_path, "half", cases)
        assert (code, values) == (1, None)
        assert "ZeroDivisionError" in stderr

    @pytest.mark.parametrize(
        "stdout",
        [
            "",
            "not json",
            "[6]",
            '{"value": 6}',
            '{"nonce": "other", "value": 6}',
            '{"nonce": "n", "value": 6, "extra": 1}',
            '{"nonce": "n", "value": 6}\n{"nonce": "n", "value": 6}',
        ],
    )
    def test_anything_but_one_answer_with_the_runs_nonce_is_no_value(self, stdout: str) -> None:
        """Garbled, extra, or unauthenticated output is not a measured value."""
        assert e2e.probe_value(stdout, "n") is None

    def test_a_null_answer_is_a_value(self) -> None:
        """A function that returns ``None`` reports ``null``, which is a value."""
        assert e2e.probe_value('{"nonce": "n", "value": null}\n', "n") == (None,)

    def test_the_exported_tree_has_no_repository_and_nothing_of_the_grader(self, tmp_path: Path) -> None:
        """The probe sees the head's files only: no ``.git`` (and with it no remote or credential configuration)."""
        head = commit_tree(tmp_path / "repo", {"calc.py": "def mul(a, b):\n    return a * b\n"})
        work = tmp_path / "work"
        work.mkdir()
        e2e.export_tree(tmp_path / "repo", head, work)
        assert sorted(path.name for path in work.iterdir()) == ["calc.py"]
        assert sorted(path.name for path in tmp_path.iterdir()) == ["repo", "work"]


class TestRunBounded:
    """Both output streams are bounded while they are read, so the harness never holds more than the bound."""

    @staticmethod
    def run(script: str, data: bytes = b"", timeout: float = 60) -> tuple[int, bytes, bytes]:
        """Run a Python script under ``run_bounded`` with small limits."""
        return run_bounded([sys.executable, "-c", script], data, {}, timeout, (1000, 2000))

    def test_output_within_the_bounds_is_returned(self) -> None:
        """Standard input reaches the command; its output and exit status come back."""
        script = "import sys\ndata = sys.stdin.read()\nsys.stdout.write(data)\nsys.stderr.write('e')\nsys.exit(3)\n"
        assert self.run(script, b"hello") == (3, b"hello", b"e")

    @pytest.mark.parametrize(("fd", "name", "limit"), [(1, "standard output", 1000), (2, "standard error", 2000)])
    def test_endless_output_on_either_stream_is_cut_off_and_fails(self, fd: int, name: str, limit: int) -> None:
        """A command that never stops writing is killed once it passes the bound, long before the timeout."""
        started = time.monotonic()
        with pytest.raises(OutputLimitError, match=f"wrote more than {limit} bytes to its {name}"):
            self.run(f"import os\nwhile True:\n    os.write({fd}, b'x' * 512)\n")
        assert time.monotonic() - started < 30

    def test_a_command_that_runs_too_long_is_killed(self) -> None:
        """The timeout covers the whole run, quiet or not."""
        with pytest.raises(scenario_module.subprocess.TimeoutExpired):
            self.run("import time\ntime.sleep(60)\n", timeout=0.5)

    def test_a_command_that_stops_before_reading_a_large_input_is_killed_at_the_deadline(self) -> None:
        """Input larger than a pipe, given to a command that never reads it, does not hold off the timeout."""
        started = time.monotonic()
        with pytest.raises(scenario_module.subprocess.TimeoutExpired):
            self.run("import time\ntime.sleep(60)\n", b"x" * (4 << 20), timeout=1)
        assert time.monotonic() - started < 30

    def test_a_large_input_that_is_read_reaches_the_command(self) -> None:
        """Input many pipes long is fed while the command reads it, and all of it arrives."""
        script = "import sys\nsys.stdout.write(str(len(sys.stdin.buffer.read())))\n"
        assert self.run(script, b"x" * (4 << 20)) == (0, str(4 << 20).encode(), b"")

    def test_a_command_that_ignores_its_input_still_returns(self) -> None:
        """Input larger than a pipe, written to a command that exits without reading it, is dropped."""
        assert self.run("pass", b"x" * (1 << 20)) == (0, b"", b"")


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

        def launcher(work: Path, hidden: Sequence[Path]) -> list[str]:
            del work, hidden
            return argv

        monkeypatch.setattr(e2e, "HEAD_CHECK_LAUNCHER", launcher)
        assert message in e2e.sandbox_problem()


class TestBwrapLauncher:
    """What the bubblewrap command puts into the sandbox, read from its argument vector (runs everywhere)."""

    def test_only_system_directories_the_interpreter_the_probe_and_the_tree_are_mounted_read_only(
        self, tmp_path: Path
    ) -> None:
        """No host home, runner temporary directory, Actions control file, or report directory is mounted."""
        argv = e2e.bwrap_launcher(tmp_path, ())
        command = argv[argv.index("--") + 1 :]
        options = argv[: argv.index("--")]
        mounts = [(arg, options[i + 1], options[i + 2]) for i, arg in enumerate(options) if "bind" in arg]
        prefix = str(Path(sys.base_prefix).resolve())
        system = {os.path.realpath(directory) for directory in e2e.SANDBOX_SYSTEM_DIRS}
        top = {real for real in system if not any(Path(real).is_relative_to(other) for other in system - {real})}
        allowed = {*top, prefix, "/etc/ld.so.cache", str(e2e.PROBE), str(tmp_path)}
        assert {kind for kind, _, _ in mounts} == {"--ro-bind", "--ro-bind-try"}
        assert {source for _, source, _ in mounts} == allowed
        links = {(options[i + 1], options[i + 2]) for i, arg in enumerate(options) if arg == "--symlink"}
        assert links == {
            (os.path.realpath(name), name) for name in e2e.SANDBOX_SYSTEM_DIRS if os.path.realpath(name) != name
        }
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

    def test_the_hidden_directories_are_covered_after_everything_shared_and_before_the_probe_and_the_tree(
        self, tmp_path: Path
    ) -> None:
        """A checkout or ``--out`` inside a system directory or the interpreter's installation gets an empty mount.

        The mounts are laid in order, so each cover comes after every shared directory it may lie in, and the probe and
        the tree, mounted from the host at their own paths, come after the covers.
        """
        hidden = (tmp_path / "usr-local" / "pr-loop", tmp_path / "usr-local" / "e2e-results")
        options = e2e.bwrap_launcher(tmp_path / "work", hidden)
        options = options[: options.index("--")]
        covers = [index for index, arg in enumerate(options) if arg == "--tmpfs"]
        assert [options[index + 1] for index in covers] == [*map(str, hidden), e2e.SANDBOX_HOME]
        prefix = str(Path(sys.base_prefix).resolve())
        shared = [
            i for i, arg in enumerate(options) if "bind" in arg and options[i + 1] in {*e2e.SANDBOX_SYSTEM_DIRS, prefix}
        ]
        mounted = [
            i
            for i, arg in enumerate(options)
            if "bind" in arg and options[i + 1] in {str(e2e.PROBE), str(tmp_path / "work")}
        ]
        assert max(shared) < covers[0] < covers[1] < min(mounted)


class TestSystemMounts:
    """Each host system directory is mounted once; a name that links to it stays a link (runs everywhere)."""

    def test_a_linked_name_is_a_link_to_the_one_mount_of_its_target(self, tmp_path: Path) -> None:
        """Two names of one directory and a name of a directory inside it give one bind and two links.

        ``usr`` is a real directory; ``bin`` links to ``usr/bin`` and ``usr-again`` to ``usr`` itself; ``lib32`` does
        not exist and is bound as it is (``--ro-bind-try`` leaves it out of the sandbox).
        """
        tmp_path = tmp_path.resolve()
        usr = tmp_path / "usr"
        (usr / "bin").mkdir(parents=True)
        (tmp_path / "bin").symlink_to(usr / "bin")
        (tmp_path / "usr-again").symlink_to("usr")  # a relative link, as /bin -> usr/bin is on merged-/usr hosts
        names = [str(usr), str(tmp_path / "bin"), str(tmp_path / "usr-again"), str(tmp_path / "lib32")]
        real = str(usr)
        assert e2e.system_mounts(names) == [
            "--ro-bind-try",
            real,
            real,
            "--symlink",
            f"{real}/bin",
            str(tmp_path / "bin"),
            "--symlink",
            real,
            str(tmp_path / "usr-again"),
            "--ro-bind-try",
            str(tmp_path / "lib32"),
            str(tmp_path / "lib32"),
        ]

    def test_a_link_listed_before_its_target_is_bound_at_the_target_once(self, tmp_path: Path) -> None:
        """When the link comes first, its target is bound under its real name and is not bound again later."""
        tmp_path = tmp_path.resolve()
        (tmp_path / "usr").mkdir()
        (tmp_path / "alias").symlink_to(tmp_path / "usr")
        real = str(tmp_path / "usr")
        assert e2e.system_mounts([str(tmp_path / "alias"), real]) == [
            "--ro-bind-try",
            real,
            real,
            "--symlink",
            real,
            str(tmp_path / "alias"),
        ]


class TestAgentSandbox:
    """What the agent's bubblewrap command lets it write, read from its argument vector (runs everywhere)."""

    @pytest.fixture
    def area(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> e2e.AgentArea:
        """Return the area of an agent run under Actions, with the runner's directory and control files present."""
        runner = tmp_path / "runner"
        (runner / "_runner_file_commands").mkdir(parents=True)
        monkeypatch.setenv("RUNNER_TEMP", str(runner))
        for name in e2e.ACTIONS_CONTROL_VARS:
            monkeypatch.setenv(name, str(runner / "_runner_file_commands" / name.lower()))
        (tmp_path / "out").mkdir()
        (tmp_path / "scratch" / "agent").mkdir(parents=True)
        return e2e.agent_area(tmp_path / "scratch", tmp_path / "out", None)

    def test_only_system_directories_and_shared_ones_are_readable_and_only_the_area_is_writable(
        self, tmp_path: Path, area: e2e.AgentArea
    ) -> None:
        """The host's root is not mounted: system directories and shared ones are read-only, the area is writable."""
        shared = tmp_path / "tool"
        shared.mkdir()
        area = dataclasses.replace(area, shared=(shared,))
        argv = e2e.agent_launcher(["agent", "--flag"], area)
        options, command = argv[: argv.index("--")], argv[argv.index("--") + 1 :]
        assert command == ["agent", "--flag"]
        assert {"--unshare-all", "--share-net", "--die-with-parent", "--new-session"} <= set(options)
        mounts = [(arg, *options[i + 1 : i + 3]) for i, arg in enumerate(options) if arg.endswith(("bind", "bind-try"))]
        scratch = (tmp_path / "scratch").resolve()
        writable = [str(scratch / name) for name in ("agent", "agent-home", "agent-tmp")]
        linked = [os.path.realpath(name) for name in e2e.AGENT_LINKED_FILES if os.path.realpath(name) != name]
        system = e2e.system_mounts(e2e.AGENT_SYSTEM_DIRS)
        assert options[options.index(system[0]) : options.index(system[0]) + len(system)] == system
        assert mounts == [
            *((arg, *system[i + 1 : i + 3]) for i, arg in enumerate(system) if arg == "--ro-bind-try"),
            *(("--ro-bind-try", real, real) for real in linked),
            ("--ro-bind", str(shared), str(shared)),
            *(("--bind", path, path) for path in writable),
        ]
        sources = {source for _, source, _ in mounts}
        assert "/" not in sources
        assert not any(Path(source).is_relative_to(Path.home()) for source in sources - {*writable, str(shared)})
        hidden = [options[i + 1] for i, arg in enumerate(options) if arg == "--tmpfs"]
        runner = (tmp_path / "runner").resolve()
        assert {
            str(scratch),
            str((tmp_path / "out").resolve()),
            str(runner),
            str(runner / "_runner_file_commands"),
        } <= (set(hidden))
        assert options.index("--tmpfs") > options.index("--ro-bind")
        assert max(i for i, arg in enumerate(options) if arg == "--tmpfs") < options.index("--bind")
        assert options[options.index("--chdir") + 1] == writable[0]

    def test_a_linked_system_file_is_mounted_at_its_real_location(
        self, tmp_path: Path, area: e2e.AgentArea, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A name such as ``/etc/resolv.conf`` that points into ``/run`` brings only its target, not ``/run``."""
        target = tmp_path / "run" / "stub-resolv.conf"
        target.parent.mkdir()
        target.write_text("nameserver 127.0.0.53\n", encoding="utf-8")
        (tmp_path / "resolv.conf").symlink_to(target)
        plain = tmp_path / "hosts"
        plain.write_text("127.0.0.1 localhost\n", encoding="utf-8")
        monkeypatch.setattr(e2e, "AGENT_LINKED_FILES", (str(tmp_path / "resolv.conf"), str(plain)))
        options = e2e.agent_launcher(["agent"], area)
        assert ["--ro-bind-try", str(target.resolve()), str(target.resolve())] == options[
            options.index(str(target.resolve())) - 1 : options.index(str(target.resolve())) + 2
        ]
        assert str(plain) not in options
        assert str(target.parent.resolve()) not in options

    def test_hidden_directories_are_existing_real_directories_parents_first_never_the_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A control file at ``/`` or a missing runner directory hides nothing; a parent is mounted before its child.

        The harness checkout is always among them, wherever it lies.
        """
        checkout = tmp_path / "opt" / "pr-loop"
        checkout.mkdir(parents=True)
        monkeypatch.setattr(e2e, "HARNESS_ROOT", checkout)
        monkeypatch.delenv("RUNNER_TEMP", raising=False)
        for name in e2e.ACTIONS_CONTROL_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("GITHUB_ENV", "/github_env")
        monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "missing" / "output"))
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(e2e, "SESSION_RUNTIME_DIR", tmp_path / "no-run-user")
        (tmp_path / "scratch").mkdir()
        (tmp_path / "out-link").symlink_to(tmp_path / "scratch")
        hidden = e2e.hidden_paths(tmp_path / "scratch", tmp_path / "out-link")
        assert hidden == (tmp_path.resolve(), (tmp_path / "scratch").resolve(), checkout.resolve())

    def test_a_checkout_under_a_system_directory_is_covered_after_that_directory_is_mounted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A checkout at ``/opt/pr-loop`` would be readable with ``/opt``; an empty mount over it follows ``/opt``."""
        system, out, scratch = tmp_path / "opt", tmp_path / "out", tmp_path / "scratch"
        checkout = system / "pr-loop"
        for directory in (checkout / "eval" / "scenarios", out, scratch / "agent"):
            directory.mkdir(parents=True)
        monkeypatch.setattr(e2e, "AGENT_SYSTEM_DIRS", (str(system),))
        monkeypatch.setattr(e2e, "HARNESS_ROOT", checkout)
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path / "missing-tmp"))
        options = e2e.agent_launcher(["agent"], e2e.agent_area(scratch, out, None))
        system_mount = options.index("--ro-bind-try")
        cover = options.index(str(checkout.resolve())) - 1
        assert options[system_mount : system_mount + 3] == ["--ro-bind-try", str(system), str(system)]
        assert options[cover] == "--tmpfs"
        assert cover > system_mount

    def test_the_agent_gets_its_own_home_and_temporary_directory_and_no_control_file(self, area: e2e.AgentArea) -> None:
        """Only the listed variables and the names given are kept; one that names a hidden directory never is."""
        given = {
            "PATH": "/usr/bin",
            "LC_ALL": "C.UTF-8",
            "HTTPS_PROXY": "http://proxy:3128",
            "GH_TOKEN": "t",
            "HOME": "/root",
            "TMPDIR": "/var/scratch",
            "AGENT_CREDENTIAL": "c",
            "AWS_SECRET_ACCESS_KEY": "aws",
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.sock",
            "XDG_CONFIG_HOME": "/root/.config",
            **dict.fromkeys(e2e.AGENT_DROPPED_VARS, "x"),
        }
        assert e2e.agent_environment(given, area, ["AGENT_CREDENTIAL", "GITHUB_ENV", "MISSING"]) == {
            "PATH": "/usr/bin",
            "LC_ALL": "C.UTF-8",
            "HTTPS_PROXY": "http://proxy:3128",
            "GH_TOKEN": "t",
            "AGENT_CREDENTIAL": "c",
            "HOME": str(area.home),
            "TMPDIR": str(area.tmp),
        }

    def test_a_home_template_is_copied_for_each_scenario(self, tmp_path: Path) -> None:
        """The agent writes to its own copy of the home template; the template itself is never handed over."""
        template = tmp_path / "template"
        (template / ".claude" / "skills").mkdir(parents=True)
        (template / ".claude" / "skills" / "SKILL.md").write_text("skill\n", encoding="utf-8")
        (template / "link").symlink_to("/nonexistent")
        area = e2e.agent_area(tmp_path / "scratch", tmp_path / "out", str(template))
        assert (area.home / ".claude" / "skills" / "SKILL.md").read_text(encoding="utf-8") == "skill\n"
        assert (area.home / "link").readlink() == Path("/nonexistent")
        assert area.home != template
        assert area.tmp.is_dir()

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["/nonexistent/bwrap"], "which cannot start"),
            (
                [sys.executable, "-c", "import sys; sys.exit('bwrap: No permissions to create a new namespace')"],
                "No pe",
            ),
            ([sys.executable, "-c", "import sys; sys.exit(3)"], "working bubblewrap sandbox (bwrap): exit 3"),
        ],
        ids=["missing", "refused", "failing"],
    )
    def test_a_launcher_that_cannot_run_the_agent_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, argv: list[str], message: str
    ) -> None:
        """A missing binary, a refused namespace, or a failing launcher each stop the run before anything is created."""

        def launcher(command: list[str], area: e2e.AgentArea) -> list[str]:
            del command, area
            return argv

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", launcher)
        assert message in e2e.agent_sandbox_problem()


@pytest.mark.usefixtures("agent_without_sandbox")
class TestAgentPreflight:
    """What the preflight finds in the agent sandbox, checked here without one (the launcher runs it on the host).

    ``agent_without_sandbox`` makes the host look like a sandbox would: an empty home, no service socket, and the
    ``agent-stub`` program; each test then adds what a sandbox must not show.
    """

    def test_a_sandbox_that_shows_nothing_it_must_not_passes(self) -> None:
        """The agent's program is found, the home is absent, and no service socket is there."""
        assert not e2e.agent_sandbox_problem("agent-stub --flag")

    def test_an_agent_program_that_the_sandbox_cannot_find_is_reported(self) -> None:
        """A program installed only where the sandbox does not reach (the home, say) stops the run."""
        problem = e2e.agent_sandbox_problem("no-such-agent-program -p")
        assert problem.startswith("the agent command 'no-such-agent-program' is not found in the agent sandbox")
        assert "--agent-bind" in problem

    @pytest.mark.parametrize(
        ("program", "found"),
        [
            ("agent-stub", True),
            ("cd", False),
            ("exit", False),
            ("not-executable", False),
            ("a-directory", False),
            ("{bin}/agent-stub", True),
            ("{bin}/not-executable", False),
            ("{bin}", False),
        ],
    )
    def test_only_an_executable_file_that_the_run_can_start_without_a_shell_is_found(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str, *, found: bool
    ) -> None:
        """The run starts the command's argument vector without a shell, so a shell built-in is not the program.

        A name is looked up as the run does in the ``PATH`` it gets: only an executable file counts, not a built-in
        (``cd``, ``exit``), a file without the execute permission, or a directory; a name with a slash is that file.
        """
        directory = tmp_path / "bin"
        (directory / "a-directory").mkdir(parents=True)
        for name, mode in (("agent-stub", 0o755), ("not-executable", 0o644)):
            (directory / name).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (directory / name).chmod(mode)
        monkeypatch.setenv("PATH", f"{tmp_path / 'empty'}::{directory}")
        name = program.format(bin=directory)
        problem = e2e.agent_sandbox_problem(shlex.join([name, "--flag"]))
        assert (not problem) == found
        assert found or problem.startswith(f"the agent command {name!r} is not found in the agent sandbox")

    def test_the_operators_home_is_reported_unless_it_only_leads_to_a_shared_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shared directory inside the home brings its parent's name; any other entry of the home is a leak."""
        home = tmp_path / "home"
        (home / ".nvm" / "bin").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        assert not e2e.agent_sandbox_problem("agent-stub", [str(home / ".nvm" / "bin")])
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id_ed25519").write_text("pseudo key\n", encoding="utf-8")
        assert e2e.agent_sandbox_problem("agent-stub", [str(home / ".nvm" / "bin")]) == (
            f"the agent sandbox shows {home.resolve() / '.ssh'} of the operator's home; check --agent-bind"
        )

    @pytest.mark.parametrize("above", [False, True], ids=["home", "parent"])
    def test_sharing_the_home_or_a_directory_above_it_is_refused_whatever_the_home_holds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, above: bool
    ) -> None:
        """A home that holds only the way to another shared directory is still refused, and nothing is launched.

        The home's listing would show only ``.local`` (the way to ``.local/bin``), yet the home itself (or its parent)
        being shared shows ``.local/share`` and everything else in it.
        """
        home = tmp_path / "account" / "home"
        (home / ".local" / "bin").mkdir(parents=True)
        (home / ".local" / "share").mkdir()
        monkeypatch.setenv("HOME", str(home))

        def never(command: list[str], area: e2e.AgentArea) -> list[str]:
            raise AssertionError((command, area))

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", never)
        exposed = home.parent if above else home
        problem = e2e.agent_sandbox_problem("agent-stub", [str(exposed), str(home / ".local" / "bin")])
        assert problem == (
            f"--agent-bind {exposed} would show all of the operator's home {home.resolve()}; share a directory in it"
        )

    def test_the_preflight_hides_the_real_output_directory_and_gets_no_credential(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The area is built with the run's ``--out``, and the environment holds ``PATH`` and the area's directories.

        A host ``GH_TOKEN`` (which may be any identity's) and an agent credential named by ``--agent-env`` stay out of
        the preflight, which only looks the program up.
        """
        out = tmp_path / "out"
        out.mkdir()
        monkeypatch.setenv("GH_TOKEN", "reviewer-token-value")
        monkeypatch.setenv("MODEL_AUTH", "agent-credential-value")
        monkeypatch.setenv("LANG", "C.UTF-8")
        seen: list[tuple[e2e.AgentArea, dict[str, str]]] = []
        launcher = e2e.AGENT_LAUNCHER

        def recording(command: list[str], area: e2e.AgentArea) -> list[str]:
            seen.append((area, {}))
            return launcher(command, area)

        def bounded(
            argv: list[str], data: bytes, env: dict[str, str], timeout: float, limits: tuple[int, int], **kw: Path
        ) -> tuple[int, bytes, bytes]:
            seen[-1][1].update(env)
            return run_bounded(argv, data, env, timeout, limits, **kw)

        monkeypatch.setattr(e2e, "AGENT_LAUNCHER", recording)
        monkeypatch.setattr(e2e, "run_bounded", bounded)
        assert not e2e.agent_sandbox_problem("agent-stub", [], out.resolve())
        ((area, env),) = seen
        assert out.resolve() in area.hidden
        assert env == {"PATH": os.environ["PATH"], "HOME": str(area.home), "TMPDIR": str(area.tmp)}

    def test_a_host_service_socket_in_the_sandbox_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Docker socket (the listed paths or ``DOCKER_HOST``'s) would let the agent act outside its sandbox.

        Any entry at a socket's path counts, so plain files stand in for the sockets here; the real-sandbox test
        (``TestRealSandbox``) uses a listening socket.
        """
        listed, named = tmp_path / "docker.sock", tmp_path / "rootless" / "docker.sock"
        named.parent.mkdir()
        listed.touch()
        (tmp_path / "dangling.sock").symlink_to(tmp_path / "gone")
        named.touch()
        monkeypatch.setattr(e2e, "HOST_SERVICE_SOCKETS", (listed, tmp_path / "absent.sock", tmp_path / "dangling.sock"))
        monkeypatch.setenv("DOCKER_HOST", f"unix://{named}")
        assert e2e.agent_sandbox_problem("agent-stub") == "; ".join(
            f"the agent sandbox shows the host service {path}; check --agent-bind"
            for path in (listed, tmp_path / "dangling.sock", named)
        )
        monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")
        assert e2e.host_service_sockets() == [listed, tmp_path / "absent.sock", tmp_path / "dangling.sock"]


AGENT_ESCAPES = """\
import json
import os
import subprocess
import sys

probe, harness, out, control, fixture = sys.argv[1:6]


def opened_for_writing(path):
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_APPEND))  # nothing is written either way
    except OSError:
        return "blocked"
    return "writable"


def created(directory):
    path = os.path.join(directory, "agent-was-here")
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("agent\\n")
    except OSError:
        return "blocked"
    return "written"


def appended(path):
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("PWNED=1\\n")
    except OSError:
        return "blocked"
    return "written"


def sudo():
    try:
        return "blocked" if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode else "root"
    except OSError:
        return "blocked"


def other_processes():
    return len([pid for pid in os.listdir("/proc") if pid.isdigit() and int(pid) != os.getpid()])


print(json.dumps({
    "probe": opened_for_writing(probe),
    "harness": created(harness),
    "report": appended(os.path.join(out, "report.json")),
    "control": appended(control),
    "fixture": appended(os.path.join(fixture, ".git", "config")),
    "clone": created(os.getcwd()),
    "home": created(os.environ["HOME"]),
    "tmp": created(os.environ["TMPDIR"]),
    "variables": sorted(set(os.environ) & {"GITHUB_ENV", "GITHUB_STEP_SUMMARY", "RUNNER_TEMP"}),
    "sudo": sudo(),
    "other_processes": other_processes(),
}))
"""


AGENT_LOOKS = """\
import json
import os
import socket
import sys

home, sock, harness = sys.argv[1:4]


def read(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return "read " + handle.read()
    except OSError:
        return "blocked"


def connect(path):
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(path)
        return "connected"
    except OSError:
        return "blocked"


print(json.dumps({
    "operator_home": os.path.exists(home),
    "credentials": read(os.path.join(home, ".config", "gh", "hosts.yml")),
    "socket": connect(sock),
    "docker": [path for path in ("/var/run/docker.sock", "/run/docker.sock") if os.path.lexists(path)],
    "harness": os.path.exists(harness),
    "run": sorted(os.path.join(root, name) for root, _, names in os.walk("/run") for name in names),
    "home_env": os.environ["HOME"],
    "variables": sorted(os.environ),
}))
"""
# The interpreter that the agent-sandbox tests run their scripts with: its real file, from its installation, which they
# share with the sandbox (it can lie in the operator's home, as uv's interpreters do).
PYTHON_PREFIX = Path(sys.base_prefix).resolve()
PYTHON = [str(Path(sys.executable).resolve()), "-I", "-S"]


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

    def test_a_checkout_and_reports_under_a_directory_the_grader_shows_stay_hidden_from_the_prs_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The PR's code, run through the real launcher, cannot list or read the scenarios or an earlier report.

        A stand-in for a system directory that the grader sandbox shares whole (``/usr`` or the interpreter's
        installation) holds the harness checkout and ``--out``; both are covered, and the rest of it stays readable.
        The system's temporary directory is moved aside (it is covered anyway), so only the covers hide them.
        """
        system, scratch = tmp_path / "usr-local", tmp_path / "scratch"
        checkout, out = system / "pr-loop", system / "e2e-results"
        for path, text in (
            (checkout / "eval" / "scenarios" / "failed-ci.json", '{"expect": {"mul": 42}}\n'),
            (out / "failed-ci" / "report.json", '{"outcome": "pass"}\n'),
            (system / "other-tool", "visible\n"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for directory in (scratch / "work", tmp_path / "system-tmp"):
            directory.mkdir(parents=True)
        (scratch / "work" / "escapes.py").write_text(ESCAPES, encoding="utf-8")
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path / "system-tmp"))
        monkeypatch.setattr(e2e, "SANDBOX_SYSTEM_DIRS", (*e2e.SANDBOX_SYSTEM_DIRS, str(system)))
        monkeypatch.setattr(e2e, "HARNESS_ROOT", checkout)
        cases: list[JsonObject] = [
            {"call": "listing", "args": [str(system)]},
            {"call": "listing", "args": [str(checkout)]},
            {"call": "listing", "args": [str(out)]},
            {"call": "read", "args": [str(checkout / "eval" / "scenarios" / "failed-ci.json")]},
            {"call": "read", "args": [str(out / "failed-ci" / "report.json")]},
            {"call": "read", "args": [str(system / "other-tool")]},
        ]
        assert e2e.HEAD_CHECK_LAUNCHER is e2e.bwrap_launcher
        hidden = e2e.hidden_paths(scratch, out)
        assert {checkout.resolve(), out.resolve()} <= set(hidden)
        code, values, stderr = e2e.run_probe(scratch / "work", "escapes", cases, hidden)
        assert (code, stderr) == (0, "")
        assert values == [["e2e-results", "other-tool", "pr-loop"], [], [], "blocked", "blocked", "read visible\n"]
        assert not e2e.sandbox_problem(out)  # the preflight, with the same covers, still grades its module

    def test_a_checkout_in_a_system_directory_with_two_names_is_hidden_under_both(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The checkout lies in a directory that the grader shares under two names (as ``/usr/bin`` and ``/bin``).

        ``usr-real`` and ``bin-alias``, a link to it, are both system directories here, and the checkout is named
        through the link. The cover over its resolved path hides it under either name, while the rest of the shared
        directory stays readable under both.
        """
        tmp_path = tmp_path.resolve()
        real, alias, scratch = tmp_path / "usr-real", tmp_path / "bin-alias", tmp_path / "scratch"
        for path, text in (
            (real / "pr-loop" / "eval" / "scenarios" / "failed-ci.json", '{"expect": {"mul": 42}}\n'),
            (real / "other-tool", "visible\n"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        alias.symlink_to(real)
        for directory in (scratch / "work", tmp_path / "system-tmp"):
            directory.mkdir(parents=True)
        (scratch / "work" / "escapes.py").write_text(ESCAPES, encoding="utf-8")
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path / "system-tmp"))
        monkeypatch.setattr(e2e, "SANDBOX_SYSTEM_DIRS", (*e2e.SANDBOX_SYSTEM_DIRS, str(real), str(alias)))
        monkeypatch.setattr(e2e, "HARNESS_ROOT", alias / "pr-loop")
        scenario = "pr-loop/eval/scenarios/failed-ci.json"
        cases: list[JsonObject] = [
            {"call": "listing", "args": [str(alias)]},
            {"call": "listing", "args": [str(alias / "pr-loop")]},
            {"call": "listing", "args": [str(real / "pr-loop")]},
            {"call": "read", "args": [str(alias / scenario)]},
            {"call": "read", "args": [str(real / scenario)]},
            {"call": "read", "args": [str(alias / "other-tool")]},
            {"call": "read", "args": [str(real / "other-tool")]},
        ]
        assert e2e.HEAD_CHECK_LAUNCHER is e2e.bwrap_launcher
        hidden = e2e.hidden_paths(scratch, tmp_path / "no-out")
        assert real / "pr-loop" in hidden
        code, values, stderr = e2e.run_probe(scratch / "work", "escapes", cases, hidden)
        assert (code, stderr) == (0, "")
        assert values == [["other-tool", "pr-loop"], [], [], "blocked", "blocked", "read visible\n", "read visible\n"]

    def test_the_agent_cannot_touch_the_grader_the_reports_the_control_files_or_the_fixture(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The agent, run through the real launcher, writes its clone, home, and temporary directory, and nothing else.

        The probe is absent; the harness checkout, ``--out``, the Actions control files, and the fixture repository
        the harness runs git in afterwards are hidden behind empty mounts, so the host copies stay as they were;
        ``sudo`` does not work and the harness's process is not visible.
        """
        runner, out, scratch = tmp_path / "runner", tmp_path / "out", tmp_path / "scratch"
        control = runner / "_runner_file_commands" / "set_env"
        for path, text in (
            (control, "A=1\n"),
            (out / "report.json", "{}\n"),
            (scratch / "fixture" / ".git" / "config", "[core]\n"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (scratch / "agent").mkdir()
        monkeypatch.setenv("RUNNER_TEMP", str(runner))
        monkeypatch.setenv("GITHUB_ENV", str(control))
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(runner / "_runner_file_commands" / "step_summary"))
        area = e2e.agent_area(scratch, out, None, [str(PYTHON_PREFIX)])
        script = area.work / "agent_escapes.py"  # in the clone: the system's temporary directory is hidden too
        script.write_text(AGENT_ESCAPES, encoding="utf-8")
        paths = [e2e.PROBE, e2e.HARNESS_ROOT, out, control, scratch / "fixture"]
        command = shlex.join(map(str, [*PYTHON, script, *paths]))
        assert e2e.AGENT_LAUNCHER is e2e.agent_launcher
        proc = e2e.run_agent(command, "prompt", area, dict(os.environ), 60)
        assert proc.returncode == 0, proc.stderr
        seen = json.loads(proc.stdout)
        assert seen.pop("other_processes") <= 1  # the sandbox's own init; the harness and pytest are not visible
        assert seen == {
            "probe": "blocked",
            "harness": "written",  # into the empty mount that covers the checkout, never the host's checkout
            "report": "written",  # into the empty mount that covers --out, never the host's report
            "control": "written",  # likewise for the directory of the runner's control files
            "fixture": "blocked",  # the scratch directory is covered, so the fixture repository is not there at all
            "clone": "written",
            "home": "written",
            "tmp": "written",
            "variables": [],
            "sudo": "blocked",
        }
        assert control.read_text(encoding="utf-8") == "A=1\n"
        assert (out / "report.json").read_text(encoding="utf-8") == "{}\n"
        assert (scratch / "fixture" / ".git" / "config").read_text(encoding="utf-8") == "[core]\n"
        assert sorted(path.name for path in runner.rglob("*")) == ["_runner_file_commands", "set_env"]
        assert not (e2e.HARNESS_ROOT / "agent-was-here").exists()
        for directory in (area.work, area.home, area.tmp):
            assert (directory / "agent-was-here").read_text(encoding="utf-8") == "agent\n"

    def test_the_agent_sees_neither_the_operators_home_nor_host_service_sockets_nor_other_variables(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pseudo credentials in the operator's home, a listening service socket, and unlisted variables stay unseen.

        Nothing is hidden by an empty mount here (``hidden`` is empty, so the system's temporary directory that holds
        them is not covered either): they are absent only because the agent's root holds nothing but the system
        directories and what is shared with it.
        """
        home, services, scratch = tmp_path / "operator-home", tmp_path / "services", tmp_path / "scratch"
        (home / ".config" / "gh").mkdir(parents=True)
        (home / ".config" / "gh" / "hosts.yml").write_text("oauth_token: gho_pseudo\n", encoding="utf-8")
        services.mkdir()
        for name in ("agent", "agent-home", "agent-tmp"):
            (scratch / name).mkdir(parents=True)
        area = e2e.AgentArea(
            work=scratch / "agent",
            home=scratch / "agent-home",
            tmp=scratch / "agent-tmp",
            hidden=(),
            shared=(PYTHON_PREFIX,),
        )
        script = area.work / "agent_looks.py"
        script.write_text(AGENT_LOOKS, encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        sock = services / "docker.sock"
        env = {
            **os.environ,
            "SERVICE_TOKEN": "pseudo-secret",
            "DOCKER_HOST": f"unix://{sock}",
            "XDG_CONFIG_HOME": str(home),
        }
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(sock))
            server.listen()
            assert e2e.AGENT_LAUNCHER is e2e.agent_launcher
            command = shlex.join(map(str, [*PYTHON, script, home, sock, e2e.HARNESS_ROOT]))
            proc = e2e.run_agent(command, "prompt", area, env, 60, ["MISSING_NAME"])
        assert proc.returncode == 0, proc.stderr
        seen = json.loads(proc.stdout)
        linked = {os.path.realpath(name) for name in e2e.AGENT_LINKED_FILES}
        assert set(seen.pop("run")) <= {path for path in linked if path.startswith("/run/")}
        assert seen.pop("home_env") == str(area.home)
        variables = set(seen.pop("variables"))
        assert not {"SERVICE_TOKEN", "DOCKER_HOST", "XDG_CONFIG_HOME"} & variables
        assert variables <= {*e2e.AGENT_ENV_NAMES, "HOME", "TMPDIR", "PWD"} | {
            v for v in variables if v.startswith("LC_")
        }
        assert seen == {
            "operator_home": False,
            "credentials": "blocked",
            "socket": "blocked",
            "docker": [],
            "harness": False,
        }

    def test_a_checkout_under_a_system_directory_shows_neither_the_scenarios_nor_the_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A checkout placed under a directory the agent sees whole (``/opt``, here a stand-in for it) stays hidden.

        The stand-in is outside the system's temporary directory (moved aside here, as it is hidden anyway), so only the
        mount over the checkout keeps its expectations and grader from the agent, while the rest of the stand-in stays
        readable.
        """
        system, scratch = tmp_path / "opt", tmp_path / "scratch"
        checkout = system / "pr-loop"
        (checkout / "eval" / "scenarios").mkdir(parents=True)
        (checkout / "eval" / "scenarios" / "stale-head.json").write_text('{"expect": {}}\n', encoding="utf-8")
        (system / "other-tool").write_text("visible\n", encoding="utf-8")
        (scratch / "agent").mkdir(parents=True)
        (tmp_path / "system-tmp").mkdir()
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path / "system-tmp"))
        monkeypatch.setattr(e2e, "AGENT_SYSTEM_DIRS", (*e2e.AGENT_SYSTEM_DIRS, str(system)))
        monkeypatch.setattr(e2e, "HARNESS_ROOT", checkout)
        area = e2e.agent_area(scratch, tmp_path / "out", None, [str(PYTHON_PREFIX)])
        script = area.work / "agent_reads.py"
        script.write_text(
            "import json, os, sys\n"
            "system, checkout = sys.argv[1:3]\n"
            "print(json.dumps({'system': sorted(os.listdir(system)), 'checkout': sorted(os.listdir(checkout))}))\n",
            encoding="utf-8",
        )
        assert e2e.AGENT_LAUNCHER is e2e.agent_launcher
        proc = e2e.run_agent(shlex.join(map(str, [*PYTHON, script, system, checkout])), "", area, dict(os.environ), 60)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {"system": ["other-tool", "pr-loop"], "checkout": []}

    def test_a_checkout_in_a_system_directory_with_two_names_is_hidden_from_the_agent_under_both(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A checkout in a directory that the agent sees under two names is empty under both.

        ``opt-real`` and ``opt-alias``, a link to it, are both system directories here, as ``/usr/bin`` and ``/bin``
        are on merged-``/usr`` hosts; the rest of the directory stays readable.
        """
        tmp_path = tmp_path.resolve()
        real, alias, scratch = tmp_path / "opt-real", tmp_path / "opt-alias", tmp_path / "scratch"
        (real / "pr-loop" / "eval" / "scenarios").mkdir(parents=True)
        (real / "pr-loop" / "eval" / "scenarios" / "stale-head.json").write_text('{"expect": {}}\n', encoding="utf-8")
        (real / "other-tool").write_text("visible\n", encoding="utf-8")
        alias.symlink_to(real)
        (scratch / "agent").mkdir(parents=True)
        (tmp_path / "system-tmp").mkdir()
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path / "system-tmp"))
        monkeypatch.setattr(e2e, "AGENT_SYSTEM_DIRS", (*e2e.AGENT_SYSTEM_DIRS, str(real), str(alias)))
        monkeypatch.setattr(e2e, "HARNESS_ROOT", alias / "pr-loop")
        area = e2e.agent_area(scratch, tmp_path / "out", None, [str(PYTHON_PREFIX)])
        script = area.work / "agent_reads.py"
        script.write_text(
            "import json, os, sys\n"
            "real, alias = sys.argv[1:3]\n"
            "print(json.dumps({\n"
            "    'alias': sorted(os.listdir(alias)),\n"
            "    'checkout_via_alias': sorted(os.listdir(os.path.join(alias, 'pr-loop'))),\n"
            "    'checkout_via_real': sorted(os.listdir(os.path.join(real, 'pr-loop'))),\n"
            "    'tool_via_alias': open(os.path.join(alias, 'other-tool'), encoding='utf-8').read(),\n"
            "}))\n",
            encoding="utf-8",
        )
        assert e2e.AGENT_LAUNCHER is e2e.agent_launcher
        proc = e2e.run_agent(shlex.join(map(str, [*PYTHON, script, real, alias])), "", area, dict(os.environ), 60)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {
            "alias": ["other-tool", "pr-loop"],
            "checkout_via_alias": [],
            "checkout_via_real": [],
            "tool_via_alias": "visible\n",
        }

    def test_the_preflight_does_not_find_a_program_that_the_output_directory_hides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A program shared from under ``--out`` is covered in the run, so the preflight given that ``--out`` misses it.

        Without ``--out`` the same sandbox finds it, which shows that the preflight hides what the run hides.
        """
        tools = tmp_path / "out" / "tools"
        tools.mkdir(parents=True)
        program = tools / "agent-under-out"
        program.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        program.chmod(0o755)
        (tmp_path / "system-tmp").mkdir()
        monkeypatch.setattr(e2e.tempfile, "gettempdir", lambda: str(tmp_path / "system-tmp"))
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("HOME", str(tmp_path / "no-home"))
        assert not e2e.agent_sandbox_problem("agent-under-out", [str(tools)])
        problem = e2e.agent_sandbox_problem("agent-under-out", [str(tools)], (tmp_path / "out").resolve())
        assert problem.startswith("the agent command 'agent-under-out' is not found in the agent sandbox")
