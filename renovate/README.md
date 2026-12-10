# Renovate update scan (proof of concept)

Lists the Argo CD Applications in this repository and the chart or source
updates that are available upstream. It runs the Renovate CLI from the
`renovate/renovate` container image with the
[`argocd` manager](https://docs.renovatebot.com/modules/manager/argocd/) on the
experimental [`local` platform](https://docs.renovatebot.com/modules/platform/local/).

The scan itself is read-only: Renovate runs in `dryRun: lookup` mode, the
repository is mounted read-only, and no branches, commits or pull requests are
created. Only `--apply` changes files, after the scan, in your local checkout.
It does not access any cluster.

## Files

| File | Purpose |
| --- | --- |
| `config.json` | Global Renovate configuration (local platform, `argocd` manager, file patterns, JSON report). |
| `scan.sh` | Checks for Renovate releases, runs the pinned image and summarizes the report. |
| `check_version.py` | Compares the configured image tag with Renovate's latest stable GitHub release. |
| `summarize.py` | Turns the Renovate JSON report into an Application/update table. |
| `apply.py` | Writes updates from a report to the matching `targetRevision` values. |
| `output/` | Per-run results; ignored by Git. |

## Prerequisites

- Docker or Podman (set `CONTAINER_ENGINE` to use another compatible CLI).
  Podman needs a `policy.json`; installs without one (for example Homebrew on
  Linux) fail with `no policy.json file found`. Install the distribution's
  `containers-common` package or copy a default policy to
  `~/.config/containers/policy.json`.
- Python 3; PyYAML is used to map package files to Application names
- Internet access to Helm repositories, `ghcr.io` and GitHub

## Usage

```bash
renovate/scan.sh            # scans this repository
renovate/scan.sh /path/repo # scans another checkout
```

The workflow is parsed before execution. If this script is edited during a
scan (for example while the container image is pulled), that run continues
with its original workflow; the edits take effect on the next run.

Optional environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `RENOVATE_GITHUB_COM_TOKEN` | unset | Read-only GitHub token to avoid API rate limits. Used for the release check and passed to the container by name only. |
| `RENOVATE_IMAGE` | `docker.io/renovate/renovate:45.15.1` | Renovate image. |
| `LOG_LEVEL` | `info` | Use `debug` to see lookup details. |
| `OUTPUT_DIR` | `renovate/output` | Parent directory for run results. |
| `CONTAINER_ENGINE` | `docker`, then `podman` | Container CLI. |

Before scanning, the script checks GitHub for a newer stable Renovate release
and prints a notice with release notes when one is available. This is advisory:
it does not change the pinned image, even with `--apply`. Set `RENOVATE_IMAGE`
or edit the default in `scan.sh` to upgrade after reviewing the release notes.
Only stable `X.Y.Z` image tags (optionally prefixed with `v`) can be compared;
other tags and digest references are reported as skipped. Network/API failures
produce a warning and do not prevent the scan; the request has a 10-second
timeout.

Each run writes `renovate-version.txt` (the release check),
`report.json` (pretty-printed), `renovate.log` and
`summary.txt` to `renovate/output/<UTC timestamp>/`. The summary looks like this:

```text
APPLICATION            FILE                                             DEPENDENCY             DATASOURCE  CURRENT  AVAILABLE UPDATES                STATUS
alloy                  platform/alloy/application.yaml                  alloy                  helm        1.14.4   1.16.0 (minor)                   update available
cert-manager           platform/cert-manager/application.yaml           cert-manager           helm        v1.21.3  -                                up to date
kube-prometheus-stack  platform/kube-prometheus-stack/application.yaml  kube-prometheus-stack  helm        92.14.0  92.22.0 (minor), 94.5.0 (major)  update available
platform               bootstrap/apps/platform.yaml                     https://github.com/... git-tags    main     -                                skipped: disabled
...
20 applications, 32 dependencies, 9 with updates
```

`AVAILABLE UPDATES` shows the newest version for each update type (patch,
minor, major). To re-summarize an existing report:

```bash
python3 renovate/summarize.py renovate/output/<run>/report.json .
```

## Applying updates

`--apply` scans as usual and then rewrites the `targetRevision` of each
Application source that has an update. Only the version value changes;
comments, quotes and formatting are kept. Nothing is committed, pushed or
synced to a cluster.

```bash
renovate/scan.sh --apply                                 # newest patch, minor or major update
renovate/scan.sh --apply --types patch,minor             # skip major updates
renovate/scan.sh --apply --app loki --app metallb        # only these Applications
```

| Option | Default | Purpose |
| --- | --- | --- |
| `--types LIST` | `patch,minor,major` | Allowed update types. When several are available, the largest allowed one is used (for example `94.5.0 (major)` over `92.22.0 (minor)`). |
| `--app NAME` | all | Only update this Application; repeatable. Requires PyYAML. |

Each `--apply` run also writes `apply.txt`. If a `targetRevision` no longer
matches the report (for example because the file changed after the scan),
that dependency is reported as `FAILED` and the script exits non-zero.
To apply an existing report without rescanning:

```bash
python3 renovate/apply.py renovate/output/<run>/report.json . --types patch,minor
```

Before committing, review `git diff` and the upstream release notes. Chart
updates can require changes to Helm values, CRDs or sync order. Render and
validate the affected overlays as described in the repository's testing
instructions.

## Scope and limitations

- Scanned files: Argo CD `Application`/`ApplicationSet` manifests matching
  `bootstrap/`, `platform/` and `platform-overlays/` YAML files. Helm
  repository charts, OCI charts (for example `nginx-gateway`) and Git sources
  with tag revisions (for example `node-feature-discovery`) are checked.
- Sources that follow a branch (`targetRevision: main`), such as this
  repository's own Applications, are reported as `skipped: disabled`.
- Not covered by the `argocd` manager: remote Kustomize refs and images
  (`platform/gateway-api-crds`, `platform/intel-gpu-plugin/resources`), image
  references inside Helm values (for example the Inspektor Gadget
  `imageName`), and images bundled inside charts. Enabling Renovate's
  `kustomize` manager or a custom regex manager would be the next step.
- Release notes and breaking changes are not evaluated; review upstream
  changelogs before bumping a version, especially major updates.
