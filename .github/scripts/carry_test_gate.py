#!/usr/bin/env python3
"""Fork-vs-upstream gate for the integration build.

Runs the gate's test scope on the candidate tree (upstream main + ops-overlay + the carried
branches) and fails only on what the carries broke: a test that fails on the candidate but not
on plain upstream at the same base, or an undefined name (ruff F821/F823) the candidate adds.

  1. Each test file in scope runs in its own pytest process on the candidate.
  2. Each file with a failure runs again on the upstream base tree. A failure that also happens
     there is upstream's, not ours.
  3. Each remaining (fork-only) failure runs again alone on the candidate. One that passes alone
     is order-dependent noise (batched telegram tests are, even on upstream): reported, not fatal.
  4. ruff F821/F823 on both trees; findings are compared by file, code and message, so a line
     shift is not a new finding.
  5. Every `from <local module> import <name>` in both trees, lazy imports inside functions
     included, is resolved statically against the tree's own files. An import the candidate
     cannot resolve and the base can fails the gate (compared by file, module and name). This is
     the class that broke the reconnect watcher: a lazy import no test reaches.

Scope: every test_*.py under each --scope directory, plus every test file the candidate adds or
changes against the base (the carries' own tests, wherever they live). A test file in scope on the
base that the candidate lacks fails the gate too, unless DELETED_TEST_ALLOWLIST names it with a
reason: a rebase that loses an upstream test file would otherwise drop its tests unseen.

usage: carry_test_gate.py --candidate DIR --base DIR [--python PY] [--ruff CMD] [--jobs N] [--report FILE]
                          [--shard I/N | --merge DIR --shard-count N]

Exit 0 when there is no fork-only failure, missing upstream test file, ruff finding or unresolved
import, 1 otherwise, 2 on a
usage or setup error. Stdlib only: it runs from a copy outside the trees it checks.

Sharded run (the sync splits step 1 across jobs; the verdict is the same):
  --shard I/N  runs only shard I of N of the candidate run and writes the per-file results to
               --report. Every shard computes the same partition from the candidate tree: weights
               from upstream's scripts/run_tests_slice_weights.json, file size for files it does
               not list, longest first. It exits 0 when its tests fail (failures are data) and 2
               on a setup or write error.
  --merge DIR  reads the N shard results under DIR instead of running step 1, then runs steps 2-5
               and gives the verdict. It refuses (exit 2) unless there are exactly N results, each
               for this candidate, base, scope and gate script, no file twice, and together
               exactly the scope it computes itself: a lost shard fails the gate, never shrinks it.
"""

from __future__ import annotations

import argparse
import ast
import collections
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

DEFAULT_SCOPE = ("tests/gateway", "tests/agent")
FILE_TIMEOUT = 600
# Fork-only failures above this are not re-run one by one: that many is a real break, not noise.
ISOLATION_CAP = 300
RUFF_SELECT = "F821,F823"
# Directories the import check does not walk (besides any dot directory).
IMPORT_SKIP_DIRS = {"venv", "node_modules", "website", "build", "dist"}
# (module, name) pairs the import check cannot see but that resolve at runtime. Each needs a reason.
IMPORT_ALLOWLIST = {
    # agent/web_search_registry.py binds its public functions with `_registry.export(globals())`,
    # so the name exists only at import time. tests/tools/test_web_search_depth.py (carry
    # feat/web-search-depth) imports it and passes.
    ("agent.web_search_registry", "register_provider"):
        "bound at runtime by _registry.export(globals())",
}
# Upstream test files (in scope on the base) a carry deletes or renames on purpose: path -> reason.
DELETED_TEST_ALLOWLIST: dict[str, str] = {}
# Shard partition weights: upstream's committed per-file seconds (only files at or above the floor),
# and for any other file an estimate from its size below that floor (about 2s of pytest start-up).
SLICE_WEIGHTS = "scripts/run_tests_slice_weights.json"
SLICE_WEIGHT_FLOOR = 8.0
SHARD_FORMAT = "carry-test-gate-shard/1"


