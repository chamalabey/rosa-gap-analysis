# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Gap analysis framework for managed OpenShift (ROSA/OSD) that validates cloud credential policies and feature gates between OpenShift versions. Prevents upgrade failures by detecting IAM permission changes and missing acknowledgment files in [managed-cluster-config](https://github.com/openshift/managed-cluster-config).

## Working Principles

### Plan Before Implementing

Claude follows an impact-based approach in this repository:

**High-Impact Changes** (affecting multiple files/areas):
- New/removed gap scripts
- Validation logic changes
- Output format changes
- CLI flag modifications
- Shared library changes

**Process:**
1. Show high-level implementation plan
2. List affected files
3. Suggest relevant subagents
4. Wait for approval
5. Execute after "proceed"/"yes"

**Low-Impact Changes** (internal only):
- Bug fixes (same behavior)
- Refactoring (same interface)
- Comments/typos
- Internal optimizations

**Process:**
1. Make change directly
2. Brief explanation
3. No plan/approval needed

**See:** `.claude/rules/when-to-plan.md` for detailed classification criteria.

## Architecture

**3-Layer Design:**
1. Individual analyzers (`scripts/gap-*.py`) - AWS STS, GCP WIF, OCP Admin Gates, Versions & Channels, OCM Version Gate, API Resources and CRD, Critical Alerts, Cluster Install, Target E2E Validation, Upgrade Validation from Y-1 to Y with E2E Tests, Release Notes Fleet Risk, Account Role Permissions, Feature Gates
2. Orchestrator (`scripts/gap-all.sh`) - Nightly runner; delegates each check to its step-registry `commands.sh` (single source of check logic), generates combined reports
3. Shared libraries (`scripts/lib/`, `ci/lib/`) - Version resolution, validation, reporting, CI utilities

