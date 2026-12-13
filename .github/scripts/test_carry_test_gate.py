#!/usr/bin/env python3
"""Tests for carry_test_gate.py's sharded run and push-sync-branches.sh's lease.

Run: python .github/scripts/test_carry_test_gate.py -v (stdlib only; needs git and jq).
The sync runs them in its build job. They live here, not under tests/, so the gate never
counts them as a carried test file and upstream's suite never collects them.

The candidate run is faked (run_file answers from a table), so the sharded run and the
unsharded run can be compared on the same results: the merge must give the same verdict.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import carry_test_gate as gate

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
G = "tests/gateway"


def sh(*cmd: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=GIT_ENV, capture_output=True, text=True, check=check)


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


class Trees:
    """A candidate repo (base commit + a carry commit) and a worktree of the base commit."""

    def __init__(self, tmp: Path, base_files: dict[str, str], carry_files: dict[str, str], drop: tuple = ()):
        self.candidate, self.base = tmp / "cand", tmp / "base"
        self.candidate.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=self.candidate)
        write(self.candidate, base_files)
        sh("git", "add", "-A", cwd=self.candidate)
        sh("git", "commit", "-qm", "upstream", cwd=self.candidate)
        self.base_sha = sh("git", "rev-parse", "HEAD", cwd=self.candidate).stdout.strip()
        sh("git", "worktree", "add", "-q", "--detach", str(self.base), self.base_sha, cwd=self.candidate)
        write(self.candidate, carry_files)
        for rel in drop:
            (self.candidate / rel).unlink()
        sh("git", "add", "-A", cwd=self.candidate)
        sh("git", "commit", "-qm", "carry", cwd=self.candidate)


class FakeRuns:
    """run_file from a table: (tree, target) -> the failing nodes of each successive call."""

    def __init__(self, trees: Trees, cand: dict, base: dict, alone: dict):
        self.trees, self.lock, self.calls = trees, threading.Lock(), []
        self.table = {("cand", t): [v] for t, v in cand.items()}
        self.table.update({("base", t): [v] for t, v in base.items()})
        for t, v in alone.items():  # a re-run alone on the candidate: after the candidate run if the same target
            self.table.setdefault(("cand", t), []).append(v)
        self.seen: dict = {}

    def __call__(self, python: str, tree: Path, target: str, workdir: Path) -> set[str]:
        side = "cand" if Path(tree) == self.trees.candidate else "base"
        with self.lock:
            self.calls.append((side, target))
            n = self.seen.get((side, target), 0)
            self.seen[(side, target)] = n + 1
            answers = self.table.get((side, target), [])
            return set(answers[n]) if n < len(answers) else set()


def fake_python(tmp: Path, ok: bool = True) -> str:
    """An interpreter stand-in for the shard's `python -m pytest --version` probe."""
    path = tmp / ("python-ok" if ok else "python-broken")
    path.write_text("#!/bin/sh\nexit 0\n" if ok else "#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n")
    path.chmod(0o755)
    return str(path)


def fake_ruff(tmp: Path) -> str:
    """ruff's JSON output: one F821 finding in a tree that has a `.ruff-finding` file, none elsewhere."""
    path = tmp / "ruff"
    finding = '[{"filename": "%s/x.py", "code": "F821", "message": "Undefined name `x`"}]'
    path.write_text(f"#!/bin/sh\nif [ -f .ruff-finding ]; then printf '{finding}' \"$PWD\"; else echo '[]'; fi\n")
    path.chmod(0o755)
    return str(path)


