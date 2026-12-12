#!/usr/bin/env python3
"""KAI-351 A/B: the pre-change carry test gate against the sharded one, on the same tree.

  carry_gate_ab.py run OLD_GATE TEE_JSON -- <gate args>
      Imports OLD_GATE (the unsharded script, unmodified) and runs its main() with the gate
      args. The only change is a wrapper around its module-level run_many that records each
      call's targets and failing nodes in TEE_JSON; it returns run_many's result untouched.
      The gate calls run_many for the candidate run, then the upstream re-run, then (only
      with 1..ISOLATION_CAP fork-only failures) the re-runs alone. Exits with main()'s code.

  carry_gate_ab.py compare AB_DIR SHARD_DIR NEW_REPORT
      AB_DIR holds the baseline job's ab-old.json, ab-tee.json and ab-run.json; SHARD_DIR the
      shard results; NEW_REPORT the sharded gate's report. All must come from one run
      attempt, attempt 1 (so no job's artifact is left from an earlier attempt), and, under
      Actions, this job's run and attempt. Checks exact equality on files, passed, fork_only,
      order_dependent, missing tests, ruff and import lists, the candidate-failed and
      upstream-failed node sets, the old gate's candidate targets against the union of the
      shards' files, each shard's candidate, and the old exit code against its verdict. Prints
      every difference; exits 1 if there is one. Its exit is the A/B's proof; the baseline
      job's own success is not (it runs the old gate with set +e).

Throwaway: for the KAI-351 phase 2 A/B only. Stdlib only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

SAME = ("files", "passed", "fork_only", "order_dependent", "missing_upstream_tests",
        "missing_upstream_tests_allowlisted", "ruff_fork_only", "imports_fork_only", "imports_allowlisted",
        "candidate_failures", "upstream_too", "candidate", "base", "scope", "carried_test_files")


def run(old_gate: str, tee_path: str, gate_args: list[str]) -> int:
    # Importable by name: the gate's import check runs in worker processes, which load the
    # module afresh (forkserver is the default from Python 3.14).
    path = Path(old_gate).resolve()
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    calls: list[dict] = []
    run_many = module.run_many

    def tee(python, tree, targets, jobs, workdir):
        result = run_many(python, tree, targets, jobs, workdir)
        calls.append({"tree": str(tree), "targets": list(targets),
                      "failed": {t: sorted(nodes) for t, nodes in result.items()}})
        return result

    module.run_many = tee
    sys.argv = [old_gate, *gate_args]
    try:
        return module.main()
    finally:
        Path(tee_path).write_text(json.dumps({"calls": calls}, indent=1) + "\n", encoding="utf-8")


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def compare(ab_dir: str, shard_dir: str, new_report: str) -> int:
    ab = Path(ab_dir)
    old, new, calls, run_info = load(ab / "ab-old.json"), load(Path(new_report)), load(ab / "ab-tee.json")["calls"], load(ab / "ab-run.json")
    shards = [load(p) for p in sorted(Path(shard_dir).rglob("*.json"))]
    old_sets = {
        "candidate_failed": sorted({n for nodes in calls[0]["failed"].values() for n in nodes}),
        "base_failed": sorted({n for nodes in calls[1]["failed"].values() for n in nodes}) if len(calls) > 1 else [],
    }
    diffs = 0
    here = {"run_id": os.environ.get("GITHUB_RUN_ID", run_info.get("run_id")),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", run_info.get("run_attempt"))}
    for key, want in (("run_attempt", "1"), *here.items(), ("candidate", new.get("candidate"))):
        if str(run_info.get(key)) != str(want):
            diffs += 1
            print(f"DIFF baseline {key}: {run_info.get(key)!r}, expected {want!r}")
    if run_info.get("exit") != (0 if old.get("passed") else 1):
        diffs += 1
        print(f"DIFF old exit {run_info.get('exit')!r} for passed {old.get('passed')!r}")
    union = [f for d in shards for f in d.get("files", {})]
    if len(shards) != new.get("shards") or any(d.get("candidate") != new.get("candidate") for d in shards):
        diffs += 1
        print(f"DIFF shard results: {len(shards)} for {sorted({d.get('candidate') for d in shards})}, "
              f"expected {new.get('shards')} for {new.get('candidate')}")
    targets = calls[0]["targets"] if calls else []
    if sorted(targets) != sorted(union) or len(union) != len(set(union)) or len(union) != new.get("files"):
        diffs += 1
        print(f"DIFF candidate files: old ran {len(targets)}, shards ran {len(union)} ({len(set(union))} distinct), "
              f"new counts {new.get('files')}; only old {sorted(set(targets) - set(union))}; "
              f"only shards {sorted(set(union) - set(targets))}")
    for key in SAME:
        if old.get(key) != new.get(key):
            diffs += 1
            print(f"DIFF {key}: old {old.get(key)!r} new {new.get(key)!r}")
    for key, old_nodes in old_sets.items():
        a, b = set(old_nodes), set(new.get(key, []))
        if a != b:
            diffs += 1
            print(f"DIFF {key}: only old {sorted(a - b)}; only new {sorted(b - a)}")
    print(f"old: {old['files']} files, candidate_failed {len(old_sets['candidate_failed'])}, "
          f"base_failed {len(old_sets['base_failed'])}, passed {old['passed']}, fork_only {len(old['fork_only'])}")
    print(f"new: {new['files']} files, candidate_failed {len(new.get('candidate_failed', []))}, "
          f"base_failed {len(new.get('base_failed', []))}, passed {new['passed']}, fork_only {len(new['fork_only'])}")
    print("SAME" if not diffs else f"{diffs} difference(s)")
    return 1 if diffs else 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv[:1] == ["run"] and len(argv) >= 4 and argv[3] == "--":
        sys.exit(run(argv[1], argv[2], argv[4:]))
    if argv[:1] == ["compare"] and len(argv) == 4:
        sys.exit(compare(*argv[1:]))
    sys.exit(__doc__)
