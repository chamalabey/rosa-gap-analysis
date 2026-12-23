#!/usr/bin/env python3
"""Account Role Permission Gap Analysis (CHECK #15).

Finds the AWS IAM permissions a cluster's account/operator/instance roles would be
MISSING when it upgrades from the baseline minor to the target minor. Per role (per
managed-cluster-config ``resources/sts/{minor}/`` policy file) it compares the
target minor's role policy against the baseline minor's: any action the target role
policy grants but the baseline role policy does not (wildcard-aware) is a permission
a cluster upgrading from the baseline would lack at the target.

Why this exists: CI/e2e jobs always create *fresh* account roles and never validate
that a cluster upgrading from the baseline has every permission the target version's
roles require, so a permission the target adds to a role (e.g. an ELB action on the
control-plane role) can be missing from an upgrading cluster's role
(incident ITN-2026-00340). Comparison is per role policy file, so a permission added
to only one role (support/installer vs control-plane) is still caught. Pure
managed-cluster-config policy comparison — no ``oc``/CredentialsRequests needed
(the target release CredentialsRequests are used only to annotate each finding).

Standard check: exits 1 when the baseline → target comparison finds missing
permissions (FAIL) or on execution error (STS policies unreachable). Exits 0 on
PASS or SKIP (target or baseline minor not scaffolded, or baseline and target share
a minor so there is no cross-minor role-policy diff).
"""

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

# Standard import pattern.
sys.path.insert(0, str(Path(__file__).parent / 'lib'))
sys.path.insert(0, str(Path(__file__).parent))

from common import log_info, log_success, log_error, log_warning
from openshift_releases import resolve_gap_versions, extract_minor_version
from reporters import (
    generate_html_report,
    generate_json_report,
    generate_status_report,
    build_status_details,
    format_failure_message,
)
from role_permissions import (
    collect_sts_policies,
    compare_upgrade_permissions,
    extract_release_required_actions,
    minor_lt,
)

CHECK_NUMBER = 15
CHECK_NAME = "Account Role Permission Gap"
REPORT_TYPE = "Account Role Permission Validation"


