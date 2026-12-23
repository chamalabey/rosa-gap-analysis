#!/usr/bin/env python3
"""Shared helpers for Account Role Permission validation (Check #15).

Compares the managed-cluster-config STS role policies of two OpenShift minors —
the baseline (upgrade-from) and the target (upgrade-to) — file by file, at a git
ref (default ``master``). For each role policy file shared by both minors, any
AWS IAM action the target policy grants but the baseline policy does not
(wildcard-aware, case-insensitive) is a permission a cluster upgrading from the
baseline would be missing. Role files new in the target are reported separately
as new roles, not as missing permissions.

Why this exists: CI/e2e jobs always create *fresh* account roles from the
app-interface-pinned commit and never validate that a cluster upgrading from the
baseline minor has every permission the target minor's roles require, so a
permission the target adds to a role (e.g. an ELB action on the control-plane
role) can be missing from an upgrading cluster's role (incident ITN-2026-00340).
Comparison is **per role policy file** — the incident action is already on the
support/installer policies at the baseline and missing only on the control-plane
file, which a union-of-all-actions comparison would hide.

Each missing action is annotated release-declared (declared in the target
release's CredentialsRequests) or policy-curated (installer/control-plane
instance-role permission not expressed as a CredentialsRequest — still required);
the annotation never drops a missing action.

No ``main()`` — imported by scripts/gap-account-roles.py.
"""

import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Standard import pattern (lib dir is this file's own directory).
sys.path.insert(0, str(Path(__file__).parent))
from common import log_info, log_success, log_warning, log_error

MCC_REPO_URL = "https://github.com/openshift/managed-cluster-config.git"
STS_RESOURCE_PATH = "resources/sts"
MCC_TREE_BASE_URL = "https://github.com/openshift/managed-cluster-config/tree"

_MINOR_RE = re.compile(r'^\d+\.\d+$')


def minor_sort_key(minor):
    """Sort key for an X.Y minor string (numeric major then minor)."""
    major, minor_num = minor.split('.')[:2]
    return (int(major), int(minor_num))


def minor_lt(a, b):
    """True if minor `a` is strictly lower than minor `b` (e.g. 4.16 < 4.22, 4.23 < 5.0)."""
    return minor_sort_key(a) < minor_sort_key(b)


def _statement_allow_actions(policy):
    """Aggregate all `Allow` actions from an IAM policy dict."""
    actions = set()
    if not isinstance(policy, dict):
        return actions
    for stmt in policy.get('Statement', []):
        if not isinstance(stmt, dict):
            continue
        effect = stmt.get('Effect') or stmt.get('effect') or 'Allow'
        if str(effect).lower() != 'allow':
            continue
        acts = stmt.get('Action') or stmt.get('action', [])
        if isinstance(acts, str):
            acts = [acts]
        actions.update(a for a in acts if a)
    return actions


def collect_sts_policies(ref="master"):
    """Return (policies, meta) for every STS policy minor in managed-cluster-config.

    Sparse-checks out ``resources/sts`` once at `ref` and reads every
    ``resources/sts/{minor}/*.json`` policy. This is the per-role, per-minor
    source of truth for the upgrade permission-gap comparison.

    Returns:
        (policies, meta) where
          policies = {minor: {filename: set(allow_actions)}}  (None on failure)
          meta carries ref/path/url/minor_count/error.
    """
    meta = {
        'ref': ref,
        'path': STS_RESOURCE_PATH,
        'url': f"{MCC_TREE_BASE_URL}/{ref}/{STS_RESOURCE_PATH}",
        'minor_count': 0,
        'error': None,
    }

    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix='mcc-sts-')
        clone = subprocess.run(
            ['git', 'clone', '--filter=blob:none', '--sparse', '--depth', '1',
             '--branch', ref, MCC_REPO_URL, temp_dir],
            capture_output=True, text=True, check=False)
        if clone.returncode != 0:
            # `--branch` rejects commit SHAs; fall back to sparse clone + checkout.
            shutil.rmtree(temp_dir, ignore_errors=True)
            temp_dir = tempfile.mkdtemp(prefix='mcc-sts-')
            clone = subprocess.run(
                ['git', 'clone', '--filter=blob:none', '--sparse', MCC_REPO_URL, temp_dir],
                capture_output=True, text=True, check=False)
            if clone.returncode != 0:
                meta['error'] = f"git clone failed: {clone.stderr.strip()[:200]}"
                return (None, meta)
            checkout = subprocess.run(
                ['git', '-C', temp_dir, 'checkout', ref],
                capture_output=True, text=True, check=False)
            if checkout.returncode != 0:
                meta['error'] = f"git checkout {ref} failed: {checkout.stderr.strip()[:200]}"
                return (None, meta)

        sparse = subprocess.run(
            ['git', '-C', temp_dir, 'sparse-checkout', 'set', STS_RESOURCE_PATH],
            capture_output=True, text=True, check=False)
        if sparse.returncode != 0:
            meta['error'] = f"sparse-checkout failed: {sparse.stderr.strip()[:200]}"
            return (None, meta)

        root = os.path.join(temp_dir, STS_RESOURCE_PATH)
        if not os.path.isdir(root):
            meta['error'] = f"{STS_RESOURCE_PATH} not found at ref '{ref}'"
            return (None, meta)

        policies = {}
        for minor in os.listdir(root):
            minor_dir = os.path.join(root, minor)
            if not os.path.isdir(minor_dir) or not _MINOR_RE.match(minor):
                continue
            files = {}
            for name in os.listdir(minor_dir):
                if not name.endswith('.json'):
                    continue
                try:
                    with open(os.path.join(minor_dir, name)) as f:
                        policy = json.load(f)
                except Exception as e:
                    log_warning(f"Failed to parse {minor}/{name}: {e}")
                    continue
                files[name] = _statement_allow_actions(policy)
            if files:
                policies[minor] = files

        meta['minor_count'] = len(policies)
        if not policies:
            meta['error'] = f"no STS policy minors at ref '{ref}'"
            return (None, meta)

        log_success(f"Collected STS policies for {len(policies)} minor(s) (ref={ref})")
        return (policies, meta)
    except Exception as e:
        meta['error'] = f"unexpected error: {e}"
        return (None, meta)
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


