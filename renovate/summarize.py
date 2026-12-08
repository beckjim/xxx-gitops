#!/usr/bin/env python3
"""Summarize a Renovate lookup report for Argo CD Applications."""
import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

HEADERS = ("APPLICATION", "FILE", "DEPENDENCY", "DATASOURCE", "CURRENT", "AVAILABLE UPDATES", "STATUS")


def load_apps(path):
    """Return (application name, sources) pairs from an Argo CD manifest."""
    if yaml is None:
        return []
    try:
        docs = list(yaml.safe_load_all(path.read_text()))
    except (OSError, yaml.YAMLError):
        return []
    apps = []
    for doc in docs:
        if not isinstance(doc, dict) or not str(doc.get("apiVersion", "")).startswith("argoproj.io/"):
            continue
        spec = doc.get("spec") or {}
        if doc.get("kind") == "ApplicationSet":
            spec = (spec.get("template") or {}).get("spec") or {}
        elif doc.get("kind") != "Application":
            continue
        sources = [s for s in [spec.get("source"), *(spec.get("sources") or [])] if isinstance(s, dict)]
        apps.append(((doc.get("metadata") or {}).get("name", "?"), sources))
    return apps


def app_for(apps, dep):
    name, current = dep.get("depName", ""), str(dep.get("currentValue", ""))
    for app, sources in apps:
        for source in sources:
            repo, chart = str(source.get("repoURL", "")), source.get("chart")
            if str(source.get("targetRevision", "")) != current:
                continue
            if name in (chart, repo, repo.rstrip("/")) or (chart and name.endswith("/" + chart)):
                return app
    return ", ".join(sorted({app for app, _ in apps})) or "?"


def status_for(dep, updates):
    if dep.get("skipReason"):
        return "skipped: " + dep["skipReason"]
    if updates:
        return "update available"
    if dep.get("warnings"):
        return "lookup warning: " + "; ".join(w.get("message", "") for w in dep["warnings"])
    return "up to date"


def format_update(update):
    version = update.get("newVersion") or update.get("newValue") or update.get("newDigest", "")
    return f"{version} ({update.get('updateType', '?')})"


def collect(report, repo_dir):
    rows, problems = [], list(report.get("problems") or [])
    for repo in (report.get("repositories") or {}).values():
        problems += repo.get("problems") or []
        for package_files in (repo.get("packageFiles") or {}).values():
            for package_file in package_files:
                path = package_file.get("packageFile", "?")
                apps = load_apps(repo_dir / path)
                for dep in package_file.get("deps") or []:
                    updates = dep.get("updates") or []
                    rows.append((
                        app_for(apps, dep), path, dep.get("depName", "?"),
                        dep.get("datasource", "?"), str(dep.get("currentValue", "")),
                        ", ".join(format_update(u) for u in updates) or "-",
                        status_for(dep, updates),
                    ))
    return sorted(rows), problems


def main():
    if len(sys.argv) != 3:
        sys.exit("Usage: summarize.py <report.json> <repository-dir>")
    report = json.loads(Path(sys.argv[1]).read_text())
    rows, problems = collect(report, Path(sys.argv[2]))

    widths = [max(len(str(r[i])) for r in [HEADERS, *rows]) for i in range(len(HEADERS))]
    print()
    for row in [HEADERS, *rows]:
        print("  ".join(str(value).ljust(widths[i]) for i, value in enumerate(row)).rstrip())

    outdated = sum(1 for row in rows if row[6] == "update available")
    print(f"\n{len({row[0] for row in rows})} applications, {len(rows)} dependencies, {outdated} with updates")
    for problem in problems:
        print(f"PROBLEM [{problem.get('level', '?')}]: {problem.get('message', problem)}")
    if yaml is None:
        print("NOTE: PyYAML is not installed; application names could not be resolved.")


if __name__ == "__main__":
    main()