def git(tree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True, timeout=120,
    ).stdout


def test_env(tree: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(tree), "TZ": "UTC", "LANG": "C.UTF-8", "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OPENROUTER_API_KEY": "", "OPENAI_API_KEY": "", "NOUS_API_KEY": "", "ANTHROPIC_API_KEY": "",
    })
    return env


def discover(tree: Path, scope: list[str], extra: list[str]) -> list[str]:
    files: set[str] = set()
    for root in scope:
        files.update(str(p.relative_to(tree)) for p in (tree / root).rglob("test_*.py"))
    files.update(f for f in extra if (tree / f).is_file())
    return sorted(files)


def carry_test_files(candidate: Path, base_sha: str) -> list[str]:
    out = git(candidate, "diff", "--name-only", "--diff-filter=AMR", base_sha, "HEAD", "--", "tests")
    return sorted(f for f in out.split() if Path(f).name.startswith("test_") and f.endswith(".py"))


def _node_id(file: str, classname: str, name: str) -> str:
    module = file[:-3].replace("/", ".")
    if classname == module or not classname:
        return f"{file}::{name}"
    if classname.startswith(module + "."):
        return f"{file}::{classname[len(module) + 1:].replace('.', '::')}::{name}"
    return f"{file}::{name}"


def run_file(python: str, tree: Path, target: str, workdir: Path) -> set[str]:
    """Run one test file (or node id) in its own process; return its failing node ids."""
    file = target.split("::", 1)[0]
    xml = workdir / f"{uuid.uuid4().hex}.xml"
    cmd = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header", f"--junitxml={xml}", target]
    try:
        proc = subprocess.run(cmd, cwd=tree, env=test_env(tree), capture_output=True, text=True,
                              timeout=FILE_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return {f"{file}::<timeout {FILE_TIMEOUT}s>"}
    failed: set[str] = set()
    if xml.is_file():
        try:
            for case in ET.parse(xml).getroot().iter("testcase"):
                if case.find("failure") is not None or case.find("error") is not None:
                    classname, name = case.get("classname", ""), case.get("name", "")
                    # A collection error has no class and is named after the module.
                    failed.add(file if not classname else _node_id(file, classname, name))
        except ET.ParseError:
            failed.add(f"{file}::<unreadable junit>")
        xml.unlink(missing_ok=True)
    # 0 passed, 5 nothing collected (an all-skipped file); anything else with no failing case
    # is a crash, an internal error or a usage error, which is a failure of the whole file.
    if proc.returncode not in (0, 5) and not failed:
        failed.add(f"{file}::<exit {proc.returncode}>")
    return failed


def run_many(python: str, tree: Path, targets: list[str], jobs: int, workdir: Path) -> dict[str, set[str]]:
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = pool.map(lambda t: (t, run_file(python, tree, t, workdir)), targets)
        return dict(results)


def script_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def partition(tree: Path, files: list[str], shards: int) -> list[list[str]]:
    """Split files into `shards` lists, longest first (LPT), the same way on every runner: it
    depends only on the file list and the tree. Each list is in the order to run it."""
    weights_file = tree / SLICE_WEIGHTS
    listed = json.loads(weights_file.read_text(encoding="utf-8-sig")) if weights_file.is_file() else {}

    def weight(f: str) -> float:
        if f in listed:
            return float(listed[f])
        return min(SLICE_WEIGHT_FLOOR, 2.0 + (tree / f).stat().st_size / 4096)

    buckets: list[list[str]] = [[] for _ in range(shards)]
    totals = [0.0] * shards
    for w, f in sorted(((weight(f), f) for f in files), key=lambda x: (-x[0], x[1])):
        i = min(range(shards), key=lambda k: (totals[k], k))
        buckets[i].append(f)
        totals[i] += w
    return buckets


def run_shard(args: argparse.Namespace, candidate: Path, files: list[str], identity: dict) -> int:
    """Run one shard's candidate files and write their failing nodes and seconds to --report."""
    index, shards = identity["shard"], identity["shards"]
    mine = partition(candidate, files, shards)[index - 1]
    if not mine and len(files) >= shards:
        print(f"carry-test-gate: shard {index}/{shards} is empty for {len(files)} files")
        return 2
    probe = subprocess.run([args.python, "-m", "pytest", "--version"], cwd=candidate, env=test_env(candidate),
                           capture_output=True, text=True, timeout=300, check=False)
    if probe.returncode != 0:
        print(f"carry-test-gate: pytest does not start: {(probe.stderr or probe.stdout).strip()}")
        return 2

    def timed(target: str, workdir: Path) -> tuple[str, dict]:
        t0 = time.monotonic()
        failed = run_file(args.python, candidate, target, workdir)
        return target, {"failed": sorted(failed), "seconds": round(time.monotonic() - t0, 2)}

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="carry-gate-") as tmp, ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = dict(pool.map(lambda t: timed(t, Path(tmp)), mine))
    failing = sum(len(r["failed"]) for r in results.values())
    print(f"carry-test-gate: shard {index}/{shards}: {len(mine)} of {len(files)} files, "
          f"{time.monotonic() - started:.0f}s, {failing} failing in {sum(1 for r in results.values() if r['failed'])} files")
    try:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({**identity, "files": results}, indent=1) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"carry-test-gate: cannot write the shard result: {exc}")
        return 2
    return 0


