#!/usr/bin/env python3
"""Account Role Permission Gap Analysis (CHECK #14).

Finds the AWS IAM permissions a cluster's account/operator/instance roles would be
MISSING when it upgrades to a target OpenShift version. For the upgrade-to (target)
version it compares, per role (per managed-cluster-config ``resources/sts/{minor}/``
policy file), every lower minor a cluster could be **upgrading from**: any action the
target role policy grants but a source role policy does not (wildcard-aware) is a
permission a cluster on that source version would lack at the target.

Why this exists: CI/e2e jobs always create *fresh* account roles and never validate
that a cluster upgrading from an older version has every permission the new version's
roles require, so a permission a newer version adds to a role (e.g. an ELB action on
the control-plane role) can be missing from an upgrading cluster's role
(incident ITN-2026-00340). This check surfaces that gap per role, per source version.
Pure managed-cluster-config policy comparison — no ``oc``/CredentialsRequests needed.

Standard check: exits 1 when any upgrade-from version would be missing permissions
(FAIL) or on execution error; exits 0 on PASS or SKIP (policies not scaffolded / ref
unreachable / no lower versions to compare).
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
    _granted_matchers,
    action_is_granted,
    collect_sts_minor_history,
    collect_sts_policies,
    compare_upgrade_permissions,
    extract_release_required_actions,
    supported_upgrade_source_minors,
)

CHECK_NUMBER = 14
CHECK_NAME = "Account Role Permission Gap"
REPORT_TYPE = "Account Role Permission Validation"


def main():
    parser = argparse.ArgumentParser(
        description='Find AWS account-role permissions a cluster would be missing when upgrading to a target OpenShift version.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single version (target auto-resolved; compares every lower upgrade-from minor)
  %(prog)s --version 4.22

  # Explicit target (baseline is only used to resolve the target version)
  %(prog)s --baseline 4.21 --target 4.22

  # Against a specific managed-cluster-config ref
  %(prog)s --version 4.22 --ref 28b3add9

Exit Codes:
  0 - PASS (no upgrade-from version is missing permissions) or SKIP (policies not
      scaffolded / ref unreachable / no lower versions to compare)
  1 - FAIL (an upgrade-from version would be missing required permissions) or execution error
        """,
    )
    parser.add_argument('--version', help='Single version to analyze (auto-resolves the target)')
    parser.add_argument('--baseline', help='Baseline version (requires --target; used only to resolve the target)')
    parser.add_argument('--target', help='Target version (requires --baseline)')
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
    target_minor = extract_minor_version(target)

    log_info("Starting Account Role Permission Gap Analysis (CHECK #14)")
    log_info("=========================================")
    log_info(f"Upgrade-to (target): {target}  (minor {target_minor})")
    log_info(f"managed-cluster-config ref: {ref}")
    log_info("Comparing the target role policies against every lower upgrade-from minor")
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

    if policies is None:
        skip(source_meta.get('error') or 'STS policies unavailable')
    if target_minor not in policies:
        skip(f"no STS policies for target minor {target_minor} at ref '{ref}' "
             f"(not scaffolded yet?)")

    # --- Supported upgrade-from versions (Cincinnati graph) --------------------
    log_info(f"Resolving supported versions that can upgrade to {target_minor} "
             f"(Cincinnati upgrade graph)...")
    supported_minors, upgrade_meta = supported_upgrade_source_minors(target_minor)
    base_report['upgrade_sources'] = {
        'method': upgrade_meta['method'],
        'channels': upgrade_meta['channels'],
        'supported_minors': supported_minors,
        'source_versions': upgrade_meta.get('source_versions', {}),
        'error': upgrade_meta['error'],
    }
    log_info(f"Supported upgrade-from minors ({upgrade_meta['method']}): "
             f"{', '.join(supported_minors) if supported_minors else '(none)'}")
    for m in supported_minors:
        vers = upgrade_meta.get('source_versions', {}).get(m) or []
        if vers:
            log_info(f"  {m} upgrade-from z-streams: {', '.join(vers[:5])}"
                     f"{' …' if len(vers) > 5 else ''} → {target}")

    if not supported_minors:
        skip(f"no supported versions can upgrade to {target_minor} "
             f"({upgrade_meta['error'] or 'none found'})")

    # Supported sources that lack STS policies in the repo (can't be compared).
    missing_policy_sources = [m for m in supported_minors if m not in policies]
    if missing_policy_sources:
        log_warning(f"Supported upgrade-from minor(s) without STS policies at ref "
                    f"'{ref}' (skipped): {', '.join(missing_policy_sources)}")
    base_report['upgrade_sources']['missing_policy_minors'] = missing_policy_sources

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

    # --- Cross-minor: per-role gap for each supported upgrade-from minor --------
    sources = compare_upgrade_permissions(policies, target_minor,
                                          source_minors=supported_minors,
                                          release_required=release_required)
    if not sources:
        skip(f"no supported upgrade-from minor for {target_minor} has STS policies "
             f"at ref '{ref}' to compare")

    total_missing = sum(s['missing_count'] for s in sources)
    sources_with_gaps = sum(1 for s in sources if s['missing_count'] > 0)
    release_required_total = sum(s.get('release_required_count', 0) for s in sources)
    policy_only_total = sum(s.get('policy_only_count', 0) for s in sources)

    # --- Z-stream: permissions added to the target minor over its own history --
    log_info(f"Checking z-stream history of resources/sts/{target_minor} "
             f"(permissions added mid-minor)...")
    zstream_data, zstream_meta = collect_sts_minor_history(target_minor, ref=ref)
    zstream = {'available': zstream_data is not None, 'minor': target_minor,
               'url': zstream_meta['url'], 'error': zstream_meta['error'],
               'first_commit': None, 'added_roles': {}, 'new_roles': [], 'added_count': 0}
    if zstream_data is not None:
        rr_exact, rr_globs = (_granted_matchers(release_required)
                              if release_required is not None else (None, None))

        def _annotate(action):
            if release_required is None:
                return None
            return action_is_granted(action, rr_exact, rr_globs)

        annotated = {}
        for role, actions in zstream_data['added_roles'].items():
            annotated[role] = [{'action': a, 'required_by_release': _annotate(a)} for a in actions]
        zstream.update({
            'first_commit': zstream_data['first_commit'],
            'added_roles': annotated,
            'new_roles': zstream_data['new_roles'],
            'added_count': zstream_data['added_count'],
        })
    else:
        log_warning(f"z-stream history unavailable: {zstream_meta['error']}")
    base_report['zstream'] = zstream
    zstream_added = zstream['added_count']

    grand_total = total_missing + zstream_added
    summary = {
        'source_count': len(sources),
        'sources_with_gaps': sources_with_gaps,
        'total_missing': total_missing,
        'zstream_added': zstream_added,
        'differences_count': grand_total,
        'release_required': release_required_total,
        'policy_only': policy_only_total,
        'release_check_available': release_required is not None,
    }

    failure_errors = []
    # Cross-minor findings
    for s in sources:
        if s['missing_count'] == 0:
            continue
        log_detail = (log_success if grand_total == 0 else log_error)
        log_detail(f"  Upgrading from {s['minor']} → {target_minor} "
                   f"({s['missing_count']} missing):")
        for role, entries in sorted(s['missing_roles'].items()):
            log_detail(f"    {role}:")
            for e in entries:
                req = e['required_by_release']
                tag = ('' if req is None else ' [release-declared]' if req else ' [policy-curated]')
                log_detail(f"        • {e['action']}{tag}")
                failure_errors.append(f"from {s['minor']}: {role} missing {e['action']}")
    # Z-stream findings
    if zstream_added:
        fc = zstream['first_commit'] or {}
        log_error(f"  Within {target_minor} (z-stream): {zstream_added} permission(s) added "
                  f"since {fc.get('sha', '?')} ({(fc.get('date') or '')[:10]}) — "
                  f"clusters on early {target_minor}.z would lack:")
        for role, entries in sorted(zstream['added_roles'].items()):
            log_error(f"    {role}:")
            for e in entries:
                req = e['required_by_release']
                tag = ('' if req is None else ' [release-declared]' if req else ' [policy-curated]')
                log_error(f"        • {e['action']}{tag}")
                failure_errors.append(f"z-stream {target_minor}: {role} added {e['action']}")

    if grand_total == 0:
        validation_result = 'PASS'
        log_success("=" * 60)
        log_success("✓ VALIDATION PASSED - No upgrade-from version (cross-minor or z-stream) "
                    "is missing permissions")
        log_success("=" * 60)
        status_message = "0 missing permissions (cross-minor + z-stream)"
        status_details = build_status_details(
            status_message, None, differences_count=0, source_count=len(sources),
            zstream_added=0, validation_passed=True, validation_checked=True)
    else:
        validation_result = 'FAIL'
        log_error("=" * 60)
        log_error("✗ VALIDATION FAILED - Upgrading clusters would be missing permissions")
        log_error("=" * 60)
        log_error(f"  Review policies at: {source_meta['url']}")
        status_message = format_failure_message(
            f"{grand_total} missing permission(s): {total_missing} cross-minor across "
            f"{sources_with_gaps} version(s), {zstream_added} z-stream (within {target_minor})",
            failure_errors)
        status_details = build_status_details(
            status_message, failure_errors, differences_count=grand_total,
            source_count=len(sources), sources_with_gaps=sources_with_gaps,
            zstream_added=zstream_added, validation_passed=False, validation_checked=True)

    report_data = {**base_report, 'validation_result': validation_result,
                   'summary': summary, 'sources': sources}
    write_reports(report_data, validation_result, status_details)

    if validation_result == 'FAIL':
        log_error("\n❌ FAILED - Upgrading clusters would be missing required permissions")
        sys.exit(1)
    log_success("\n✅ PASSED - All upgrade-from versions have the permissions the target needs")
    sys.exit(0)


if __name__ == '__main__':
    main()