def compare_upgrade_permissions(policies, target_minor, source_minors=None,
                                release_required=None):
    """Per-role permission gap for each version that can upgrade to `target_minor`.

    For every source minor, compare each shared role policy file: actions the
    target role policy grants but the source role policy does not (wildcard-aware)
    are the permissions a cluster upgrading from that source would be missing. Role
    files new in the target (absent from the source) are reported separately as new
    roles, not as missing permissions on an existing role.

    Each missing action is annotated with ``required_by_release`` when
    `release_required` is provided: True if the target release's CredentialsRequests
    declare it (release-declared), False if not (policy-curated — e.g. installer or
    control-plane instance-role permissions that are required but not expressed as a
    CredentialsRequest), or None when no release data was supplied. Annotation never
    drops a missing action — a policy-curated permission is still required by the
    target role.

    Args:
        policies: {minor: {filename: set(actions)}} from collect_sts_policies().
        target_minor: the upgrade-to minor.
        source_minors: explicit upgrade-from minors to compare (e.g. just the
            baseline minor). When None, every lower minor present in `policies`
            is used.
        release_required: optional set of actions the target release's
            CredentialsRequests declare, used only to annotate each missing action.

    Returns a list (newest source first) of:
        {minor, missing_roles: {file: [{action, required_by_release}]},
         new_roles: [file], missing_count, release_required_count, policy_only_count}
    """
    target_files = policies.get(target_minor, {})
    if source_minors is None:
        candidate_sources = [m for m in policies if minor_lt(m, target_minor)]
    else:
        # Only compare supported sources that actually have policies in the repo.
        candidate_sources = [m for m in source_minors
                             if m in policies and minor_lt(m, target_minor)]
    ordered_sources = sorted(candidate_sources, key=minor_sort_key, reverse=True)

    rr_exact, rr_globs = (_granted_matchers(release_required)
                          if release_required is not None else (None, None))

    def annotate(action):
        if release_required is None:
            return None
        return action_is_granted(action, rr_exact, rr_globs)

    results = []
    for src in ordered_sources:
        src_files = policies[src]
        missing_roles = {}
        new_roles = []
        rr_count = 0
        po_count = 0
        for filename, target_actions in target_files.items():
            if filename in src_files:
                missing = find_missing_actions(target_actions, src_files[filename])
                if missing:
                    entries = []
                    for action in missing:
                        required = annotate(action)
                        entries.append({'action': action, 'required_by_release': required})
                        if required is True:
                            rr_count += 1
                        elif required is False:
                            po_count += 1
                    missing_roles[filename] = entries
            else:
                new_roles.append(filename)
        results.append({
            'minor': src,
            'missing_roles': missing_roles,
            'new_roles': sorted(new_roles),
            'missing_count': sum(len(v) for v in missing_roles.values()),
            'release_required_count': rr_count,
            'policy_only_count': po_count,
        })
    return results