def main():
    parser = argparse.ArgumentParser(
        description='Find AWS account-role permissions a cluster would be missing when upgrading from the baseline to the target OpenShift version.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single version (baseline + target auto-resolved)
  %(prog)s --version 4.22

  # Explicit baseline and target
  %(prog)s --baseline 4.21 --target 4.22

  # Against a specific managed-cluster-config ref
  %(prog)s --version 4.22 --ref 28b3add9

Exit Codes:
  0 - PASS (upgrading from the baseline is missing no permission the target needs)
      or SKIP (target/baseline minor not scaffolded, or same minor — no diff)
  1 - FAIL (upgrading from the baseline would be missing required permissions) or
      execution error (STS policies unreachable)
        """,
    )
    parser.add_argument('--version', help='Single version to analyze (auto-resolves baseline and target)')
    parser.add_argument('--baseline', help='Baseline (upgrade-from) version (requires --target)')
    parser.add_argument('--target', help='Target (upgrade-to) version (requires --baseline)')
    parser.add_argument('--ref',
                        default=os.environ.get('MCC_REF', 'master'),
                        help='managed-cluster-config git ref to read STS policies from '
                             '(branch, tag, or commit SHA; default: master, env: MCC_REF)')
    parser.add_argument('--report-dir',
                        default=os.environ.get('REPORT_DIR', 'reports'),
                        help='Directory to store reports (default: reports/, env: REPORT_DIR)')
    parser.add_argument('--verbose', action='store_true', help='Enable verbose logging')
    parser.add_argument('--dry-run', action='store_true',
                        help='Show versions that would be used and exit (no analysis performed)')
    args = parser.parse_args()

    baseline, target = resolve_gap_versions(
        version=args.version, baseline=args.baseline, target=args.target
    )
    ref = args.ref
    baseline_minor = extract_minor_version(baseline)
    target_minor = extract_minor_version(target)

    log_info("Starting Account Role Permission Gap Analysis (CHECK #15)")
    log_info("=========================================")
    log_info(f"Upgrade-from (baseline): {baseline}  (minor {baseline_minor})")
    log_info(f"Upgrade-to (target):     {target}  (minor {target_minor})")
    log_info(f"managed-cluster-config ref: {ref}")
    log_info("Comparing the target minor role policies against the baseline minor, per role")
    log_info("=========================================")

    if args.dry_run:
        log_info("Dry-run mode enabled - exiting without performing analysis")
        sys.exit(0)

    report_dir = args.report_dir
    os.makedirs(report_dir, exist_ok=True)
    timestamp_suffix = f"_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    def write_reports(report_data, status, status_details):
        """Emit JSON (+HTML unless GAP_FULL_REPORT) and the orchestrator status file."""
        base = f"gap-analysis-account-roles_{baseline}_to_{target}{timestamp_suffix}"
        json_file = os.path.join(report_dir, f"{base}.json")
        generate_json_report(report_data, json_file)
        log_info(f"JSON report generated: {json_file}")
        if os.environ.get('GAP_FULL_REPORT'):
            log_info("Skipping HTML report (full report will be generated)")
        else:
            html_file = os.path.join(report_dir, f"{base}.html")
            generate_html_report(report_data, html_file)
            log_info(f"HTML report generated: {html_file}")
        generate_status_report(
            check_number=CHECK_NUMBER, check_name=CHECK_NAME,
            status=status, details=status_details, report_dir=report_dir,
        )

    # --- Collect every STS policy minor from managed-cluster-config ------------
    log_info(f"Collecting STS role policies from managed-cluster-config at ref '{ref}'...")
    policies, source_meta = collect_sts_policies(ref=ref)

    base_report = {
        'type': REPORT_TYPE,
        'baseline': baseline,
        'target': target,
        'baseline_minor': baseline_minor,
        'target_minor': target_minor,
        'ref': ref,
        'timestamp': datetime.now().isoformat(),
        'source': source_meta,
    }

    def skip(reason):
        log_warning(f"SKIP - {reason}")
        report_data = {
            **base_report,
            'validation_result': 'SKIP',
            'summary': {'source_count': 0, 'sources_with_gaps': 0,
                        'total_missing': 0, 'differences_count': 0},
            'sources': [],
            'note': reason,
        }
        status_details = build_status_details(
            f"SKIP: {reason}", None, differences_count=0, validation_checked=False)
        write_reports(report_data, 'SKIP', status_details)
        log_info("✅ SKIP - upgrade permission validation skipped")
        sys.exit(0)

    def execution_error(reason):
        log_error(f"ERROR - {reason}")
        report_data = {
            **base_report,
            'validation_result': 'ERROR',
            'summary': {'source_count': 0, 'sources_with_gaps': 0,
                        'total_missing': 0, 'differences_count': 0},
            'sources': [],
            'note': reason,
            'error_message': reason,
        }
        status_details = build_status_details(
            f"ERROR: {reason}", [reason], differences_count=0, validation_checked=False)
        write_reports(report_data, 'ERROR', status_details)
        log_error("❌ ERROR - account role permission validation could not run")
        sys.exit(1)

    # A fetch failure (clone/checkout/sparse) is an execution error, not a SKIP —
    # a silent exit 0 would record a false pass in gap-all.sh. SKIP is reserved for
    # a reachable ref that simply has not scaffolded a minor's policies yet.
    if policies is None:
        execution_error(source_meta.get('error') or 'STS policies unavailable')
    if target_minor not in policies:
        skip(f"no STS policies for target minor {target_minor} at ref '{ref}' "
             f"(not scaffolded yet?)")
    if baseline_minor not in policies:
        skip(f"no STS policies for baseline minor {baseline_minor} at ref '{ref}' "
             f"(not scaffolded yet?)")
    if not minor_lt(baseline_minor, target_minor):
        skip(f"baseline minor {baseline_minor} is not below target minor {target_minor} "
             f"(same-minor/z-stream upgrade has no cross-minor role-policy diff)")

    # --- Annotation: which missing permissions the target release declares -----
    # The target release's CredentialsRequests cover operator roles only; installer
    # and control-plane instance-role permissions are curated in the MCC policy and
    # appear here as "policy-curated" (still required — never dropped).
    log_info("Cross-referencing target release CredentialsRequests (annotation only)...")
    release_required = extract_release_required_actions(target, cloud="aws")
    base_report['release_check'] = {
        'available': release_required is not None,
        'action_count': len(release_required) if release_required else 0,
    }
    if release_required is None:
        log_warning("Target CredentialsRequests unavailable (missing oc?); missing "
                    "permissions will not be annotated release-declared vs policy-curated")

    # --- Baseline → target: per-role permission gap ----------------------------
    log_info(f"Comparing role policies: {baseline_minor} (baseline) → {target_minor} (target)...")
    sources = compare_upgrade_permissions(policies, target_minor,
                                          source_minors=[baseline_minor],
                                          release_required=release_required)
    if not sources:
        skip(f"baseline minor {baseline_minor} has no STS policies at ref '{ref}' to compare")

    total_missing = sum(s['missing_count'] for s in sources)
    sources_with_gaps = sum(1 for s in sources if s['missing_count'] > 0)
    roles_with_gaps = sum(len(s['missing_roles']) for s in sources)
    release_required_total = sum(s.get('release_required_count', 0) for s in sources)
    policy_only_total = sum(s.get('policy_only_count', 0) for s in sources)

    summary = {
        'source_count': len(sources),
        'sources_with_gaps': sources_with_gaps,
        'roles_with_gaps': roles_with_gaps,
        'total_missing': total_missing,
        'differences_count': total_missing,
        'release_required': release_required_total,
        'policy_only': policy_only_total,
        'release_check_available': release_required is not None,
    }

    failure_errors = []
    for s in sources:
        if s['missing_count'] == 0:
            continue
        log_error(f"  Upgrading from {s['minor']} → {target_minor} "
                  f"({s['missing_count']} missing):")
        for role, entries in sorted(s['missing_roles'].items()):
            log_error(f"    {role}:")
            for e in entries:
                req = e['required_by_release']
                tag = ('' if req is None else ' [release-declared]' if req else ' [policy-curated]')
                log_error(f"        • {e['action']}{tag}")
                failure_errors.append(f"from {s['minor']}: {role} missing {e['action']}")

    if total_missing == 0:
        validation_result = 'PASS'
        log_success("=" * 60)
        log_success(f"✓ VALIDATION PASSED - Upgrading from {baseline_minor} has every "
                    f"permission the {target_minor} role policies require")
        log_success("=" * 60)
        status_message = f"0 missing permissions ({baseline_minor} → {target_minor})"
        status_details = build_status_details(
            status_message, None, differences_count=0, source_count=len(sources),
            validation_passed=True, validation_checked=True)
    else:
        validation_result = 'FAIL'
        log_error("=" * 60)
        log_error("✗ VALIDATION FAILED - Upgrading clusters would be missing permissions")
        log_error("=" * 60)
        log_error(f"  Review policies at: {source_meta['url']}")
        status_message = format_failure_message(
            f"{total_missing} missing permission(s) upgrading {baseline_minor} → {target_minor} "
            f"across {roles_with_gaps} role file(s)",
            failure_errors)
        status_details = build_status_details(
            status_message, failure_errors, differences_count=total_missing,
            source_count=len(sources), sources_with_gaps=sources_with_gaps,
            validation_passed=False, validation_checked=True)

    report_data = {**base_report, 'validation_result': validation_result,
                   'summary': summary, 'sources': sources}
    write_reports(report_data, validation_result, status_details)

    if validation_result == 'FAIL':
        log_error("\n❌ FAILED - Upgrading clusters would be missing required permissions")
        sys.exit(1)
    log_success(f"\n✅ PASSED - Upgrading from {baseline_minor} has the permissions {target_minor} needs")
    sys.exit(0)


if __name__ == '__main__':
    main()
