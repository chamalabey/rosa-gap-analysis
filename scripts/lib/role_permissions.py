#!/usr/bin/env python3
"""Shared helpers for Account Role Permission validation (Check #14).

Compares the AWS IAM actions a target OpenShift release *requires* (aggregated
from its CredentialsRequests) against the actions actually *granted* by the STS
policy files that clusters are provisioned with — the managed-cluster-config
``resources/sts/{minor}/`` policies at the git ref app-interface pins (default:
``master``).

This surfaces permissions a freshly provisioned or upgraded cluster's account
roles would be missing: e2e jobs always create *fresh* account roles from the
app-interface-pinned commit and never validate those permissions against what
the target version needs, so permission drift between a pinned (possibly stale)
policy and a new z-stream/minor never gets signalled. Comparison is done on the
union of all STS policy actions (account/operator roles collectively grant the
union), wildcard-aware, so ``ec2:*`` or ``ec2:Describe*`` correctly cover the
individual actions they expand to.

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
import urllib.request
from pathlib import Path

# Standard import pattern (lib dir is this file's own directory).
sys.path.insert(0, str(Path(__file__).parent))
from common import log_info, log_success, log_warning, log_error

MCC_REPO_URL = "https://github.com/openshift/managed-cluster-config.git"
STS_RESOURCE_PATH = "resources/sts"
MCC_TREE_BASE_URL = "https://github.com/openshift/managed-cluster-config/tree"
CINCINNATI_GRAPH_URL = "https://api.openshift.com/api/upgrades_info/graph"

_MINOR_RE = re.compile(r'^\d+\.\d+$')
_VER_MINOR_RE = re.compile(r'(\d+\.\d+)')


def _previous_minor(minor):
    """Previous OCP minor for `minor` (special-mapping aware, e.g. 5.0 -> 4.22)."""
    try:
        from openshift_releases import get_special_baseline_mapping
        special = get_special_baseline_mapping(minor)
        if special:
            return special
    except Exception:
        pass
    major, num = minor.split('.')[:2]
    num = int(num)
    return f"{major}.{num - 1}" if num > 0 else None


def _cincinnati_source_minors(channel, target_minor, arch="amd64"):
    """Source minors+versions with a DIRECT upgrade edge into `target_minor`.

    Only direct upgrade-path origins are returned — a minor/version is included
    when the graph has an edge straight from it into a target-minor version
    (e.g. 4.21.44 -> 4.22.25). Multi-hop origins reachable only via intermediate
    minors (4.20 -> 4.21 -> 4.22) are NOT included.

    Returns a dict ``{source_minor: set(source_versions)}`` (empty if no direct
    sources), or None if the channel could not be queried (so callers can
    distinguish "unavailable" from "no sources").
    """
    from collections import defaultdict

    url = f"{CINCINNATI_GRAPH_URL}?channel={channel}&arch={arch}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        log_warning(f"Cincinnati query failed for channel '{channel}': {e}")
        return None

    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    node_versions = [node.get("version", "") for node in nodes]
    node_minors = [m.group(1) if (m := _VER_MINOR_RE.match(v)) else None
                   for v in node_versions]

    sources = defaultdict(set)
    for edge in edges:
        if len(edge) < 2:
            continue
        i, j = edge[0], edge[1]
        if 0 <= i < len(node_minors) and 0 <= j < len(node_minors):
            if node_minors[j] == target_minor and node_minors[i] and node_minors[i] != target_minor:
                sources[node_minors[i]].add(node_versions[i])
    return dict(sources)


def _version_sort_key(version):
    """Numeric sort key for an x.y.z version string (prerelease sorts low)."""
    base = version.split('-', 1)[0]
    parts = base.split('.')
    nums = []
    for p in parts[:3]:
        nums.append(int(p) if p.isdigit() else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2], version)


def supported_upgrade_source_minors(target_minor):
    """Supported minors that can upgrade to `target_minor`, per the Cincinnati graph.

    Queries the target's stable/fast/candidate channels (plus eus for an even/EUS
    minor) and collects every minor with a DIRECT upgrade edge into the target
    (direct upgrade-path origins only; multi-hop origins are not included). Falls
    back to the immediately previous minor (special-mapping aware) if Cincinnati is
    unavailable.

    Returns:
        (source_minors_sorted_newest_first, meta) where meta carries method
        ('cincinnati' | 'fallback-previous-minor'), channels, any error, and
        ``source_versions`` ({minor: [z-stream versions newest first]}) for
        z-stream-granular labeling.
    """
    channels = [f"stable-{target_minor}", f"fast-{target_minor}", f"candidate-{target_minor}"]
    try:
        if int(target_minor.split('.')[1]) % 2 == 0:
            channels.append(f"eus-{target_minor}")
    except (ValueError, IndexError):
        pass

    meta = {'method': 'cincinnati', 'channels': channels, 'error': None, 'source_versions': {}}
    merged = {}
    any_ok = False
    for channel in channels:
        result = _cincinnati_source_minors(channel, target_minor)
        if result is None:
            continue
        any_ok = True
        for minor, versions in result.items():
            if minor_lt(minor, target_minor):
                merged.setdefault(minor, set()).update(versions)

    if any_ok and merged:
        minors = sorted(merged, key=minor_sort_key, reverse=True)
        meta['source_versions'] = {
            m: sorted(merged[m], key=_version_sort_key, reverse=True) for m in minors}
        return (minors, meta)

    # Fallback: previous minor only (Cincinnati unavailable or returned nothing).
    meta['method'] = 'fallback-previous-minor'
    if not any_ok:
        meta['error'] = 'Cincinnati unavailable for all channels'
    prev = _previous_minor(target_minor)
    return ([prev] if prev else [], meta)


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


def _policy_actions_from_text(text):
    """Allow actions from a policy JSON string (empty set on parse error)."""
    try:
        return _statement_allow_actions(json.loads(text))
    except Exception:
        return set()


def collect_sts_minor_history(minor, ref="master"):
    """Permissions added to resources/sts/{minor} since it was introduced (z-stream drift).

    Clones managed-cluster-config *with history* (sparse to resources/sts/{minor}),
    finds the first commit that introduced that directory, and for each role policy
    file compares the actions at `ref` against the actions at that first commit.
    Actions present now but absent at the first commit (wildcard-aware) are
    permissions z-streams added over the minor's life — which a cluster provisioned
    on the minor's earliest z-stream (and not refreshed) would be missing.

    Returns (data, meta):
        data = {'added_roles': {file: [actions]}, 'new_roles': [file],
                'first_commit': {'sha','date','subject'}, 'added_count': int}
               or None on failure / no history.
        meta = {'ref','minor','path','url','error'}.
    """
    meta = {
        'ref': ref,
        'minor': minor,
        'path': f"{STS_RESOURCE_PATH}/{minor}",
        'url': f"{MCC_TREE_BASE_URL}/{ref}/{STS_RESOURCE_PATH}/{minor}",
        'error': None,
    }
    rel_path = f"{STS_RESOURCE_PATH}/{minor}"
    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix='mcc-hist-')
        # Full history (no --depth), blobless + sparse to keep it light.
        clone = subprocess.run(
            ['git', 'clone', '--filter=blob:none', '--sparse', MCC_REPO_URL, temp_dir],
            capture_output=True, text=True, check=False)
        if clone.returncode != 0:
            meta['error'] = f"git clone failed: {clone.stderr.strip()[:200]}"
            return (None, meta)
        if ref != "master":
            checkout = subprocess.run(['git', '-C', temp_dir, 'checkout', ref],
                                      capture_output=True, text=True, check=False)
            if checkout.returncode != 0:
                meta['error'] = f"git checkout {ref} failed: {checkout.stderr.strip()[:200]}"
                return (None, meta)
        sparse = subprocess.run(['git', '-C', temp_dir, 'sparse-checkout', 'set', rel_path],
                                capture_output=True, text=True, check=False)
        if sparse.returncode != 0:
            meta['error'] = f"sparse-checkout failed: {sparse.stderr.strip()[:200]}"
            return (None, meta)

        version_dir = os.path.join(temp_dir, rel_path)
        if not os.path.isdir(version_dir):
            meta['error'] = f"{rel_path} not found at ref '{ref}'"
            return (None, meta)

        # Earliest commit that touched the minor directory (its GA/initial policy).
        log = subprocess.run(
            ['git', '-C', temp_dir, 'log', '--reverse', '--format=%H%x09%cI%x09%s',
             '--', rel_path],
            capture_output=True, text=True, check=False)
        lines = [ln for ln in log.stdout.splitlines() if ln.strip()]
        if log.returncode != 0 or not lines:
            meta['error'] = f"no git history for {rel_path}"
            return (None, meta)
        first_sha, first_date, first_subject = (lines[0].split('\t', 2) + ['', ''])[:3]
        first_commit = {'sha': first_sha[:12], 'date': first_date, 'subject': first_subject}

        current_files = [f for f in os.listdir(version_dir) if f.endswith('.json')]
        added_roles = {}
        new_roles = []
        for name in sorted(current_files):
            with open(os.path.join(version_dir, name)) as f:
                current_actions = _policy_actions_from_text(f.read())
            show = subprocess.run(
                ['git', '-C', temp_dir, 'show', f'{first_sha}:{rel_path}/{name}'],
                capture_output=True, text=True, check=False)
            if show.returncode != 0:
                # File did not exist at the first commit → role added mid-minor.
                new_roles.append(name)
                continue
            initial_actions = _policy_actions_from_text(show.stdout)
            added = find_missing_actions(current_actions, initial_actions)
            if added:
                added_roles[name] = added

        data = {
            'added_roles': added_roles,
            'new_roles': new_roles,
            'first_commit': first_commit,
            'added_count': sum(len(v) for v in added_roles.values()),
        }
        log_success(f"z-stream history for {minor}: {data['added_count']} action(s) added "
                    f"since {first_commit['sha']} ({first_date[:10]})")
        return (data, meta)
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
        source_minors: explicit supported upgrade-from minors to compare (e.g. from
            the Cincinnati graph). When None, every lower minor present in
            `policies` is used.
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


def fetch_deployed_sts_actions(minor_version, ref="master"):
    """Return (actions_set, meta) for STS policies deployed to `minor_version` clusters.

    Sparse-checks out managed-cluster-config at `ref` and aggregates every IAM
    ``Allow`` Action across ``resources/sts/{minor_version}/*.json`` — the union
    of permissions a freshly provisioned cluster's account/operator roles receive
    at that pin. `ref` may be a branch, tag, or commit SHA.

    Returns:
        (actions_set, meta) where actions_set is None when the directory is
        absent or unreachable (caller should SKIP). `meta` always carries
        ref/path/url/file_count and any error string.
    """
    meta = {
        'ref': ref,
        'path': f"{STS_RESOURCE_PATH}/{minor_version}",
        'url': f"{MCC_TREE_BASE_URL}/{ref}/{STS_RESOURCE_PATH}/{minor_version}",
        'file_count': 0,
        'error': None,
    }

    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix='mcc-roles-')

        # Fast path: shallow clone of a branch/tag ref.
        clone = subprocess.run(
            ['git', 'clone', '--filter=blob:none', '--sparse', '--depth', '1',
             '--branch', ref, MCC_REPO_URL, temp_dir],
            capture_output=True, text=True, check=False)

        if clone.returncode != 0:
            # `--branch` does not accept commit SHAs; fall back to a sparse clone
            # of the default branch, then checkout the requested ref (SHA/branch).
            shutil.rmtree(temp_dir, ignore_errors=True)
            temp_dir = tempfile.mkdtemp(prefix='mcc-roles-')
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

        version_dir = os.path.join(temp_dir, STS_RESOURCE_PATH, minor_version)
        if not os.path.isdir(version_dir):
            meta['error'] = f"directory not found at ref '{ref}': {STS_RESOURCE_PATH}/{minor_version}"
            return (None, meta)

        actions = set()
        json_files = [f for f in os.listdir(version_dir) if f.endswith('.json')]
        for name in json_files:
            try:
                with open(os.path.join(version_dir, name)) as f:
                    policy = json.load(f)
            except Exception as e:
                log_warning(f"Failed to parse policy {name}: {e}")
                continue
            if not isinstance(policy, dict):
                continue
            for stmt in policy.get('Statement', []):
                if not isinstance(stmt, dict):
                    continue
                # Only Allow statements grant permissions.
                effect = stmt.get('Effect') or stmt.get('effect') or 'Allow'
                if str(effect).lower() != 'allow':
                    continue
                acts = stmt.get('Action') or stmt.get('action', [])
                if isinstance(acts, str):
                    acts = [acts]
                actions.update(a for a in acts if a)

        meta['file_count'] = len(json_files)
        if not json_files:
            meta['error'] = f"no policy JSON files at ref '{ref}': {STS_RESOURCE_PATH}/{minor_version}"
            return (None, meta)

        log_success(f"Collected {len(actions)} granted action(s) from {len(json_files)} policy file(s) "
                    f"(ref={ref})")
        return (actions, meta)
    except Exception as e:
        meta['error'] = f"unexpected error: {e}"
        return (None, meta)
    finally:
        if temp_dir:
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
