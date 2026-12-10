---
name: account-roles-gap
description: >
  Find the AWS IAM permissions a cluster's account/operator/instance roles would be
  MISSING when it upgrades to a target OpenShift version (CHECK #14). Compares the target
  version's managed-cluster-config resources/sts/{minor}/ role policies, per role, against the
  supported versions that can upgrade to it (resolved from the Cincinnati upgrade graph); any
  action the target role policy grants but a source role policy lacks (wildcard-aware) is a
  permission that upgrading cluster would be missing. Catches the blind spot fresh-role e2e jobs
  never signal (incident ITN-2026-00340 — e.g. a new control-plane ELB permission). Each missing
  permission is annotated release-declared (in the target release CredentialsRequests) or
  policy-curated (installer/control-plane roles — still required). Standard check: exits 1 when
  any upgrade-from version is missing permissions (FAIL), 0 on PASS or SKIP. Generates HTML and JSON reports.
compatibility:
  required_tools:
    - python3
    - git (for fetching managed-cluster-config policies)
    - oc (OpenShift CLI - optional; only to annotate missing perms release-declared vs policy-curated)
---

# Account Role Permission Gap Analysis (CHECK #14)

Find which IAM permissions a cluster's roles will be missing when it upgrades to a
target OpenShift version.

## When to Use This Skill

Trigger this skill when:
- Validating that clusters on older versions can upgrade to a target without their
  account/operator/instance roles lacking a permission the new version needs
- Investigating permission-related upgrade failures (e.g. incident ITN-2026-00340,
  where a 4.22 control-plane role needed `elasticloadbalancing:DescribeTargetGroupAttributes`
  that clusters upgrading from 4.16–4.21 didn't have)
- Checking the exposure of old EUS lines (e.g. 4.16) whose roles lag the furthest

## What This Analyzes

For the **upgrade-to (target)** version it compares, **per role (per `resources/sts/{minor}/*.json`
policy file)**, every lower minor a cluster could be **upgrading from**:

```
missing[source][role] = actions( target role policy )  −  actions( source role policy )
                        (wildcard-aware: ec2:* / ec2:Describe* cover the actions they expand to)
```

- The **supported upgrade-from versions** are resolved from the **Cincinnati upgrade graph**
  (the target's stable/fast/candidate channels, plus eus for an even minor; falls back to the
  previous minor if Cincinnati is unavailable). Role policies are read from managed-cluster-config
  at `--ref` (default `master`). No single baseline, no pin.
- Role files new in the target (absent from a source) are reported as **new roles**, not as
  missing permissions on an existing role.
- Each missing permission is annotated **release-declared** (present in the target release's
  CredentialsRequests, via `oc adm release extract`) or **policy-curated** (installer/control-plane
  instance-role permissions not expressed as a CredentialsRequest). Annotation is informational —
  it never drops a permission, since policy-curated ones (like the incident's control-plane ELB
  action) are still required by the target role. If `oc` is unavailable the annotation is skipped.
- **Z-stream axis:** in addition to the cross-minor comparison, the target minor's policies are
  diffed against their **earliest git revision** (`collect_sts_minor_history`) to surface permissions
  z-streams added mid-minor — what a cluster provisioned on an early target z-stream (e.g. 4.22.3)
  and upgrading to a later one (4.22.20) would be missing. Supported source versions are also shown
  at z-stream granularity (e.g. `4.21.44 → 4.22.25`). A gap on either axis FAILs.
- Any upgrade-from version missing permissions → **FAIL** (exit 1). None → **PASS**.
  Target not scaffolded / ref unreachable / no lower minors → **SKIP** (exit 0).

This differs from CHECK #1 (AWS STS): CHECK #1 validates the repo policy *files* match the OCP
release per-file and treats non-CredentialsRequests additions as warnings. CHECK #14 reframes
per-role additions as **upgrade-blocking gaps → FAIL**, and covers the instance/control-plane
roles CHECK #1 only warns on.

## Workflow

### Step 1: Resolve the target
Only the **target** matters (the version being upgraded to). `--version 4.22` resolves the
target; `--baseline X --target Y` uses the baseline only to resolve Y.

### Step 2: Run the analysis
```bash
# Target auto-resolved; compares against every lower upgrade-from minor
python3 ./scripts/gap-account-roles.py --version 4.22

# Explicit target
python3 ./scripts/gap-account-roles.py --baseline 4.21 --target 4.22

# Read managed-cluster-config role policies at a specific ref (commit/branch/tag)
python3 ./scripts/gap-account-roles.py --version 4.22 --ref 28b3add9
MCC_REF=28b3add9 python3 ./scripts/gap-account-roles.py --version 4.22
```

### Step 3: Interpret results
- **PASS (exit 0)** — no upgrade-from version is missing any permission the target needs.
- **FAIL (exit 1)** — the report lists, per upgrade-from version, each role and the exact
  missing actions (e.g. `sts_instance_controlplane_permission_policy.json → elasticloadbalancing:DescribeTargetGroupAttributes`).
- **SKIP (exit 0)** — target policies unavailable or nothing lower to compare.

```bash
jq '.sources[] | {from: .minor, missing: .missing_count, roles: .missing_roles}' \
  reports/gap-analysis-account-roles_*.json
```

## Example Interaction

**User**: "What permissions would a 4.16 cluster be missing upgrading to 4.22?"

**Response**:
```bash
python3 ./scripts/gap-account-roles.py --version 4.22 --verbose
# FAIL → lists per upgrade-from version; the 4.16 → 4.22 row shows, e.g.:
#   sts_instance_controlplane_permission_policy.json: elasticloadbalancing:DescribeTargetGroupAttributes
#   sts_installer_permission_policy.json: elasticloadbalancing:RemoveTags, iam:GetOpenIDConnectProvider
#   openshift_capa_controller_manager_credentials_policy.json: ec2:AllocateHosts, ec2:DescribeInstanceTypes, ec2:ReleaseHosts
```

## Output Format

Log messages go to stderr; HTML/JSON reports go to the report directory:
```
reports/gap-analysis-account-roles_<baseline>_to_<target>_<timestamp>.{html,json}
```

JSON fields: `validation_result`, `target`/`target_minor`/`ref`,
`summary.{source_count,sources_with_gaps,total_missing,differences_count}`, and
`sources[]` = `{minor, missing_roles:{file:[actions]}, new_roles:[file], missing_count}`
(newest upgrade-from first).