def _release_image_for_version(version):
    """Map a version/pullspec to a release image for `oc adm release extract`."""
    # If version is just a minor (e.g. "4.21"), target the .0 z-stream.
    if version.count('.') == 1 and version.replace('.', '').isdigit():
        version = f"{version}.0"
    if version.replace('.', '').replace('-', '').isdigit() or '-rc' in version or '-ec' in version:
        return f"quay.io/openshift-release-dev/ocp-release:{version}-x86_64"
    # Already a full pullspec (nightly/CI).
    return version


def extract_release_required_actions(version, cloud="aws"):
    """Return the set of IAM actions a release's CredentialsRequests require.

    Runs ``oc adm release extract --credentials-requests`` and aggregates every
    ``spec.providerSpec.statementEntries[].action`` across all CredentialsRequest
    manifests. Retries transient registry failures.

    Returns:
        set[str] of required actions, or None if extraction failed.
    """
    try:
        import yaml
    except ImportError:
        log_error("PyYAML not installed. Please install: pip3 install PyYAML")
        return None

    release_image = _release_image_for_version(version)
    log_info(f"Extracting required permissions from {release_image} (cloud={cloud})")

    temp_dir = tempfile.mkdtemp(prefix='ocp-crs-roles-')
    backoff_delays = [15, 30, 60]
    max_attempts = 3
    try:
        extracted = False
        for attempt in range(1, max_attempts + 1):
            cmd = [
                'oc', 'adm', 'release', 'extract', release_image,
                '--credentials-requests', f'--cloud={cloud}', f'--to={temp_dir}',
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if result.returncode == 0:
                extracted = True
                break
            if attempt < max_attempts:
                delay = backoff_delays[attempt - 1]
                log_warning(f"Attempt {attempt}/{max_attempts} to extract credential "
                            f"requests for {version} failed; retrying in {delay}s...")
                shutil.rmtree(temp_dir, ignore_errors=True)
                os.makedirs(temp_dir, exist_ok=True)
                time.sleep(delay)
            else:
                log_error(f"Failed to extract credential requests for {version} "
                          f"after {max_attempts} attempts")

        if not extracted:
            return None

        actions = set()
        yaml_files = glob.glob(os.path.join(temp_dir, '*.yaml'))
        for yaml_file in yaml_files:
            try:
                with open(yaml_file) as f:
                    cr = yaml.safe_load(f)
            except Exception as e:
                log_warning(f"Failed to parse {os.path.basename(yaml_file)}: {e}")
                continue
            entries = (cr or {}).get('spec', {}).get('providerSpec', {}).get('statementEntries', [])
            for entry in entries:
                acts = entry.get('action') or entry.get('Action', [])
                if isinstance(acts, str):
                    acts = [acts]
                actions.update(a for a in acts if a)
        log_success(f"Collected {len(actions)} required action(s) from {len(yaml_files)} CredentialsRequest file(s)")
        return actions
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _granted_matchers(granted):
    """Precompute (exact_lower_set, glob_patterns_lower) for a granted action set."""
    exact = set()
    globs = []
    for g in granted:
        gl = g.lower()
        exact.add(gl)
        if '*' in gl or '?' in gl:
            globs.append(gl)
    return exact, globs


def action_is_granted(action, granted_exact, granted_globs):
    """True if `action` is granted (exact or wildcard match), case-insensitively.

    IAM actions are case-insensitive and policies may use ``*``/``?`` globs
    (e.g. ``ec2:*``, ``ec2:Describe*``). An exact match or any glob pattern that
    matches the action counts as granted.
    """
    al = action.lower()
    if al in granted_exact:
        return True
    return any(fnmatch.fnmatchcase(al, pattern) for pattern in granted_globs)


def find_missing_actions(required, granted):
    """Return sorted list of required actions NOT granted (wildcard-aware)."""
    granted_exact, granted_globs = _granted_matchers(granted)
    missing = [a for a in required if not action_is_granted(a, granted_exact, granted_globs)]
    return sorted(missing)
