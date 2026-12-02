"""Tests for the grader probe and the sandbox that runs it on a PR's tree."""

from __future__ import annotations

import io
import json
import os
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


PKG_NAMES = ("e2e_probe_target", "e2e_probe_pkg", "e2e_probe_pkg.inner", "e2e_probe_ns", "e2e_probe_ns.mod")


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

        def recorder(work: Path) -> list[str]:
            del work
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
