"""Fail a change that edits thresholds/golden cases AND src/, prompts/ or config/.

Also fails on: deleting or renaming away an approved threshold/golden file, a
`evals/known_flips.yaml` entry without a reason, and thresholds loosened (a lower bound
lowered, an upper bound raised, or a key removed) while `src/`, `prompts/` or `config/` change.

Input: `--base <ref>` (merge-base diff `<ref>...HEAD` plus staged/unstaged changes and untracked
files, with rename detection) or lines on stdin (stdin mode has no git access, so the threshold
loosening rule is NOT checked there): either a bare path or `STATUS<TAB>path`
(`R100<TAB>old<TAB>new` for renames, `D<TAB>path` for deletions).
"""

import argparse
import json
import re
import subprocess  # noqa: S404
import sys
from pathlib import Path
from typing import Any

# Prefix match on purpose: golden/, golden_proposed/, thresholds.json, thresholds.proposed.json.
EVAL_PREFIXES = ("evals/golden", "evals/thresholds")
CODE_PREFIXES = ("src/", "prompts/", "config/")
APPROVED_PREFIXES = ("evals/golden/", "evals/thresholds.json")
THRESHOLDS = "evals/thresholds.json"
KNOWN_FLIPS = "evals/known_flips.yaml"


def _parse(lines: list[str]) -> list[tuple[str, str]]:
    """Return (path, status-letter) pairs; a rename yields (old, 'D') and (new, 'A')."""
    out: list[tuple[str, str]] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip().removeprefix("./") for p in line.split("\t")]
        if len(parts) == 1:
            out.append((parts[0], "M"))
        elif parts[0].startswith("R") and len(parts) >= 3:
            out += [(parts[1], "D"), (parts[2], "A")]
        elif parts[0].startswith("C") and len(parts) >= 3:
            out.append((parts[2], "A"))
        else:
            out.append((parts[1], parts[0][:1]))
    return out


def removed_approved(entries: list[tuple[str, str]]) -> list[str]:
    gone = sorted(p for p, st in entries if st in ("D", "T") and p.startswith(APPROVED_PREFIXES))
    if not gone:
        return []
    return [
        "deletes or renames away approved eval files (" + ", ".join(gone) + "); "
        "the owner retires approved cases in a dedicated change"
    ]


def _is_upper(key: str) -> bool:
    return key.startswith("max_") or key.endswith("_latency_s")


def _flat(d: dict[str, Any], prefix: str = "") -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in d.items():
        if k.startswith("_"):
            continue
        if isinstance(v, dict):
            out.update(_flat(v, f"{prefix}{k}."))
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[f"{prefix}{k}"] = v
    return out


def _weaker(key: str, old: float, new: float) -> bool:
    return new > old if _is_upper(key.rsplit(".", 1)[-1]) else new < old


def _new_entries(old: dict[str, Any], new: dict[str, Any], prefix: str) -> list[str]:
    """New nested entries must not undercut the existing default/sibling entries."""
    out: list[str] = []
    siblings = {k: v for k, v in old.items() if isinstance(v, dict) and not k.startswith("_")}
    refs = [siblings["default"]] if "default" in siblings else list(siblings.values())
    for key, nv in new.items():
        if key in old or key.startswith("_") or not isinstance(nv, dict):
            continue
        for leaf, val in _flat(nv).items():
            ref_vals = [r[leaf] for r in map(_flat, refs) if leaf in r]
            if not ref_vals:
                continue
            upper = _is_upper(leaf.rsplit(".", 1)[-1])
            strict = min(ref_vals) if upper else max(ref_vals)
            if _weaker(leaf, strict, val):
                out.append(f"{prefix}{key}.{leaf} (new entry {val} vs sibling {strict})")
    return out


def loosened_thresholds(old: dict[str, Any], new: dict[str, Any], _prefix: str = "") -> list[str]:
    """Names of thresholds that got weaker: lower bound down, upper bound up, key removed, or a
    new nested entry weaker than its siblings/default."""
    out: list[str] = []
    for key, ov in old.items():
        if key.startswith("_"):
            continue
        name = f"{_prefix}{key}"
        nv = new.get(key)
        if isinstance(ov, dict):
            out += loosened_thresholds(ov, nv if isinstance(nv, dict) else {}, name + ".")
        elif isinstance(ov, (int, float)) and not isinstance(ov, bool):
            if not isinstance(nv, (int, float)) or isinstance(nv, bool):
                out.append(f"{name} (removed)")
            elif _weaker(key, ov, nv):
                out.append(f"{name} ({ov} -> {nv})")
    return out + _new_entries(old, new, _prefix)


def flips_without_reason(text: str) -> list[str]:
    """Entries of known_flips.yaml (list items) that carry no reason (comment or `reason:`)."""
    items: list[list[Any]] = []  # [case_id, has_reason]
    for raw in text.splitlines():
        body, _, comment = raw.partition("#")
        line = body.strip()
        if not line:
            continue
        if line.startswith("["):
            ids = [t.strip().strip("'\"") for t in line.strip("[]").split(",") if t.strip()]
            items += [[i, bool(comment.strip())] for i in ids]
            continue
        m = re.match(r"^-\s+(?:id:\s*)?([^\s:]\S*)", line)
        if m:
            items.append([m.group(1), bool(comment.strip())])
            continue
        m = re.match(r"^(?:-\s+)?reason:\s*(\S.*)$", line)
        if m and items:
            items[-1][1] = True
    return sorted(str(i[0]) for i in items if not i[1])