**Data Sources:**
- `oc adm release extract --credentials-requests` → extracts CredentialsRequest manifests from OCP releases
- Sippy API → feature gate data and version resolution
- `managed-cluster-config` GitHub repo → validates policy files and acknowledgments
- OCM CLI (`ocm`) → channel data, ROSA Classic marketplace availability, version gate information (optional, graceful fallback)
- Prow GCS → live API Resources and CRD, PrometheusRule alerts, ClusterOperator/node snapshots, `junit-rosa-e2e.xml` from HCP, Classic, and OSD GCP clusters, and Y-1 → Y upgrade job artifacts (HCP, Classic, and OSD GCP). Snapshot jobs: GA minors use `staging-stable`; pre-GA minors use `staging-candidate` if that job has a snapshot, otherwise `staging-nightly`. OSD GCP fresh-install snapshots/JUnit (Checks #9–#12) are skipped for OpenShift 5.x (AWS/STS-only). Check #13 looks for OSD GCP y-minus-1 upgrade artifacts; missing JUnit is SKIP.
- ROSA CLI (`rosa`) → ROSA HCP and OSD GCP marketplace availability (optional, graceful fallback)
- docs.redhat.com → OCP release notes text for Release Notes Fleet Risk (Check #14; deterministic keyword scan, informational)

**Key Patterns:**
- **Exit codes**: Checks 1-7, CHECK #13 (Upgrade Validation from Y-1 to Y with E2E Tests) and CHECK #15 (Account Role Permission Validation) exit 1 on validation FAIL; CHECK #8 (Feature Gates), CHECK #9 (API Resources and CRD Diff Validation), CHECK #10 (Critical Alerts Diff Validation), CHECK #11 (Cluster Install and Delete Validation), and CHECK #14 (Release Notes Fleet Risk) exit 0 even when differences are found (informational only); CHECK #12 (Target E2E Validation) is **hybrid** — ordinary e2e test failures exit 0 (informational), but a present-and-failing `VerifyNoCriticalAlerts` alert-monitoring test exits 1 (hard gate); missing snapshots/JUnit for checks 9, 10, 11, 12, and 13 are SKIP (for check 12 an absent alert-monitoring test is also SKIP), and CHECK #15 is SKIP when the target's STS role policies are not yet scaffolded, the ref is unreachable, or there are no lower upgrade-from minors; all scripts exit 1 on execution errors
- **Version resolution**: CLI flags > env vars > auto-detect (Sippy API)
- **Reports**: All scripts generate HTML/JSON simultaneously using Jinja2 templates
- **Validation**: 15 globally numbered checks; checks 1-7, CHECK #13 (Upgrade Validation from Y-1 to Y with E2E Tests) and CHECK #15 (Account Role Permission Validation) are standard (can FAIL); CHECK #8 (Feature Gates), CHECK #9 (API Resources and CRD Diff Validation), CHECK #10 (Critical Alerts Diff Validation), CHECK #11 (Cluster Install and Delete Validation), and CHECK #14 (Release Notes Fleet Risk) are informational only. CHECK #12 (Target E2E Validation) is hybrid (e2e quality informational, alert-monitoring gate can FAIL). Feature Gates always executes last.
- **GA Readiness Validation**: Standalone script (`scripts/prod/gap-ga-validation.py`) for SREs to run manually; not part of CI pipeline
- **5.x is AWS/STS-only**: All GCP/WIF checks are skipped for 5.x+ versions. Use `is_version_5x()` from `common.py`. OSD GCP skip is **per-version** (a 4.x baseline still gets GCP marketplace/WIF checked even when target is 5.x). Applies to `gap-gcp-wif.py`, `gap-ocm-version-gate.py`, `gap-versions-channels.py`, and `gap-ga-validation.py`. Checks #9–#12 compare `--topology hcp`, `--topology classic`, and `--topology osd-gcp`, each to itself. OSD GCP snapshots/JUnit are skipped when either compared minor is 5.x. Check #13 (Upgrade Validation from Y-1 to Y with E2E Tests) covers HCP, Classic, and OSD GCP (`osd-gcp-upgrade-staging-y-minus-1`). Missing snapshots/JUnit → SKIP. For **5.x targets**, use HCP/Classic upgrade paths (OSD GCP → 5.x is not a product path; missing/no matching job → SKIP). 5.0 is treated as another OpenShift version.
- **GA-aware channel checking**: `gap-versions-channels.py` checks all channels (candidate, fast, stable, eus) for GA versions but only candidate for pre-GA. This applies to both channel availability AND marketplace checks. Channel availability FAILs for GA or next-after-GA targets, WARNs for further-out dev versions
- **Marketplace validation**: Three categories — **ROSA Classic** (OCM API `rosa_enabled`), **ROSA HCP** (`rosa list versions --hosted-cp`), **OSD GCP** (OCM API `gcp_marketplace_enabled`, 4.x only, skipped per-version for 5.x). GA severity: ROSA HCP → FAIL (all), ROSA Classic → FAIL (4.x) / WARN (5.x), OSD GCP → FAIL (4.x only). Non-GA is informational only

## Essential Commands

```bash
# Lint (same as Prow `make lint`)
make setup
make lint

# Run all analyses (auto-detects latest stable → candidate)
./scripts/gap-all.sh

# Single version auto-resolve (RECOMMENDED)
./scripts/gap-all.sh --version 4.21  # GA: z-stream comparison
./scripts/gap-all.sh --version 4.22  # Pre-GA: cross-minor
./scripts/gap-all.sh --version 5.0   # 5.x: 4.22 → 5.0 (special mapping)
./scripts/gap-all.sh --version 5.1   # 5.x: 4.23 → 5.1 (special mapping)
OPENSHIFT_VERSION=4.22 ./scripts/gap-all.sh

# Explicit versions (both required)
./scripts/gap-all.sh --baseline 4.21 --target 4.22

# Dry-run mode (show versions only)
./scripts/gap-all.sh --version 4.21 --dry-run
./scripts/gap-all.sh --dry-run

# Test against nightly
BASE_VERSION=4.21 TARGET_VERSION=NIGHTLY ./scripts/gap-all.sh

# Individual analysis (examples)
python3 ./scripts/gap-aws-sts.py --version 4.22
python3 ./scripts/gap-aws-sts.py --baseline 4.21 --target 4.22
python3 ./scripts/gap-api-resources.py --version 4.22
python3 ./scripts/gap-api-resources.py --baseline 4.21 --target 4.22 --topology hcp
python3 ./scripts/gap-critical-alerts.py --version 4.22
python3 ./scripts/gap-critical-alerts.py --baseline 4.21 --target 4.22 --topology hcp
python3 ./scripts/gap-cluster-install.py --version 4.22
python3 ./scripts/gap-cluster-install.py --baseline 4.21 --target 4.22 --topology hcp
python3 ./scripts/gap-e2e-validation.py --version 4.22
python3 ./scripts/gap-e2e-validation.py --baseline 4.21 --target 4.22 --topology hcp
python3 ./scripts/gap-upgrade-e2e.py --version 4.22
python3 ./scripts/gap-upgrade-e2e.py --baseline 4.21 --target 4.22 --topology hcp
python3 ./scripts/gap-account-roles.py --version 4.22                 # missing perms upgrading to 4.22 from every lower minor
python3 ./scripts/gap-account-roles.py --baseline 4.21 --target 4.22  # baseline only resolves the target
python3 ./scripts/gap-account-roles.py --version 4.22 --ref <sha>     # read MCC role policies at a specific ref

# Release Notes Fleet Risk (Check #14; see docs/release-notes-fleet-risk.md)
python3 ./scripts/gap-release-notes-fleet-risk.py --version 5.0

# GA Readiness Validation (standalone, run manually by SREs - see docs/ga-readiness-validation.md)
python3 ./scripts/prod/gap-ga-validation.py --version 4.22
python3 ./scripts/prod/gap-ga-validation.py --baseline 4.21 --target 4.22

# Container testing
podman build -f ci/Containerfile -t gap-analysis:dev .
podman run --rm gap-analysis:dev gap-all.sh --baseline 4.21 --target 4.22

# Automated Prow failure fix (recommended)
export GH_TOKEN="..." && ./ci/prow-autofix.sh

# Manual Prow job trigger
./ci/trigger-prow-job.sh -w

# Manual review workflow
./ci/analyze-prow-failure.sh --work-dir ~/prow-analysis
./ci/fix-prow-failure.sh --work-dir ~/prow-analysis --create-pr
```

## Validation Checks

| Check # | Script | Validates | Exit on FAIL |
|---------|--------|-----------|--------------|
| **1** | gap-aws-sts.py | AWS STS policy files in `resources/sts/{version}/` match OCP release (per-file comparison) | Yes |
| **2** | gap-aws-sts.py | AWS acknowledgment files in `deploy/osd-cluster-acks/sts/{version}/` | Yes |
| **3** | gap-gcp-wif.py | GCP WIF templates in `resources/wif/{version}/` match OCP release (per-file comparison). **Skipped for 5.x+ targets (AWS/STS-only).** | Yes |
| **4** | gap-gcp-wif.py | GCP acknowledgment files in `deploy/osd-cluster-acks/wif/{version}/`. **Skipped for 5.x+ targets.** | Yes |
| **5** | gap-ocp-gate-ack.py | OCP admin gate acknowledgments in `deploy/osd-cluster-acks/ocp/{version}/` (conditional: if gates exist, both config.yaml + acknowledgment file required; if no gates, both files must be absent OR both files present with warning). **Acknowledgment file**: admin-ack.yaml OR admin-gates.yaml (either acceptable). **Check order**: acknowledgment file first, then config.yaml. If only one file present when no gates exist, validation fails. **Z-stream behavior**: For z-stream upgrades (e.g., 4.19.30 → 4.19.31), validates gates from 4.19 against acknowledgments in 4.20 (next minor) to detect if a z-stream adds a new gate. | Yes |
| **6** | gap-versions-channels.py | Version availability across OCM channels (candidate/fast/stable/eus for GA, candidate-only for pre-GA), marketplace: ROSA Classic (OCM API, FAIL 4.x / WARN 5.x), ROSA HCP (`rosa` CLI, FAIL), OSD GCP (OCM API, FAIL, **4.x only, skipped for 5.x+**). Channel FAIL: GA or next-after-GA target not in any channel. | Yes |
| **7** | gap-ocm-version-gate.py | OCM version gate existence, configurations, and metadata for target OCP versions (compared against baseline version gates). **WIF gate excluded from comparison for 5.x+ targets.** Fallback gracefully if OCM offline token / CLI is absent. | Yes |
| **8** | gap-feature-gates.py | Feature gate changes (Info only, always executed last). **Z-stream behavior**: When comparing z-stream versions (e.g., 4.21.15 → 4.21.16), shows default feature gates instead of differences. | No |
| **9** | gap-api-resources.py | Live ROSA API Resources and CRD from Prow GCS snapshots (Info only). HCP, Classic, and OSD GCP, each compared to itself. OSD GCP skipped for 5.x. Missing snapshots → SKIP. | No |
| **10** | gap-critical-alerts.py | Live ROSA PrometheusRule alerts from Prow GCS snapshots (Info only). Inherit/silence/review/not-applicable heuristics. Same topologies as Check #9. Missing snapshots → SKIP. | No |
| **11** | gap-cluster-install.py | Live ROSA ClusterOperator/node install health from Prow GCS snapshots (Info only). Same topologies as Check #9. Missing snapshots → SKIP. Delete-duration metrics are not in the snapshot yet. | No |
| **12** | gap-e2e-validation.py | Target-version rosa-e2e JUnit and alert monitoring (hybrid). HCP, Classic, and OSD GCP JUnit. OSD GCP skipped for 5.x. Missing JUnit → SKIP. Ordinary failed tests are reported as FAIL in the report and do not fail the job. Alert monitoring is a hard gate: present-and-failing `VerifyNoCriticalAlerts` → FAIL (exit 1); absent → SKIP. | Yes (alert-monitoring FAIL only) |
| **13** | gap-upgrade-e2e.py | Upgrade Validation from Y-1 to Y with E2E Tests (standard). Consumes rosa-e2e HCP, Classic, and OSD GCP Y-1 upgrade periodics. Missing JUnit → SKIP. Failed post-upgrade e2e or unhealthy ClusterOperators → FAIL. Duration from metrics or `finished.json`. Pre-upgrade COs SKIP until published. | Yes |
| **14** | gap-release-notes-fleet-risk.py | Release Notes Fleet Risk (Info only). Deterministic keyword scan of the target OCP release notes (docs.redhat.com) against a curated fleet-risk catalog (`scripts/release-notes-risk-rules.yaml`); `applies_to` intersected with the live fleet (per-minor cluster counts). Fetch/catalog failure → SKIP. Keyword highlighter; payload diff is a separate check. | No |
| **15** | gap-account-roles.py | Account Role Permission Validation (standard). Finds AWS IAM permissions a cluster's roles would be **missing when upgrading** to the target. Resolves the **supported upgrade-from versions from the Cincinnati graph** (stable/fast/candidate, +eus for even minors; falls back to previous minor), then per-role (per `resources/sts/{minor}/*.json`) diffs the target minor's role policies against each supported source at `--ref`/`MCC_REF` (default `master`), wildcard-aware/case-insensitive. **Two axes:** cross-minor (target vs each supported upgrade-from minor) and z-stream (`collect_sts_minor_history`: target minor policies at `--ref` vs their earliest git commit → permissions added mid-minor that early target-z-stream clusters lack); source versions labeled at z-stream granularity. Each missing permission is annotated **release-declared** (in the target release's CredentialsRequests via `oc adm release extract`) or **policy-curated** (installer/control-plane instance-role perms not in a CredentialsRequest — still required; annotation never drops them). Any cross-minor or z-stream gap → FAIL. Not scaffolded / ref unreachable / no supported sources → SKIP. AWS/STS applies to 5.x too (no GCP). | Yes |

**Standalone (not in CI pipeline):**

| Script | Purpose |
|--------|---------|
| scripts/prod/gap-ga-validation.py | ROSA Production GA Readiness validation — checks channel availability, ROSA CLI compatibility, marketplace availability (AWS/GCP), version gates, CI job status, SOP/runbook updates, GCP WIF template compatibility. Run manually by SREs before GA releases. See [docs/ga-readiness-validation.md](docs/ga-readiness-validation.md). |

**Expected baseline**: For target X.Y, baseline is X.(Y-1). Example: 4.22 expects 4.21 baseline.

## Critical Implementation Details

**gap-all.sh orchestrator:**
- **Nightly runner that follows the workflow YAML**: `run_all_steps` calls `scripts/run-workflow.py`, which reads the aggregated workflow YAML, expands the `rosa-gap-analysis-checks` chain, and reads each ref YAML's `commands:` — so the chain + ref YAML (not a hardcoded list) decide which checks run and in what order. `gap-all.sh` then executes each resolved `commands.sh` instead of calling `gap-*.py` directly, so `commands.sh` → `gap-*.py` is the single source of check logic shared with the ci-operator workflows. Keeps version resolution (incl. `BASE_VERSION`/`TARGET_VERSION`/`NIGHTLY`/`CANDIDATE`), `--steps`, `--dry-run`, OCM login (`ocm_authenticate`, in-container), combined report, summary, and exit logic; writes `${SHARED_DIR}/gap-versions.env` for the checks to source. Runs all selected checks even after a standard FAIL. GA readiness stays out (its ref is not in the workflow/chain). Prow is unchanged — nightlies still invoke `gap-all.sh`.
- Sets `GAP_FULL_REPORT=1` to skip individual HTML (generates JSON only)
- Feature gates runs last, aggregates reports via `generate-combined-report.py`, exits 1 on failures

**Version resolution (openshift_releases.py/sh):**
- **API endpoint**: Uses `/api/v1/releasestreams/accepted` (single call returning every accepted stream)
- **Sippy `/api/releases` is multi-product**: the deprecated `ga_dates` map carries an entry for **every** product Sippy tracks that has a GA date (`logging-6.6` → `OCP Logging`, plus OKD/Quay/ARO streams in `releases`). The latest-GA resolver selects the OCP subset from `release_attrs[<release>].product == "OCP"` (treating a release missing from `release_attrs` as OCP) and keeps a key-shape test as the guard before `tonumber`/`int()`: **exactly two** dot-separated runs of ASCII digits (`4.21`), since a minor is the only shape the callers resolve against — `4.21.3` and `4` are ignored and named by the diagnostic, not sorted in beside the minors. The README quick query must match that exact shape too (`tests/test_openshift_releases_sh.py` pins the three against each other). Never sort the raw `ga_dates` key set as OpenShift versions — that is what broke the 4.19 nightly. Both copies share the rule: `_JQ_OCP_GA_VERSIONS` in `openshift-releases.sh`, `_ocp_ga_versions()` in `openshift_releases.py`. Because the filter drops keys silently, both also log one bounded line naming the ignored keys — on success as well as failure, so the artifact explains the input shape (`_log_ignored_ga_keys()` / `log_ignored_ga_keys()`). Key **names** only, at most `_DIAGNOSTIC_SAMPLE_SIZE` of them, each truncated and charset-restricted: never a GA date, never the response
- **Per-major streams**: Stable/dev-preview streams are published per **major** version (`4-stable`/`4-dev-preview`, `5-stable`/`5-dev-preview`). Resolvers must derive the stream from the version being resolved via `stable_stream_for_version()` / `dev_preview_stream_for_version()` (both `openshift_releases.py` and `openshift-releases.sh`); never hardcode `4-stable`. `X-stable` also carries that major's RC builds, so stable/z-stream lookups exclude `-rc.`/`-ec.`
- **Single version resolution (RECOMMENDED)**: `--version` flag or `OPENSHIFT_VERSION` env var auto-resolves baseline and target:
  - **Baseline precedence**: stable > candidate (RC/EC) > CI > nightly
  - **Target precedence**: candidate (RC/EC) > CI > nightly
  - **GA or older** (version ≤ GA): z-stream comparison (e.g., `--version 4.21` → BASE=4.21.14, TARGET=4.21.15, both stable)
  - **Pre-GA in 4-dev-preview** (e.g., 4.22): cross-minor comparison (e.g., `--version 4.22` → BASE=4.21.15 stable, TARGET=4.22.0-rc.3 candidate if available, else CI/nightly)
  - **Other 4.x releases** (e.g., 4.23): cross-minor comparison (e.g., `--version 4.23` → BASE=4.22.0-rc.3 candidate, TARGET=4.23.0-rc.0 candidate if available, else CI/nightly)
  - **OpenShift 5.x special mappings** (major version transition from 4.x):
    - `--version 5.0` → BASE=4.22.x (latest stable), TARGET=5.0.0-rc.x (reflects 4.22 → 5.0 upgrade path)
    - `--version 5.1` → BASE=4.23.x (latest candidate), TARGET=5.1.0-rc.x (reflects 4.23 → 5.1 upgrade path)
    - `--version 5.2+` → BASE=5.(x-1) (normal progression, e.g., 5.1.x → 5.2.0-rc.x)
  - Uses sorted Sippy releases to find previous version; baseline prefers stable, target prefers candidate
- **Explicit versions**: `--baseline` AND `--target` (both required); minor versions (e.g., `--baseline 4.21 --target 4.22`) are resolved the same way as auto-detect (4.21 → 4.21.11, 4.22 → 4.22.0-rc.0); full versions (e.g., `4.21.7`, `4.22.0-rc.0`) are used as-is
- **Precedence**: `--version` > `OPENSHIFT_VERSION` > `--baseline` AND `--target` (both required) > `BASE_VERSION` AND `TARGET_VERSION` (both required) > auto-detect
- **Validation**: `--baseline` or `--target` cannot be used individually; both must be specified together, OR use `--version` for single-version auto-resolution
- Auto-detect (no args): queries Sippy API for GA version (e.g., 4.21), resolves to latest stable → latest candidate
- Keywords: `NIGHTLY` → latest dev nightly, `CANDIDATE` → latest dev candidate (RC from stable or EC from dev-preview)
- Minor version normalization: `4.21.7` → `4.21` for feature gates API
- **Quick version queries**: See README.md Quick Reference for curl commands to query accepted streams

**Validation (ack_validation.py):**
- Fetches files from managed-cluster-config GitHub repo via HTTPS
- Uses git sparse-checkout for efficient directory fetching
- Validates policy files match OCP release credential requests using **per-file comparison**
- Per-file validation: Aggregates all permission changes across individual CredentialRequest files, not just globally-new permissions (a permission can be new to one CR but already exist in another)
- Checks acknowledgment files (config.yaml, cloudcredential.yaml) for required structure
- Detects related PRs using GitHub REST API (unauthenticated, 60 req/hour limit) with gh CLI fallback

**Report generation (reporters.py):**
- Templates in `scripts/templates/*.html.j2`
- Filenames: `gap-analysis-{type}_{baseline}_to_{target}.{ext}`
- Combined report aggregates all individual JSON reports

**Python import pattern (all scripts):**
```python
sys.path.insert(0, str(Path(__file__).parent / 'lib'))
from common import log_info, log_success, log_error
from openshift_releases import resolve_gap_versions, extract_minor_version
from reporters import generate_html_report, generate_json_report
```

**Logging convention:**
- `log_info()`, `log_success()`, `log_warning()`, `log_error()` → stderr
- Color-coded: Blue [INFO], Green [SUCCESS], Yellow [WARNING], Red [ERROR]
- Stdout reserved for report generation

## CI/CD Integration

**Step registry (`ci-operator/step-registry/rosa/gap-analysis/`):**
- ci-operator step-registry implementation of the gap-analysis job (openshift/release layout, destined upstream). See [docs/step-registry-workflow.md](docs/step-registry-workflow.md)
- **Refs**: 5 lifecycle (`setup`, `ocm-auth`, `resolve-versions`, `report`, `cleanup`) + 12 check refs (one per gap-all.sh check; `critical-alerts-diff` renamed to avoid colliding with the upstream capture ref) + `ga-validation` (GA readiness — **individual-only, not in any workflow/chain**; GA readiness stays standalone/manual, not CI)
- **Chain** `rosa-gap-analysis-checks` (all 13 checks, `release-notes` and `account-roles` then feature-gates last). **2 workflows**: `rosa-gap-analysis-aggregated` (checks + combined report), `rosa-gap-analysis-independent` (per-check reports, no aggregation). Both run the checks chain in **`post`** (not `test`) so every check runs even after a failure; a standard-check FAIL still fails the job.
- **OCM auth**: ocm-auth + the 12 check refs mount the `rosa-e2e`/`gap-analysis` credential collection at `/var/run/ocm-credentials` (keys `sso-client-id`/`sso-client-secret`, matching the CI config) and log in via `scripts/lib/ocm_auth.sh` — each step loads `OCM_CLIENT_ID`/`OCM_CLIENT_SECRET` and authenticates in its own pod (`ocm_load_credentials` + `ocm_authenticate`).
- Each check ref self-reports; state via `${SHARED_DIR}` (`gap-versions.env`, `ocm-token`), artifacts via `${ARTIFACT_DIR}`; refs use `from: gap-analysis` (the ci/Containerfile image). Validate with openshift/release `make validate-step-registry` (ci-operator-configresolver `--validate-only`)

**Container (ci/Containerfile):**
- Base: UBI9
- Includes: `oc` CLI, Python 3, PyYAML, Jinja2, `jq`, `yq`, `gh`, curl, git, make, bash
- Scripts + step registry copied in (`/gap-analysis/scripts/` + `/gap-analysis/ci-operator/`), scripts in PATH; `gap-all.sh` delegates to the check `commands.sh` via `REGISTRY_DIR` (CI jobs also get them from the `from: src` checkout)
- Writable temp dirs (`/tmp/.cache`, `/tmp/gap-analysis-data`) for random UID support
- Working directory: `/gap-analysis`

**Prow jobs:**
- Use `build_root.project_image.dockerfile_path: ci/Containerfile`
- Scripts execute directly (no repo clone needed)
- Reports saved to `${ARTIFACT_DIR}` if specified via `REPORT_DIR` env var

**Automated fix (ci/prow-autofix.sh):**
- One-step: discover matching periodics (`…-periodics-nightly-*`) → if failed: analyze → generate fixes → create PR
- `--generate-only` writes MCC files without opening a GitHub PR (chai-bot uses this instead of `--create-pr`)
- `--skip-if-pr-exists` skips when an open MCC PR already exists for that OCP minor
- Auto-creates temp directory, auto-cleanup after PR creation
- Requires `GH_TOKEN` unless `--generate-only` or `--dry-run`
- Options: `--test-mode`, `--dry-run`, `--generate-only`, `--skip-if-pr-exists`, `--job-name`, `--job-id`, `--verbose`

**Chai-bot gap-analysis health report (scheduled, not a Prow post-step):**
- Instructions: `.chai-bot/rosa_gap_analysis_health_report.md` (included from ship-help-bot)
- Runs Monday and Thursday 10:00 UTC. Slack scoreboard of gap-analysis periodics (7-day pass %) plus **MCC PR autofix** for CHECK #1–#5
- Same scripts as the laptop path: `analyze-prow-failure.sh` (gcloud GCS download) then `fix-prow-failure.sh --generate-only`. Chai-bot opens the GitHub PR (`priv_scm_create_change_request`) instead of `--create-pr`
- Does not open a second PR if one already exists for that OCP minor (branch `ocp-X.Y-gap-analysis-update` **or** title containing `Add OCP {minor} Gap Analysis`)

**Configuration (ci/pr-defaults.sh):**
- Standardized defaults: `TARGET_REPO`, `FORK_REPO`, `LABELS`, `REVIEWERS`, `GITHUB_USERNAME`, `GIT_USER_NAME`, `GIT_USER_EMAIL`
- Optional overrides via environment variables or command-line flags
- Required: `GH_TOKEN` for GitHub API access

**Manual trigger (ci/trigger-prow-job.sh):**
- Requires auth to OpenShift CI cluster
- Uses Gangway API for triggering jobs (write operations)
- `-w` flag polls for completion via Prow deck API

**Manual analyzer (ci/analyze-prow-failure.sh):**
- Checks most recent Prow job; downloads artifacts from GCS if failed
- Exits gracefully if most recent job is successful
- Parses JSON report → extracts validation failures (CHECK #1-5) → generates fix content
- Work directory: `.tmp/gap-work/analysis-*` (temp) or `--work-dir` (persistent)
- Outputs failure-summary.md with missing files, permission changes, exact fix content
- Use `--job-id` to analyze specific older failed jobs

**File generation (ci/lib/generate-fixes.py):**
- **Copy-first strategy**: Copies ALL files from previous version (baseline) to ensure completeness
- **Preserve structure**: Filenames, JSON key casing, and file structure maintained from baseline
- **Update only diffs**: Extracts CredentialRequests from both baseline and target, applies only permission changes
- **No new files**: Updates existing files based on CR matches; infrastructure files (sts_installer_*, sts_instance_*, sts_ocm_*, sts_support_*, operator_iam_role_policy.json, osd_scp_policy.json) copied unchanged
- **Key casing preservation**: Matches IAM policy format from baseline (Action/Effect/Resource capitalized)
- **Fuzzy matching**: Maps target CredentialRequests to baseline filenames using namespace/name matching
- **AWS STS**: Copies from `resources/sts/{baseline}/` → `resources/sts/{target}/`, updates matched CRs only
- **GCP WIF**: Copies from `resources/wif/{baseline}/` → `resources/wif/{target}/`, updates version strings (v4.21 → v4.22)

**Manual PR creator (ci/fix-prow-failure.sh):**
- Generates files → validates (JSON, YAML, WIF via `validate-wif-template.sh`) → **runs `make`** → creates PR
- **Make step (REQUIRED)**: Runs `make` in managed-cluster-config to generate ACM policies and hack templates; PR created ONLY if make succeeds
- **Make verification**: After commit, re-runs `make` to verify idempotency (no changes on re-run); prevents CI check failures
- WIF validation: service account ID (max 25 chars), role ID (max 50 chars), format checks; requires `yq`
- Work directory: requires `--work-dir`; auto-cleanup for temp dirs, preserves user-specified paths
- PR template (`ci/templates/pr-body.md`): URLs (Prow job, HTML report), versions, failure summary, file counts, permission changes per-file
- AWS permissions: shows per-file added/removed actions in PR description
- Conditional OCP acks: skips config.yaml if no gates found
- File staging: commits ALL files (gap-analysis + make-generated), PR description lists only gap-analysis files
- Workflow: clone fork → create branch → copy gap-analysis files → **`make`** → stage all → verify clean → commit → **verify `make` idempotent** → push → PR
- PR replacement: closes existing PR for same branch and creates new one with updated changes

## Development

**Adding new analysis script:**
1. Create `scripts/gap-new-analysis.py` with standard import pattern
2. Create template: `scripts/templates/new-analysis.html.j2`
3. Add to `scripts/gap-all.sh` orchestrator (before feature gates)
4. Update `ci/Containerfile` if new dependencies needed
5. Test with explicit versions before using auto-detect

**Modifying templates:**
- Edit Jinja2 HTML files in `scripts/templates/`
- Common variables: `type`, `baseline`, `target`, `timestamp`, `comparison`, `validation`
- Test by running corresponding script

**Shared libraries (scripts without `main()` live in `scripts/lib/`, not `scripts/`):**
- `common.py` - Logging, color codes, command checks, project root detection, `is_pre_ga_version()`, `is_version_5x()`
- `openshift_releases.py` - Version resolution, Sippy queries, minor version extraction, `is_ga_minor_version()`
- `reporters.py` - Multi-format report generation
- `ack_validation.py` - managed-cluster-config validation logic
- `marketplace.py` - AWS/GCP marketplace enablement checks (used by gap-aws-sts, gap-gcp-wif, gap-ga-validation)
- `role_permissions.py` - Account-role permission helpers for CHECK #14 (`supported_upgrade_source_minors` resolves supported upgrade-from minors+z-stream versions from the Cincinnati graph; `collect_sts_policies` reads every `resources/sts/{minor}/*.json` at a ref; `compare_upgrade_permissions` does the per-role cross-minor diff with release-declared/policy-curated annotation; `collect_sts_minor_history` does the z-stream (git-history) diff; wildcard-aware `find_missing_actions`; used by gap-account-roles)
- `prow_artifacts.py` - Prow GCS snapshot/JUnit fetch for Checks #9-13
- `logging.sh` - Bash logging functions
- `openshift-releases.sh` - Bash version resolution (includes `resolve_openshift_version()`, `get_latest_version_for_line()`, `get_previous_z_stream_version()`, `get_all_minor_versions_from_accepted_streams()`)
- `ci/lib/failure-parser.sh` - CI-specific Prow failure parsing utilities
- `ci/lib/prow-api.sh` - CI-specific Prow API interaction utilities
- `ci/lib/validate-wif-template.sh` - WIF template validation (service account/role ID constraints)

## Runtime Dependencies

**Core analysis:**
- `oc` (OpenShift CLI)
- `python3`
- `PyYAML` (`pip install pyyaml`)
- `curl` (Sippy API)
- `jq` (bash JSON parsing)
- `gh` (GitHub CLI - optional fallback for PR link detection if GH_TOKEN set)
- `rosa` (ROSA CLI - ROSA HCP and OSD GCP marketplace checks; optional with graceful fallback)
- `ocm` (OCM CLI - ROSA Classic marketplace, channel data, version gates; optional with graceful fallback)

**CI/failure analysis:**
- `gcloud` (GCS artifact downloads via `gcloud storage cp`)

**PR creation (fix-prow-failure.sh):**
- `yq` (WIF template validation) - https://github.com/mikefarah/yq

Python packages (`PyYAML`, `Jinja2`) listed in `requirements.txt`; install with `pip install -r requirements.txt`. Container dependencies managed via `ci/Containerfile`.