def load_shards(results: Path, files: list[str], identity: dict) -> dict[str, set[str]]:
    """The candidate run, rebuilt from the shard results under `results`. Raises SystemExit(2)
    unless they are exactly the `shards` results for this identity and cover exactly `files`."""
    shards = identity["shards"]
    errors: list[str] = []
    by_index: dict[int, dict] = {}
    for path in sorted(results.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{path}: unreadable shard result ({exc})")
            continue
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            errors.append(f"{path}: not a shard result")
            continue
        wrong = [f"{k} {data.get(k)!r}, expected {v!r}" for k, v in identity.items()
                 if k != "shard" and data.get(k) != v]
        if wrong:
            errors.append(f"{path}: " + "; ".join(wrong))
            continue
        index = data.get("shard")
        if not isinstance(index, int) or not 1 <= index <= shards:
            errors.append(f"{path}: shard {index!r} is not one of 1..{shards}")
        elif index in by_index:
            errors.append(f"{path}: shard {index} appears twice")
        else:
            by_index[index] = data
    missing = sorted(set(range(1, shards + 1)) - set(by_index))
    if missing:
        errors.append(f"no result for shard(s) {', '.join(map(str, missing))} of {shards}")

    owner: dict[str, int] = {}
    cand: dict[str, set[str]] = {}
    for index, data in sorted(by_index.items()):
        for f, record in data["files"].items():
            failed = record.get("failed") if isinstance(record, dict) else None
            if not isinstance(failed, list) or not all(isinstance(n, str) for n in failed):
                errors.append(f"shard {index}: no failure list for {f}")
            elif f in owner:
                errors.append(f"{f} is in shard {owner[f]} and shard {index}")
            else:
                owner[f], cand[f] = index, set(failed)
    expected = set(files)
    errors += [f"{f} is not in the gate's scope (shard {owner[f]})" for f in sorted(set(owner) - expected)]
    errors += [f"{f} has no shard result" for f in sorted(expected - set(owner))]
    if errors:
        for e in errors:
            print(f"::error title=carry-test-gate::merge refused: {e}")
        print(f"carry-test-gate: merge refused ({len(errors)} problems); the shard results "
              f"do not cover exactly the {len(files)} files of this candidate")
        raise SystemExit(2)
    return {f: cand[f] for f in files}


def ruff_findings(ruff: list[str], tree: Path) -> collections.Counter:
    proc = subprocess.run(
        [*ruff, "check", "--isolated", "--select", RUFF_SELECT, "--output-format",
         "json", "--exit-zero", "."],
        cwd=tree, capture_output=True, text=True, timeout=600, check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"carry-test-gate: ruff failed in {tree}: {proc.stderr.strip()}")
    found: collections.Counter = collections.Counter()
    for item in json.loads(proc.stdout or "[]"):
        rel = os.path.relpath(item["filename"], tree)
        found[(rel, item["code"], item["message"])] += 1
    return found


def _module_path(root: Path, mod: str) -> Path | None:
    parts = mod.split(".")
    providers = root / "plugins" / "model-providers"
    if len(parts) > 2 and parts[:2] == ["plugins", "model_providers"] and providers.is_dir() \
            and not (root / "plugins" / "model_providers").exists():
        # providers/__init__.py discovery imports each bundled plugins/model-providers/<dir> that has an
        # __init__.py, in sorted order, as plugins.model_providers.<dir with "-" as "_">.
        loaded = next((d for d in sorted(providers.iterdir()) if d.is_dir() and not d.name.startswith(("_", "."))
                       and (d / "__init__.py").is_file() and d.name.replace("-", "_") == parts[2]), None)
        if loaded is None:
            return None
        parts[:3] = ["plugins", "model-providers", loaded.name]
    base = root.joinpath(*parts)
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    if base.is_dir():
        return base  # namespace package
    return None


def _top_level_names(path: Path, cache: dict) -> set[str] | None:
    """Names a module binds at top level (through if/try/with/for/while), or None if any name
    could exist: a namespace package, a parse error, a star import or a module __getattr__."""
    if path in cache:
        return cache[path]
    names: set[str] = set()
    opaque = path.is_dir()
    if not opaque:
        try:
            body = ast.parse(path.read_text(encoding="utf-8")).body
        except (OSError, SyntaxError, ValueError):
            opaque, body = True, []
        stack = list(body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
                opaque = opaque or node.name == "__getattr__"
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names.update(x.id for t in targets for x in ast.walk(t) if isinstance(x, ast.Name))
            elif isinstance(node, ast.Import):
                names.update((a.asname or a.name).split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                opaque = opaque or any(a.name == "*" for a in node.names)
                names.update(a.asname or a.name for a in node.names)
            elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for field in ("body", "orelse", "finalbody"):
                    stack.extend(getattr(node, field, None) or [])
                for handler in getattr(node, "handlers", None) or []:
                    stack.extend(handler.body)
            elif type(node).__name__ == "TypeAlias":
                names.add(node.name.id)
    cache[path] = None if opaque else names
    return cache[path]


def unresolved_imports(tree: str) -> collections.Counter:
    """Every `from <local module> import <name>` in the tree that names a missing module or a name
    the module does not bind, keyed by (file, module, name) so a line shift is not a new item."""
    root = Path(tree)
    local = {p.stem if p.suffix == ".py" else p.name for p in root.iterdir()
             if not p.name.startswith(".") and (p.suffix == ".py" or p.is_dir())}
    cache: dict = {}
    found: collections.Counter = collections.Counter()
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in IMPORT_SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            if not fname.endswith(".py"):
                continue
            path = Path(dirpath) / fname
            rel = str(path.relative_to(root))
            try:
                parsed = ast.parse(path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, ValueError):
                continue  # not an import problem; a broken file fails its tests
            package = Path(rel).parent.parts
            for node in ast.walk(parsed):
                if not isinstance(node, ast.ImportFrom):
                    continue
                mod = node.module or ""
                if node.level:
                    parts = list(package[: len(package) - (node.level - 1)])
                    mod = ".".join([*parts, mod] if mod else parts)
                if not mod or mod.split(".")[0] not in local:
                    continue
                target = _module_path(root, mod)
                if target is None:
                    found[(rel, mod, "<module>")] += 1
                    continue
                names = _top_level_names(target, cache)
                if names is None:
                    continue
                for alias in node.names:
                    if alias.name not in names and _module_path(root, f"{mod}.{alias.name}") is None:
                        found[(rel, mod, alias.name)] += 1
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--candidate", required=True, type=Path, help="integration build checkout")
    ap.add_argument("--base", required=True, type=Path, help="upstream main checkout the build is based on")
    ap.add_argument("--python", default=sys.executable, help="interpreter with the test dependencies")
    ap.add_argument("--scope", action="append", help=f"test directory (repeatable; default {' '.join(DEFAULT_SCOPE)})")
    ap.add_argument("--ruff", help="ruff command (default: <python> -m ruff)")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--report", type=Path, help="write the JSON result here")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--shard", metavar="I/N", help="run only shard I of N of the candidate run (needs --report)")
    mode.add_argument("--merge", type=Path, metavar="DIR", help="judge the shard results under DIR (needs --shard-count)")
    ap.add_argument("--shard-count", type=int, metavar="N", help="number of shard results --merge requires")
    args = ap.parse_args()
    shard = shards = 0
    if args.shard:
        try:
            shard, shards = (int(x) for x in args.shard.split("/"))
        except ValueError:
            ap.error(f"--shard {args.shard!r} is not I/N")
        if not 1 <= shard <= shards or not args.report:
            ap.error("--shard I/N needs 1 <= I <= N and --report")
    if args.merge is not None:
        shards = args.shard_count or 0
        if shards < 1:
            ap.error("--merge needs --shard-count N")
    candidate, base = args.candidate.resolve(), args.base.resolve()
    scope = args.scope or list(DEFAULT_SCOPE)
    started = time.monotonic()

    base_sha = git(base, "rev-parse", "HEAD").strip()
    candidate_sha = git(candidate, "rev-parse", "HEAD").strip()
    if subprocess.run(["git", "-C", str(candidate), "merge-base", "--is-ancestor", base_sha, "HEAD"],
                      timeout=60, check=False).returncode != 0:
        print(f"carry-test-gate: base {base_sha} is not an ancestor of the candidate {candidate_sha}")
        return 2
    carried = carry_test_files(candidate, base_sha)
    files = discover(candidate, scope, carried)
    lost = [f for f in discover(base, scope, []) if not (candidate / f).is_file()]
    lost_allowed = [f for f in lost if f in DELETED_TEST_ALLOWLIST]
    lost = [f for f in lost if f not in DELETED_TEST_ALLOWLIST]
    print(f"carry-test-gate: candidate {candidate_sha} on base {base_sha}")
    print(f"carry-test-gate: {len(files)} test files ({', '.join(scope)} + {len(carried)} carried), {args.jobs} jobs")
    # What a shard result must match to count: the same candidate, base, scope, gate script and N.
    identity = {"format": SHARD_FORMAT, "candidate": candidate_sha, "base": base_sha, "scope": scope,
                "script_sha256": script_sha256(), "shard": shard, "shards": shards}
    if args.shard:
        return run_shard(args, candidate, files, identity)

    with tempfile.TemporaryDirectory(prefix="carry-gate-") as tmp:
        workdir = Path(tmp)
        if args.merge is not None:
            cand = load_shards(args.merge, files, identity)
        else:
            cand = run_many(args.python, candidate, files, args.jobs, workdir)
        cand_failed = {node for nodes in cand.values() for node in nodes}
        t_candidate = time.monotonic() - started
        print(f"carry-test-gate: candidate run {t_candidate:.0f}s, {len(cand_failed)} failing in "
              f"{sum(1 for n in cand.values() if n)} files")

        # Upstream's verdict on the same files. A file the base does not have is a carry's own file.
        on_base = [f for f, nodes in cand.items() if nodes and (base / f).is_file()]
        base_runs = run_many(args.python, base, on_base, args.jobs, workdir)
        base_failed = {node for nodes in base_runs.values() for node in nodes}
        fork_only = sorted(n for n in cand_failed
                           if n not in base_failed and n.split("::", 1)[0] not in base_failed)

        noise: list[str] = []
        broken: list[str] = fork_only
        if 0 < len(fork_only) <= ISOLATION_CAP:
            # Re-run each one alone. A file-level failure re-runs its whole file.
            alone = run_many(args.python, candidate, fork_only, args.jobs, workdir)
            noise = sorted(n for n, again in alone.items() if not again)
            broken = sorted(n for n, again in alone.items() if again)

    ruff = args.ruff.split() if args.ruff else [args.python, "-m", "ruff"]
    ruff_cand, ruff_base = ruff_findings(ruff, candidate), ruff_findings(ruff, base)
    ruff_new = sorted((ruff_cand - ruff_base).elements())

    with ProcessPoolExecutor(max_workers=2) as pool:
        imports_cand, imports_base = pool.map(unresolved_imports, [str(candidate), str(base)])
    imports_new = sorted((imports_cand - imports_base).elements())
    imports_allowed = [i for i in imports_new if (i[1], i[2]) in IMPORT_ALLOWLIST]
    imports_new = [i for i in imports_new if (i[1], i[2]) not in IMPORT_ALLOWLIST]

    elapsed = time.monotonic() - started
    result = {
        "candidate": candidate_sha, "base": base_sha, "scope": scope, "carried_test_files": carried,
        "files": len(files), "candidate_failures": len(cand_failed), "upstream_too": len(cand_failed) - len(fork_only),
        "candidate_failed": sorted(cand_failed), "base_failed": sorted(base_failed),
        "fork_only": broken, "order_dependent": noise, "missing_upstream_tests": lost,
        "missing_upstream_tests_allowlisted": lost_allowed, "ruff_fork_only": [list(r) for r in ruff_new],
        "imports_fork_only": [list(i) for i in imports_new],
        "imports_allowlisted": [list(i) for i in imports_allowed],
        "seconds": round(elapsed), "passed": not broken and not lost and not ruff_new and not imports_new,
    }
    if args.merge is not None:
        result["shards"] = shards
    lines = [
        f"## Carry test gate: {'passed' if result['passed'] else 'FAILED'}",
        f"Candidate `{candidate_sha[:12]}` on upstream `{base_sha[:12]}`: {len(files)} test files, {elapsed:.0f}s.",
        f"- failing on the candidate: {len(cand_failed)}; also failing on upstream: {result['upstream_too']}",
        f"- fork-only, failing alone too: {len(broken)}",
        f"- fork-only in the batch, passing alone (order-dependent, not fatal): {len(noise)}",
        f"- upstream test files missing from the candidate: {len(lost)} (allowlisted: {len(lost_allowed)})",
        f"- fork-only undefined names (ruff {RUFF_SELECT}): {len(ruff_new)}",
        f"- fork-only unresolved local imports: {len(imports_new)} (allowlisted: {len(imports_allowed)})",
    ]
    lines += [f"  - FAIL `{n}`" for n in broken]
    lines += [f"  - noise `{n}`" for n in noise]
    lines += [f"  - MISSING `{f}`" for f in lost]
    lines += [f"  - allowed missing `{f}`: {DELETED_TEST_ALLOWLIST[f]}" for f in lost_allowed]
    lines += [f"  - RUFF `{f}` {code} {msg}" for f, code, msg in ruff_new]
    lines += [f"  - IMPORT `{f}` from {mod} import {name}" for f, mod, name in imports_new]
    lines += [f"  - allowed `{f}` from {mod} import {name}: {IMPORT_ALLOWLIST[(mod, name)]}"
              for f, mod, name in imports_allowed]
    text = "\n".join(lines)
    print(text)
    for node in broken:
        print(f"::error title=carry-test-gate::fork-only test failure {node}")
    for f in lost:
        print(f"::error file={f},title=carry-test-gate::upstream test file missing from the candidate")
    for f, code, msg in ruff_new:
        print(f"::error file={f},title=carry-test-gate::fork-only {code} {msg}")
    for f, mod, name in imports_new:
        print(f"::error file={f},title=carry-test-gate::fork-only unresolved import from {mod} import {name}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if args.report:
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
