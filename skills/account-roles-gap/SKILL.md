---
name: account-roles-gap
description: >
  Find the AWS IAM permissions a cluster's account/operator/instance roles would be
  MISSING when it upgrades from the baseline to a target OpenShift version (CHECK #15).
  Per role, diffs the target minor's managed-cluster-config resources/sts/{minor}/ role
  policy files against the baseline minor's; any action the target role policy grants but
  the baseline role policy lacks (wildcard-aware) is a permission the upgrading cluster
  would be missing. Catches the blind spot fresh-role e2e jobs never signal (incident
  ITN-2026-00340 — e.g. a new control-plane ELB permission). Each missing permission is
  annotated release-declared (in the target release CredentialsRequests) or policy-curated
  (installer/control-plane roles — still required). Standard check: exits 1 when the
  baseline→target comparison finds missing permissions (FAIL), 0 on PASS or SKIP. Generates
  HTML and JSON reports.
compatibility:
  required_tools:
    - python3
    - git (for fetching managed-cluster-config policies)
    - oc (OpenShift CLI - optional; only to annotate missing perms release-declared vs policy-curated)
---

# Account Role Permission Gap Analysis (CHECK #15)

Find which IAM permissions a cluster's roles will be missing when it upgrades from the
baseline minor to a target OpenShift version.

## When to Use This Skill

Trigger this skill when:
- Validating that a cluster on the baseline minor can upgrade to the target without its
  account/operator/instance roles lacking a permission the new version needs
- Investigating permission-related upgrade failures (e.g. incident ITN-2026-00340,
  where a 4.22 control-plane role needed `elasticloadbalancing:DescribeTargetGroupAttributes`
  that clusters upgrading from 4.21 didn't have)

## What This Analyzes

It compares, **per role (per `resources/sts/{minor}/*.json` policy file)**, the
**baseline minor** (upgrade-from) against the **target minor** (upgrade-to):

```
missing[role] = actions( target role policy )  −  actions( baseline role policy )
                (wildcard-aware: ec2:* / ec2:Describe* cover the actions they expand to)
```

- Both minors' role policies are read from managed-cluster-config at `--ref` (default
  `master`). The baseline and target come from `resolve_gap_versions` (the same resolution
  every gap script uses, special-mapping aware — e.g. `5.0` → baseline `4.22`).
- Role files new in the target (absent from the baseline) are reported as **new roles**,
  not as missing permissions on an existing role.
- Each missing permission is annotated **release-declared** (present in the target release's
  CredentialsRequests, via `oc adm release extract`) or **policy-curated** (installer/control-plane
  instance-role permissions not expressed as a CredentialsRequest). Annotation is informational —
  it never drops a permission, since policy-curated ones (like the incident's control-plane ELB
  action) are still required by the target role. If `oc` is unavailable the annotation is skipped.
- A per-role comparison (not a union of all role actions) is what catches the incident: on the
  baseline the ELB action is already on the support/installer policies and missing only on the
  control-plane file — a union would hide it.
- Any role missing permissions → **FAIL** (exit 1). None → **PASS** (exit 0).
  Target/baseline minor not scaffolded, or a same-minor (z-stream) comparison with no cross-minor
  role-policy diff → **SKIP** (exit 0). A managed-cluster-config fetch failure → execution error (exit 1).

This differs from CHECK #1 (AWS STS): CHECK #1 validates the repo policy *files* match the OCP
release per-file and treats non-CredentialsRequests additions as warnings. CHECK #15 reframes
baseline→target per-role additions as **upgrade-blocking gaps → FAIL**, and covers the
instance/control-plane roles CHECK #1 only warns on.

## Workflow

### Step 1: Resolve baseline and target
`--version 4.22` auto-resolves both the baseline (4.21) and the target (4.22);
`--baseline X --target Y` sets them explicitly.

### Step 2: Run the analysis
```bash
# Baseline + target auto-resolved
python3 ./scripts/gap-account-roles.py --version 4.22

# Explicit baseline and target
python3 ./scripts/gap-account-roles.py --baseline 4.21 --target 4.22

# Read managed-cluster-config role policies at a specific ref (commit/branch/tag)
python3 ./scripts/gap-account-roles.py --version 4.22 --ref 28b3add9
MCC_REF=28b3add9 python3 ./scripts/gap-account-roles.py --version 4.22
```

### Step 3: Interpret results
- **PASS (exit 0)** — upgrading from the baseline is missing no permission the target needs.
- **FAIL (exit 1)** — the report lists each role and the exact missing actions
  (e.g. `sts_instance_controlplane_permission_policy.json → elasticloadbalancing:DescribeTargetGroupAttributes`).
- **SKIP (exit 0)** — target/baseline minor not scaffolded, or a same-minor (z-stream) comparison.

```bash
jq '.sources[] | {from: .minor, missing: .missing_count, roles: .missing_roles}' \
  reports/gap-analysis-account-roles_*.json
```

## Example Interaction

**User**: "What permissions would a 4.21 cluster be missing upgrading to 4.22?"

**Response**:
```bash
python3 ./scripts/gap-account-roles.py --baseline 4.21 --target 4.22 --verbose
# FAIL → lists each role under the 4.21 → 4.22 comparison, e.g.:
#   sts_instance_controlplane_permission_policy.json: elasticloadbalancing:DescribeTargetGroupAttributes
#   sts_installer_permission_policy.json: elasticloadbalancing:RemoveTags, iam:GetOpenIDConnectProvider
```

## Output Format

Log messages go to stderr; HTML/JSON reports go to the report directory:
```
reports/gap-analysis-account-roles_<baseline>_to_<target>_<timestamp>.{html,json}
```

JSON fields: `validation_result`, `baseline`/`baseline_minor`, `target`/`target_minor`/`ref`,
`summary.{source_count,sources_with_gaps,total_missing,differences_count}`, and
`sources[]` = `{minor, missing_roles:{file:[{action,required_by_release}]}, new_roles:[file], missing_count}`
(the single baseline→target comparison).
