#!/usr/bin/env python3
"""Apply updates from a Renovate lookup report to Argo CD Application sources.

Only the targetRevision value of the matching source is rewritten, so comments
and formatting are preserved. Changes are left uncommitted for review.
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # keep renovate/ free of __pycache__
from summarize import app_for, load_apps, yaml  # noqa: E402

TYPE_ORDER = ("patch", "minor", "major")
REVISION_RE = re.compile(r"^(?P<prefix>\s*(?:-\s+)?targetRevision:\s*)(?P<quote>[\"']?)(?P<value>[^\"'#\s]+)(?P=quote)(?P<suffix>\s*(?:#.*)?)$")
KEY_RE = re.compile(r"^(?P<indent>\s*)(?P<dash>-\s+)?(?P<key>[A-Za-z0-9_]+):\s*(?P<value>.*?)(?:\s+#.*)?\s*$")


def indent_of(line):
    return len(line) - len(line.lstrip())


def source_block(lines, index):
    """Return the top-level keys of the YAML mapping that contains lines[index]."""
    match = KEY_RE.match(lines[index])
    indent = len(match.group("indent")) + (len(match.group("dash")) if match.group("dash") else 0)
    start = index
    if not match.group("dash"):
        while start > 0:
            prev = lines[start - 1]
            if prev.strip() and not prev.lstrip().startswith("#") and indent_of(prev) < indent:
                prev_match = KEY_RE.match(prev)
                # A list item such as "- repoURL: ..." opens the mapping at this indentation.
                if prev_match and prev_match.group("dash") and len(prev_match.group("indent")) + len(prev_match.group("dash")) == indent:
                    start -= 1
                break
            start -= 1
    end = index + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.lstrip().startswith("#"):
            if indent_of(line) < indent or (indent_of(line) == indent - 2 and line.lstrip().startswith("- ")):
                break
        end += 1
    keys = {}
    for line in lines[start:end]:
        key_match = KEY_RE.match(line)
        if not key_match:
            continue
        key_indent = len(key_match.group("indent")) + (len(key_match.group("dash")) if key_match.group("dash") else 0)
        if key_indent == indent:
            keys[key_match.group("key")] = key_match.group("value").strip("\"'")
    return keys


def matches(dep, keys):
    name = dep.get("depName", "")
    repo, chart = keys.get("repoURL", ""), keys.get("chart")
    return name in (chart, repo, repo.rstrip("/")) or bool(chart and name.endswith("/" + chart))


def choose_update(dep, types):
    candidates = [u for u in dep.get("updates") or [] if u.get("updateType") in types and u.get("newValue")]
    return max(candidates, key=lambda u: TYPE_ORDER.index(u["updateType"]), default=None)


def apply_update(path, dep, new_value):
    """Rewrite matching targetRevision lines; return the number of lines changed."""
    lines = path.read_text().splitlines(keepends=True)
    current, changed = str(dep.get("currentValue", "")), 0
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        match = REVISION_RE.match(body)
        if not match or match.group("value") != current or not matches(dep, source_block([l.rstrip("\r\n") for l in lines], index)):
            continue
        newline = line[len(body):]
        lines[index] = f"{match.group('prefix')}{match.group('quote')}{new_value}{match.group('quote')}{match.group('suffix')}{newline}"
        changed += 1
    if changed:
        path.write_text("".join(lines))
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("repo_dir", type=Path)
    parser.add_argument("--types", default="patch,minor,major", help="comma-separated update types (default: %(default)s)")
    parser.add_argument("--app", action="append", default=[], help="only update this Application (repeatable)")
    args = parser.parse_args()

    types = {t.strip() for t in args.types.split(",") if t.strip()}
    if not types or not types <= set(TYPE_ORDER):
        parser.error(f"--types must be a comma-separated subset of {','.join(TYPE_ORDER)}")
    if args.app and yaml is None:
        parser.error("--app requires PyYAML to resolve Application names")

    report = json.loads(args.report.read_text())
    applied, failed, matched_apps = [], [], set()
    for repo in (report.get("repositories") or {}).values():
        for package_files in (repo.get("packageFiles") or {}).values():
            for package_file in package_files:
                rel = package_file.get("packageFile", "")
                path = args.repo_dir / rel
                apps = load_apps(path)
                for dep in package_file.get("deps") or []:
                    if dep.get("skipReason"):
                        continue
                    update = choose_update(dep, types)
                    if not update:
                        continue
                    app = app_for(apps, dep) if yaml else "?"
                    if args.app:
                        if app not in args.app:
                            continue
                        matched_apps.add(app)
                    row = (app, rel, dep.get("depName", "?"), str(dep.get("currentValue", "")), update["newValue"], update["updateType"])
                    if path.is_file() and apply_update(path, dep, update["newValue"]):
                        applied.append(row)
                    else:
                        failed.append(row)

    for app, rel, name, old, new, kind in applied:
        print(f"UPDATED  {app}: {rel} {name} {old} -> {new} ({kind})")
    for app, rel, name, old, new, kind in failed:
        print(f"FAILED   {app}: {rel} {name} {old} -> {new} ({kind}): targetRevision {old} not found; is the report stale?")
    for app in sorted(set(args.app) - matched_apps):
        print(f"NOTE: no {'/'.join(sorted(types, key=TYPE_ORDER.index))} update for Application '{app}'")
    print(f"\n{len(applied)} updated, {len(failed)} failed. Review release notes and 'git diff' before committing.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