def run_gate(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with mock.patch.object(sys, "argv", ["carry_test_gate.py", *argv]), contextlib.redirect_stdout(out):
        try:
            rc = gate.main()
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return rc, out.getvalue()


SCOPE_FILES = {f"{G}/test_f{i}.py": f"def test_x():\n    assert {i}\n" + "#" * (i * 500) for i in range(12)}


class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gate-test-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.python, self.ruff = fake_python(self.tmp), fake_ruff(self.tmp)

    def trees(self, carry: dict | None = None, drop: tuple = ()) -> Trees:
        return Trees(self.tmp, SCOPE_FILES, {"tests/tools/test_carried.py": "def test_c():\n    pass\n",
                                             **(carry or {})}, drop)

    def common(self, t: Trees) -> list[str]:
        return ["--candidate", str(t.candidate), "--base", str(t.base), "--python", self.python,
                "--ruff", self.ruff, "--jobs", "3"]

    def unsharded(self, t: Trees, fake: FakeRuns) -> dict:
        report = self.tmp / "unsharded.json"
        with mock.patch.object(gate, "run_file", fake):
            rc, out = run_gate(*self.common(t), "--report", str(report))
        result = json.loads(report.read_text())
        self.assertEqual(rc, 0 if result["passed"] else 1, out)
        return result

    def shard_all(self, t: Trees, fake: FakeRuns, n: int, out_dir: Path) -> None:
        # out_dir is not created here: the workflow hands each shard a path in a directory nothing made.
        with mock.patch.object(gate, "run_file", fake):
            for i in range(1, n + 1):
                rc, out = run_gate(*self.common(t), "--shard", f"{i}/{n}", "--report", str(out_dir / f"shard-{i}.json"))
                self.assertEqual(rc, 0, out)

    def merged(self, t: Trees, fake: FakeRuns, n: int, out_dir: Path) -> tuple[int, str, dict | None]:
        report = self.tmp / "merged.json"
        report.unlink(missing_ok=True)
        with mock.patch.object(gate, "run_file", fake):
            rc, out = run_gate(*self.common(t), "--merge", str(out_dir), "--shard-count", str(n), "--report", str(report))
        return rc, out, json.loads(report.read_text()) if report.is_file() else None


def f(i: int) -> str:
    return f"{G}/test_f{i}.py"


CAND = {
    f(0): {f"{f(0)}::test_x"},                                    # fails upstream too
    f(1): {f"{f(1)}::TestA::test_y"},                             # fork-only, fails alone: broken
    f(2): {f"{f(2)}::test_z"},                                    # fork-only, passes alone: noise
    f(3): {f(3)},                                                 # collection error, upstream too
    f(4): {f"{f(4)}::test_a", f"{f(4)}::test_b"},                 # upstream fails the whole file
    f(5): {f"{f(5)}::<timeout 600s>"},                            # timeout, fork-only, again alone
    f(6): {f"{f(6)}::<exit 3>"},                                  # crash, upstream too
    f(7): {f(7)},                                                 # collection error, fork-only: re-runs the file
    "tests/tools/test_carried.py": {"tests/tools/test_carried.py::test_c"},  # carry's own file: no base run
}
BASE = {f(0): {f"{f(0)}::test_x"}, f(3): {f(3)}, f(4): {f(4)}, f(6): {f"{f(6)}::<exit 3>"}}
ALONE = {f"{f(1)}::TestA::test_y": {f"{f(1)}::TestA::test_y"}, f"{f(2)}::test_z": set(),
         f"{f(5)}::<timeout 600s>": {f"{f(5)}::<timeout 600s>"}, f(7): {f(7)},
         "tests/tools/test_carried.py::test_c": {"tests/tools/test_carried.py::test_c"}}


def comparable(report: dict) -> dict:
    return {k: v for k, v in report.items() if k not in ("seconds", "shards")}


class MergeVerdict(GateCase):
    """The merge gives the unsharded verdict on the same results."""

    def check_same(self, t: Trees, cand: dict, base: dict, alone: dict, n: int = 3) -> tuple[dict, dict, FakeRuns]:
        expected = self.unsharded(t, FakeRuns(t, cand, base, alone))
        out_dir = self.tmp / "shards"
        self.shard_all(t, FakeRuns(t, cand, base, alone), n, out_dir)
        # The merge does not run the candidate run: its only candidate calls are the re-runs alone.
        merge_fake = FakeRuns(t, {}, base, alone)
        rc, out, merged = self.merged(t, merge_fake, n, out_dir)
        self.assertIsNotNone(merged, out)
        self.assertEqual(rc, 0 if merged["passed"] else 1, out)
        self.assertEqual(merged["shards"], n)
        self.assertEqual(comparable(merged), comparable(expected))
        self.assertLessEqual({tg for side, tg in merge_fake.calls if side == "cand"},
                             set(expected["fork_only"]) | set(expected["order_dependent"]))
        return expected, merged, merge_fake

    def test_mixed_failures_same_verdict(self) -> None:
        t = self.trees()
        expected, _, merge_fake = self.check_same(t, CAND, BASE, ALONE)
        self.assertFalse(expected["passed"])
        self.assertEqual(expected["files"], 13)
        self.assertEqual(expected["fork_only"], sorted([f"{f(1)}::TestA::test_y", f"{f(5)}::<timeout 600s>", f(7),
                                                        "tests/tools/test_carried.py::test_c"]))
        self.assertEqual(expected["order_dependent"], [f"{f(2)}::test_z"])
        self.assertEqual(expected["upstream_too"], 5)
        self.assertEqual(expected["candidate_failed"], sorted(n for v in CAND.values() for n in v))
        self.assertEqual(expected["base_failed"], sorted(n for v in BASE.values() for n in v))
        # The merge re-ran on the base only the candidate's failing files the base has.
        self.assertEqual(sorted(tg for side, tg in merge_fake.calls if side == "base"),
                         sorted(k for k in CAND if k.startswith(G)))

    def test_all_upstream_passes(self) -> None:
        t = self.trees()
        cand = {k: v for k, v in CAND.items() if k in BASE}
        expected, _, _ = self.check_same(t, cand, BASE, {})
        self.assertTrue(expected["passed"])
        self.assertEqual(expected["fork_only"], [])

    # The isolation re-run is capped at 300 fork-only failures (literal, not the constant).
    def test_isolation_cap(self) -> None:
        # 301 fork-only failures, every one passing alone: none re-runs, all fail the gate.
        t = self.trees()
        many = {f"{f(8)}::test_{i}" for i in range(301)}
        expected, merged, merge_fake = self.check_same(t, {f(8): many}, {}, {})
        self.assertFalse(expected["passed"])
        self.assertFalse(merged["passed"])
        self.assertEqual(len(expected["fork_only"]), 301)
        self.assertEqual(expected["order_dependent"], [])
        self.assertFalse([c for c in merge_fake.calls if c[0] == "cand"], "over the cap nothing re-runs alone")

    def test_isolation_cap_boundary(self) -> None:
        # Exactly 300 still re-run alone; all pass alone, so the gate passes.
        t = self.trees()
        many = {f"{f(8)}::test_{i}" for i in range(300)}
        expected, merged, _ = self.check_same(t, {f(8): many}, {}, {})
        self.assertTrue(expected["passed"])
        self.assertTrue(merged["passed"])
        self.assertEqual(expected["fork_only"], [])
        self.assertEqual(len(expected["order_dependent"]), 300)

    # Each check below fails the gate on its own: no test fails, and no other check finds anything.
    def only(self, t: Trees, finding: str) -> dict:
        expected, merged, _ = self.check_same(t, {}, {}, {})
        for report in (expected, merged):
            self.assertFalse(report["passed"])
            self.assertEqual(report["fork_only"], [])
            for key in ("missing_upstream_tests", "ruff_fork_only", "imports_fork_only"):
                self.assertEqual(bool(report[key]), key == finding, key)
        return expected

    def test_missing_upstream_file_alone_fails(self) -> None:
        expected = self.only(self.trees(drop=(f(11),)), "missing_upstream_tests")
        self.assertEqual(expected["missing_upstream_tests"], [f(11)])

    def test_unresolved_import_alone_fails(self) -> None:
        t = self.trees(carry={"tests/tools/helper.py": "from tests.gateway.test_f0 import nothing_here\n"})
        expected = self.only(t, "imports_fork_only")
        self.assertEqual(expected["imports_fork_only"], [["tests/tools/helper.py", "tests.gateway.test_f0", "nothing_here"]])

    def test_ruff_finding_alone_fails(self) -> None:
        expected = self.only(self.trees(carry={".ruff-finding": ""}), "ruff_fork_only")
        self.assertEqual(expected["ruff_fork_only"], [["x.py", "F821", "Undefined name `x`"]])

    def test_upstream_ruff_finding_passes(self) -> None:
        t = Trees(self.tmp, {**SCOPE_FILES, ".ruff-finding": ""}, {"tests/tools/test_carried.py": "def test_c():\n    pass\n"})
        expected, _, _ = self.check_same(t, {}, {}, {})
        self.assertTrue(expected["passed"])
        self.assertEqual(expected["ruff_fork_only"], [])


class MergeRefuses(GateCase):
    """B3 / A10: a merge that is not exactly this candidate's N shards exits 2 and says why."""

    N = 3

    def setUp(self) -> None:
        super().setUp()
        self.t = self.trees()
        self.dir = self.tmp / "shards"
        self.shard_all(self.t, FakeRuns(self.t, CAND, BASE, ALONE), self.N, self.dir)
        self.shard = {i: self.dir / f"shard-{i}.json" for i in range(1, self.N + 1)}

    def edit(self, i: int, change) -> None:
        data = json.loads(self.shard[i].read_text())
        change(data)
        self.shard[i].write_text(json.dumps(data))

    def refused(self, *needles: str, n: int | None = None) -> None:
        rc, out, merged = self.merged(self.t, FakeRuns(self.t, {}, BASE, ALONE), n or self.N, self.dir)
        self.assertEqual(rc, 2, out)
        self.assertIsNone(merged, "a refused merge writes no report")
        self.assertIn("merge refused", out)
        for needle in needles:
            self.assertIn(needle, out)

    def test_intact_shards_merge(self) -> None:
        rc, out, merged = self.merged(self.t, FakeRuns(self.t, {}, BASE, ALONE), self.N, self.dir)
        self.assertIn(rc, (0, 1), out)
        self.assertEqual(merged["files"], 13)

    def test_missing_shard(self) -> None:
        self.shard[2].unlink()
        self.refused("no result for shard(s) 2 of 3")

    def test_truncated_shard(self) -> None:
        text = self.shard[1].read_text()
        self.shard[1].write_text(text[: len(text) // 2])
        self.refused("unreadable shard result", "no result for shard(s) 1 of 3")

    def test_shard_lost_files(self) -> None:
        dropped = []
        self.edit(3, lambda d: dropped.append(d["files"].popitem()[0]))
        self.refused(f"{dropped[0]} has no shard result")

    def test_extra_file(self) -> None:
        self.edit(1, lambda d: d["files"].__setitem__("tests/gateway/test_not_in_scope.py", {"failed": [], "seconds": 1}))
        self.refused("tests/gateway/test_not_in_scope.py is not in the gate's scope")

    def test_duplicate_file(self) -> None:
        one = next(iter(json.loads(self.shard[1].read_text())["files"]))
        self.edit(2, lambda d: d["files"].__setitem__(one, {"failed": [], "seconds": 1}))
        self.refused(f"{one} is in shard 1 and shard 2")

    def test_duplicate_shard_index(self) -> None:
        self.edit(3, lambda d: d.__setitem__("shard", 1))
        self.refused("shard 1 appears twice", "no result for shard(s) 3 of 3")

    def test_wrong_candidate(self) -> None:
        self.edit(2, lambda d: d.__setitem__("candidate", "0" * 40))
        self.refused("candidate '" + "0" * 40)

    def test_wrong_base(self) -> None:
        self.edit(2, lambda d: d.__setitem__("base", "1" * 40))
        self.refused("base '" + "1" * 40)

    def test_wrong_script(self) -> None:
        self.edit(1, lambda d: d.__setitem__("script_sha256", "f" * 64))
        self.refused("script_sha256 '" + "f" * 64)

    def test_wrong_scope(self) -> None:
        self.edit(1, lambda d: d.__setitem__("scope", ["tests/gateway"]))
        self.refused("scope ['tests/gateway']")

    def test_wrong_shard_count(self) -> None:
        self.refused("shards 3, expected 4", n=4)

    def test_failure_list_missing(self) -> None:
        one = next(iter(json.loads(self.shard[2].read_text())["files"]))
        self.edit(2, lambda d: d["files"].__setitem__(one, {"seconds": 1}))
        self.refused(f"shard 2: no failure list for {one}")

    def test_not_a_shard_result(self) -> None:
        (self.dir / "stray.json").write_text("{}")
        self.refused("stray.json: not a shard result")


class Partition(GateCase):
    def test_same_cover_every_time(self) -> None:
        t = self.trees()
        files = gate.discover(t.candidate, list(gate.DEFAULT_SCOPE), ["tests/tools/test_carried.py"])
        for n in (1, 2, 3, 4, 13, 20):
            slices = gate.partition(t.candidate, files, n)
            self.assertEqual(slices, gate.partition(t.candidate, list(reversed(files)), n))
            flat = [x for s in slices for x in s]
            self.assertEqual(sorted(flat), files)
            self.assertEqual(len(flat), len(set(flat)))
            self.assertEqual(len(slices), n)
            if n <= len(files):
                self.assertTrue(all(slices), f"an empty slice for {n} shards")

    def test_weights_file_first_then_size(self) -> None:
        t = self.trees(carry={gate.SLICE_WEIGHTS: json.dumps({f(0): 256, f(1): 64})})
        files = gate.discover(t.candidate, list(gate.DEFAULT_SCOPE), [])
        slices = gate.partition(t.candidate, files, 2)
        self.assertEqual(slices[0][0], f(0))  # longest first, alone in its shard for a while
        self.assertEqual(slices[1][0], f(1))
        # Unlisted files by size, largest first (test_f11 is the largest).
        self.assertEqual(slices[1][1], f(11))

    def test_no_weights_file_uses_size(self) -> None:
        t = self.trees()
        files = gate.discover(t.candidate, list(gate.DEFAULT_SCOPE), [])
        first = [s[0] for s in gate.partition(t.candidate, files, 3)]
        self.assertEqual(first, [f(11), f(10), f(9)])


class ShardRun(GateCase):
    def test_writes_its_slice_longest_first(self) -> None:
        t = self.trees()
        fake = FakeRuns(t, CAND, BASE, ALONE)
        out_dir = self.tmp / "s"
        self.shard_all(t, fake, 2, out_dir)
        files = gate.discover(t.candidate, list(gate.DEFAULT_SCOPE), ["tests/tools/test_carried.py"])
        for i, expected in enumerate(gate.partition(t.candidate, files, 2), start=1):
            data = json.loads((out_dir / f"shard-{i}.json").read_text())
            self.assertEqual(list(data["files"]), expected)
            self.assertEqual((data["shard"], data["shards"], data["candidate"]),
                             (i, 2, sh("git", "rev-parse", "HEAD", cwd=t.candidate).stdout.strip()))
            self.assertEqual(data["script_sha256"], gate.script_sha256())
            for name, record in data["files"].items():
                self.assertEqual(record["failed"], sorted(CAND.get(name, set())))
                self.assertIsInstance(record["seconds"], float)

    def test_exits_0_when_tests_fail(self) -> None:
        t = self.trees()
        with mock.patch.object(gate, "run_file", lambda *a: {"x::y"}):
            rc, out = run_gate(*self.common(t), "--shard", "1/2", "--report", str(self.tmp / "s.json"))
        self.assertEqual(rc, 0, out)

    def test_pytest_does_not_start(self) -> None:
        t = self.trees()
        argv = self.common(t)
        argv[argv.index("--python") + 1] = fake_python(self.tmp, ok=False)
        rc, out = run_gate(*argv, "--shard", "1/2", "--report", str(self.tmp / "s.json"))
        self.assertEqual(rc, 2)
        self.assertIn("pytest does not start", out)
        self.assertFalse((self.tmp / "s.json").exists())

    def test_empty_slice_refused(self) -> None:
        t = self.trees()
        with mock.patch.object(gate, "partition", lambda tree, files, n: [list(files)] + [[]] * (n - 1)):
            rc, out = run_gate(*self.common(t), "--shard", "2/2", "--report", str(self.tmp / "s.json"))
        self.assertEqual(rc, 2)
        self.assertIn("is empty", out)

    def test_workflow_report_path(self) -> None:
        # The shard step's --report: $RUNNER_TEMP/carry-gate-shard/shard-<i>.json, on a fresh runner.
        t = self.trees()
        runner_temp = self.tmp / "runner-temp"
        runner_temp.mkdir()
        report = runner_temp / "carry-gate-shard" / "shard-1.json"
        with mock.patch.object(gate, "run_file", lambda *a: set()):
            rc, out = run_gate(*self.common(t), "--shard", "1/2", "--report", str(report))
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(report.read_text())["shard"], 1)

    def test_unwritable_report(self) -> None:
        t = self.trees()
        (self.tmp / "a-file").write_text("")
        with mock.patch.object(gate, "run_file", lambda *a: set()):
            rc, out = run_gate(*self.common(t), "--shard", "1/2", "--report", str(self.tmp / "a-file" / "s.json"))
        self.assertEqual(rc, 2)
        self.assertIn("cannot write the shard result", out)

    def test_bad_shard_arguments(self) -> None:
        t = self.trees()
        for bad in (["--shard", "3/2", "--report", "x"], ["--shard", "1/2"], ["--shard", "a/b", "--report", "x"],
                    ["--merge", str(self.tmp)]):
            with contextlib.redirect_stderr(io.StringIO()):
                rc, _ = run_gate(*self.common(t), *bad)
            self.assertEqual(rc, 2, bad)


class PushLease(unittest.TestCase):
    """B8: push-sync-branches.sh pushes both refs or neither, leased on the pre-rebase origin shas."""

    SCRIPT = HERE / "push-sync-branches.sh"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="push-test-")
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.remote, self.seed, self.work = tmp / "origin.git", tmp / "seed", tmp / "work"
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        sh("git", "init", "-q", "-b", "main", str(self.seed))
        sh("git", "commit", "-q", "--allow-empty", "-m", "upstream", cwd=self.seed)
        sh("git", "branch", "ops-overlay", cwd=self.seed)
        sh("git", "push", "-q", str(self.remote), "main", "ops-overlay", cwd=self.seed)
        sh("git", "clone", "-q", str(self.remote), str(self.work))
        w = self.work
        self.origin_main = self.rev("origin/main")
        self.origin_ops = self.rev("origin/ops-overlay")
        # The build: a rebased ops-overlay and a rebuilt main, both new commits.
        sh("git", "checkout", "-q", "-B", "ops-overlay", "origin/ops-overlay", cwd=w)
        sh("git", "commit", "-q", "--allow-empty", "-m", "overlay", cwd=w)
        sh("git", "checkout", "-q", "-B", "main", "origin/main", cwd=w)
        sh("git", "commit", "-q", "--allow-empty", "-m", "integration", cwd=w)
        self.cand, self.ops = self.rev("main"), self.rev("ops-overlay")
        self.report = tmp / "carry-test-gate.json"
        self.report.write_text(json.dumps({"candidate": self.cand, "passed": True}))

    def rev(self, ref: str) -> str:
        return sh("git", "rev-parse", ref, cwd=self.work).stdout.strip()

    def remote_refs(self) -> dict[str, str]:
        out = sh("git", "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", cwd=self.remote).stdout
        return dict(line.split() for line in out.splitlines())

    def push(self, cand: str | None = None, ops: str | None = None, origin_main: str | None = None,
             origin_ops: str | None = None) -> subprocess.CompletedProcess:
        env = {**GIT_ENV, "OPS_OVERLAY_BRANCH": "ops-overlay", "INTEGRATION_BRANCH": "main"}
        return subprocess.run(["bash", str(self.SCRIPT), str(self.report), cand or self.cand, ops or self.ops,
                               self.origin_main if origin_main is None else origin_main,
                               self.origin_ops if origin_ops is None else origin_ops],
                              cwd=self.work, env=env, capture_output=True, text=True, check=False)

    def move_on_origin(self, branch: str) -> str:
        sh("git", "fetch", "-q", str(self.remote), f"{branch}", cwd=self.seed)
        sh("git", "checkout", "-q", "-B", branch, "FETCH_HEAD", cwd=self.seed)
        sh("git", "commit", "-q", "--allow-empty", "-m", f"someone moved {branch}", cwd=self.seed)
        sh("git", "push", "-q", str(self.remote), f"{branch}:{branch}", cwd=self.seed)
        return sh("git", "rev-parse", branch, cwd=self.seed).stdout.strip()

    def test_pushes_both(self) -> None:
        r = self.push()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.remote_refs(), {"refs/heads/main": self.cand, "refs/heads/ops-overlay": self.ops})

    def test_refuses_when_main_moved(self) -> None:
        moved = self.move_on_origin("main")
        before = self.remote_refs()
        r = self.push()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("stale info", r.stderr)
        self.assertEqual(self.remote_refs(), before)
        self.assertEqual(before["refs/heads/main"], moved)
        self.assertEqual(before["refs/heads/ops-overlay"], self.origin_ops)

    def test_refuses_when_ops_overlay_moved(self) -> None:
        moved = self.move_on_origin("ops-overlay")
        before = self.remote_refs()
        r = self.push()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("stale info", r.stderr)
        self.assertEqual(self.remote_refs(), before)
        self.assertEqual(before["refs/heads/ops-overlay"], moved)
        self.assertEqual(before["refs/heads/main"], self.origin_main)

    def test_refuses_another_candidate(self) -> None:
        before = self.remote_refs()
        for kwargs in ({"cand": self.origin_main}, {"ops": self.origin_ops}):
            r = self.push(**kwargs)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("refusing to push", r.stdout)
        self.report.write_text(json.dumps({"candidate": self.origin_main}))
        r = self.push()
        self.assertIn("the gate report names", r.stdout)
        self.assertEqual(self.remote_refs(), before)

    def test_refuses_empty_lease(self) -> None:
        before = self.remote_refs()
        r = self.push(origin_main="")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not a commit sha", r.stdout)
        self.assertEqual(self.remote_refs(), before)


if __name__ == "__main__":
    unittest.main()