def violations(
    files: list[str],
    *,
    old_thresholds: dict[str, Any] | None = None,
    new_thresholds: dict[str, Any] | None = None,
    known_flips_text: str | None = None,
) -> list[str]:
    entries = _parse(files)
    errs = removed_approved(entries)
    if known_flips_text is not None:
        bad = flips_without_reason(known_flips_text)
        if bad:
            errs.append(f"{KNOWN_FLIPS} entries without a reason: " + ", ".join(bad))
    files = [p for p, _ in entries]
    if (
        old_thresholds is not None
        and new_thresholds is not None
        and any(f.startswith(CODE_PREFIXES) for f in files)
    ):
        loose = loosened_thresholds(old_thresholds, new_thresholds)
        if loose:
            errs.append("thresholds loosened alongside code changes: " + ", ".join(loose))
    return errs + _mixed(files)


def _mixed(files: list[str]) -> list[str]:
    evals_touched = [f for f in files if f.startswith(EVAL_PREFIXES)]
    code_touched = [f for f in files if f.startswith(CODE_PREFIXES)]
    if evals_touched and code_touched:
        return [
            "edits thresholds/golden (" + ", ".join(sorted(evals_touched)) + ") together with "
            "code/prompts/config (" + ", ".join(sorted(code_touched)) + "); split into two PRs"
        ]
    return []


def _git(args: list[str], cwd: str | None) -> list[str] | None:
    proc = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )
    if proc.returncode != 0:
        print(f"git {args[0]} failed: {proc.stderr.strip()}", file=sys.stderr)
        return None
    return proc.stdout.splitlines()


def git_changed_files(base: str, cwd: str | None = None) -> list[str] | None:
    """Files changed on this branch since the merge-base, plus local uncommitted/untracked."""
    parts = [
        ["diff", "--name-status", "-M", f"{base}...HEAD"],
        ["diff", "--name-status", "-M", "HEAD"],
    ]
    out: list[str] = []
    for a in parts:
        r = _git(a, cwd)
        if r is None:
            return None
        out += r
    untracked = _git(["ls-files", "-o", "--exclude-standard"], cwd)
    if untracked is None:
        return None
    out += [f"A\t{p}" for p in untracked]
    return sorted(set(out))


def _git_proc(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def _thresholds_pair(
    base: str, root: Path
) -> tuple[tuple[dict[str, Any], dict[str, Any]] | None, str | None]:
    """((thresholds at merge-base, working tree) or None when skipped, error or None).

    Skipped (with a stderr note) only when the file is absent at the base or in the working tree;
    every other failure (bad ref, git error, bad JSON, non-object) is an error.
    """
    if _git_proc(["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], root).returncode:
        return None, f"base ref {base!r} is not a commit"
    if _git_proc(["cat-file", "-e", f"{base}:{THRESHOLDS}"], root).returncode:
        print(f"note: {THRESHOLDS} absent at {base}; loosening rule skipped", file=sys.stderr)
        return None, None
    cur = root / THRESHOLDS
    if not cur.is_file():
        print(f"note: {THRESHOLDS} absent in working tree; loosening rule skipped", file=sys.stderr)
        return None, None
    shown = _git_proc(["show", f"{base}:{THRESHOLDS}"], root)
    if shown.returncode:
        return None, f"git show failed: {shown.stderr.strip()}"
    try:
        old, new = json.loads(shown.stdout), json.loads(cur.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return None, f"cannot parse {THRESHOLDS}: {e}"
    if not isinstance(old, dict) or not isinstance(new, dict):
        return None, f"{THRESHOLDS} must be a JSON object (base and working tree)"
    return (old, new), None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.policy_check")
    ap.add_argument("--base", default=None, help="git ref to diff against; else read stdin")
    ap.add_argument("--repo", default=None, help="repository directory (default: cwd)")
    args = ap.parse_args(argv)
    if args.base:
        if args.base.startswith("-"):
            print("invalid base ref", file=sys.stderr)
            return 2
        changed = git_changed_files(args.base, args.repo)
        if changed is None:
            return 2
        files = changed
        root = Path(args.repo or ".")
        pair, perr = _thresholds_pair(args.base, root)
        if perr:
            print(f"FAIL policy: {perr}", file=sys.stderr)
            return 2
        flips = root / KNOWN_FLIPS
        errs = violations(
            files,
            old_thresholds=pair[0] if pair else None,
            new_thresholds=pair[1] if pair else None,
            known_flips_text=flips.read_text(encoding="utf-8") if flips.is_file() else None,
        )
    else:
        errs = violations(sys.stdin.read().splitlines())
    for e in errs:
        print(f"FAIL policy: {e}", file=sys.stderr)
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(main())
