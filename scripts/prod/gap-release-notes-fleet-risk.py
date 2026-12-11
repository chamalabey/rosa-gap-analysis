#!/usr/bin/env python3
"""Release Notes Fleet Risk Analysis - deterministic (non-AI) fleet risk detection

Scans OCP release notes for known ROSA/OSD fleet-risk patterns, addressing the
gap exposed by incident itn-2026-00265 (default CRs, version-skew enforcement,
signature requirements, upgrade blockers, admin-ack gates).

How it works (no AI / LLM):
    - Fetches the official release notes from docs.redhat.com (public).
    - Regex-matches a curated catalog of known fleet-risk rules
      (scripts/prod/release-notes-risk-rules.yaml) against the page text.
    - Overlays the live ROSA/OSD fleet (OCM) so each finding is mapped to the
      versions/topologies still running.

Scope / limitation:
    The catalog catches KNOWN risk classes deterministically and reproducibly,
    with zero false CI failures. It does NOT "comprehend" novel release-note
    prose the way an LLM would -- absence of findings means "no catalogued risk
    matched", not "no risk". Teach the scanner a new class by adding a rule to
    the YAML catalog; no code change is needed.

Prerequisites:
    # Install Python dependencies
    pip install -r requirements.txt

    # (Optional) Log in to OCM for the live fleet overlay
    ocm login --use-auth-code

Usage:
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0 --allow-static-fleet

Exit codes:
    0 - Always (informational only, never fails CI)

Related:
    - Ticket: ROSAENG-66061
    - Incident: itn-2026-00265
"""

import argparse
import bisect
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

# Standard gap analysis imports
sys.path.insert(0, str(Path(__file__).parent.parent / 'lib'))
from common import log_info, log_success, log_error, log_warning
from openshift_releases import extract_minor_version
from reporters import generate_html_report, generate_json_report

DOCS_HOST = 'docs.redhat.com'
DOCS_URL_PREFIX = f'https://{DOCS_HOST}/'
ALLOWED_SEVERITIES = ('high', 'medium', 'low')
SEVERITY_RANK = {'high': 0, 'medium': 1, 'low': 2}

# Default risk-rule catalog lives next to this script.
DEFAULT_RULES_FILE = Path(__file__).parent / 'release-notes-risk-rules.yaml'

# Numbered Red Hat release-note headings, e.g. "1.3.14. Nodes".
HEADING_RE = re.compile(r'^\d+(?:\.\d+){1,5}\.?\s+\S')

# Sections that describe resolved problems, not forward risks. Matches under
# these headings are skipped so a "Before this update ... was fixed" entry is not
# reported as a live fleet risk.
EXCLUDED_SECTION_RE = re.compile(r'fixed issues|bug fixes', re.IGNORECASE)


def version_sort_key(version):
    """Sort X.Y version strings numerically (so 4.5 < 4.22, not the reverse)."""
    try:
        return tuple(int(part) for part in version.split('.'))
    except (ValueError, AttributeError):
        return (float('inf'),)


def zero_metadata():
    """Return an all-zero findings metadata block."""
    return {
        'total_findings': 0,
        'high_severity': 0,
        'medium_severity': 0,
        'low_severity': 0,
    }


def count_metadata(findings_list):
    """Recount findings metadata from the finding list (single source of truth)."""
    return {
        'total_findings': len(findings_list),
        'high_severity': sum(1 for f in findings_list if f.get('severity') == 'high'),
        'medium_severity': sum(1 for f in findings_list if f.get('severity') == 'medium'),
        'low_severity': sum(1 for f in findings_list if f.get('severity') == 'low'),
    }


def canonical_release_notes_url(version):
    """Canonical docs.redhat.com release-notes URL for a given version."""
    minor = extract_minor_version(version)
    return (f"https://{DOCS_HOST}/en/documentation/openshift_container_platform/"
            f"{minor}/html-single/release_notes/index")


def fetch_release_notes_https(version):
    """Fetch OCP release notes directly from docs.redhat.com (public).

    Args:
        version: OCP version (e.g., '5.0', '4.22')

    Returns:
        tuple: (text, heading_set)
            text: Release notes text content (newline-separated)
            heading_set: set of heading strings found on the page (for section
                         attribution during scanning)

    Raises:
        RuntimeError: If the page cannot be fetched, is served from another host,
                      is too small, or does not look like release notes.
    """
    url = canonical_release_notes_url(version)
    log_info(f"Fetching release notes from {url}")

    try:
        from bs4 import BeautifulSoup
    except ImportError as e:
        raise RuntimeError(
            "beautifulsoup4 not installed. Run: pip install -r requirements.txt"
        ) from e

    try:
        # -f: fail (non-zero exit) on HTTP errors like 403/404 instead of
        #     returning the error page as "content".
        # --write-out appends the final effective URL after the body so we can
        #     confirm -L did not redirect us off docs.redhat.com.
        result = subprocess.run(
            ['curl', '-fsSL', '--max-redirs', '5',
             '--write-out', '\n%{url_effective}', url],
            capture_output=True,
            text=True,
            timeout=60,
            check=True
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"curl failed to fetch {url} (HTTP error or network failure): {e}"
        ) from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("curl timed out after 60 seconds") from e
    except FileNotFoundError as e:
        raise RuntimeError("curl command not found - install curl") from e

    # stdout is "<body>\n<effective_url>"; the last newline is the one we added.
    html_content, _, effective_url = result.stdout.rpartition('\n')
    effective_url = effective_url.strip()

    final_host = urlparse(effective_url).hostname or ''
    if final_host != DOCS_HOST:
        raise RuntimeError(
            f"Release notes redirected off {DOCS_HOST} (final host: {final_host or 'unknown'})"
        )

    if not html_content or len(html_content) < 1000:
        raise RuntimeError(f"Insufficient content fetched ({len(html_content)} bytes)")

    # Parse HTML and extract text
    soup = BeautifulSoup(html_content, 'html.parser')

    # Remove script/style elements
    for tag in soup(["script", "style"]):
        tag.decompose()

    # Collect headings for section attribution before flattening.
    heading_set = {
        h.get_text(' ', strip=True)
        for h in soup.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
        if h.get_text(strip=True)
    }

    # Get text content
    text = soup.get_text(separator='\n', strip=True)

    # Require a release-notes marker so a generic error/landing page is rejected.
    if 'release notes' not in text.lower():
        raise RuntimeError(
            "Fetched page does not look like OCP release notes (marker not found)"
        )

    log_success(f"Fetched {len(text)} characters of release notes")
    return text, heading_set


def get_eol_versions():
    """Fetch EOL versions from the authoritative clusterimagesets config.

    Returns:
        tuple: (eol_versions, known)
            eol_versions: sorted list of versions past EOL as of today (may be empty)
            known: True if the EOL data was fetched successfully, False if the
                   source was unavailable (EOL status is then unknown, not empty).
    """
    url = "https://gitlab.cee.redhat.com/service/clusterimagesets/-/raw/master/config/prod.yaml"

    try:
        import requests
        import yaml
    except ImportError as e:
        log_warning(f"EOL dependencies missing ({e}); EOL status unknown")
        return [], False

    try:
        log_info("Fetching EOL versions from clusterimagesets config...")
        response = requests.get(url, timeout=10)
        response.raise_for_status()

        config = yaml.safe_load(response.text) or {}
        eol_dates = config.get('osd_eol_dates', {}) or {}

        today = datetime.now().date()
        eol_versions = []

        for version, eol_date_str in eol_dates.items():
            try:
                eol_date = datetime.strptime(str(eol_date_str), '%Y-%m-%d').date()
            except (ValueError, TypeError):
                log_warning(f"Skipping unparseable EOL date for {version}: {eol_date_str!r}")
                continue
            if eol_date < today:
                eol_versions.append(version)

        log_success(f"Found {len(eol_versions)} EOL versions from clusterimagesets")
        return sorted(eol_versions, key=version_sort_key), True

    except Exception as e:
        log_warning(f"Failed to fetch EOL versions from clusterimagesets: {e}")
        log_warning("EOL status unknown (clusterimagesets unavailable off-VPN/CI)")
        return [], False


def get_ocm_api_url():
    """Resolve the configured OCM API URL (so stage is not mistaken for prod)."""
    try:
        result = subprocess.run(
            ['ocm', 'config', 'get', 'url'],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return 'unknown'


def get_fleet_inventory():
    """Get ROSA/OSD fleet versions and counts via the OCM clusters API (JSON).

    Pages through /api/clusters_mgmt/v1/clusters (same pattern as
    gap-versions-channels.py) until the full result set is read, buckets each
    cluster by topology from structured fields, and records per-minor and
    per-topology counts plus the OCM API URL.

    Returns:
        dict: Fleet inventory, or None if the live inventory is unavailable
              (caller decides whether to fall back to a static estimate).
    """
    log_info("Fetching managed cluster fleet inventory via OCM API...")
    api_url = get_ocm_api_url()

    search = "managed = 'true' and state = 'ready'"
    fields = ("openshift_version,version.raw_id,version.id,product.id,"
              "hypershift.enabled,cloud_provider.id")
    size = 1000
    page = 1
    total = None
    items = []

    try:
        while True:
            result = subprocess.run(
                ['ocm', 'get', '/api/clusters_mgmt/v1/clusters',
                 '--parameter', f'search={search}',
                 '--parameter', f'size={size}',
                 '--parameter', f'page={page}',
                 '--parameter', f'fields={fields}'],
                capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=120
            )
            if result.returncode != 0:
                err = result.stderr.strip() or f"exit code {result.returncode}"
                log_warning(f"OCM API query failed (page {page}): {err}")
                return None

            data = json.loads(result.stdout)
            page_items = data.get('items', []) or []
            total = data.get('total', total)
            items.extend(page_items)

            # Advance using the actual rows fetched, not the requested size: the
            # server may cap the page below `size`, and counting accumulated rows
            # avoids stopping early and silently dropping clusters.
            if not page_items:
                break
            if total is not None and len(items) >= total:
                break
            page += 1
            if page > 50:  # safety cap (~50k clusters at size=1000)
                log_warning("OCM API paging exceeded safety cap; using partial data")
                break

    except FileNotFoundError:
        log_warning("OCM CLI not found in PATH")
        return None
    except subprocess.TimeoutExpired:
        log_warning("OCM API query timed out")
        return None
    except json.JSONDecodeError as e:
        log_warning(f"OCM API returned invalid JSON: {e}")
        return None
    except Exception as e:
        log_warning(f"OCM API unavailable: {e}")
        return None

    if not items:
        log_warning("OCM API returned no ready managed clusters - check 'ocm login'")
        return None

    by_topology = {'HCP': set(), 'Classic': set(), 'OSD GCP': set(), 'OSD AWS': set()}
    counts_by_topology = {k: 0 for k in by_topology}
    counts_by_minor = {}
    versions = set()
    counted = 0

    for cluster in items:
        product = ((cluster.get('product') or {}).get('id') or '').lower()
        # Only ROSA/OSD belong in these totals; skip ARO and other managed products.
        if product not in ('rosa', 'osd'):
            continue

        version_obj = cluster.get('version') or {}
        raw_version = (cluster.get('openshift_version')
                       or version_obj.get('raw_id')
                       or version_obj.get('id') or '')
        minor_match = re.search(r'(\d+\.\d+)', raw_version)
        if not minor_match:
            continue
        minor = minor_match.group(1)

        is_hcp = bool((cluster.get('hypershift') or {}).get('enabled'))
        cloud = ((cluster.get('cloud_provider') or {}).get('id') or '').lower()

        if product == 'rosa':
            topology = 'HCP' if is_hcp else 'Classic'
        else:  # osd
            topology = 'OSD GCP' if cloud == 'gcp' else 'OSD AWS'

        by_topology[topology].add(minor)
        counts_by_topology[topology] += 1
        counts_by_minor[minor] = counts_by_minor.get(minor, 0) + 1
        versions.add(minor)
        counted += 1

    if counted == 0:
        log_warning("OCM API returned clusters but none were ROSA/OSD")
        return None

    eol_versions, eol_known = get_eol_versions()

    log_success(
        f"OCM API: {counted} ROSA/OSD clusters across {len(versions)} minor versions"
    )
    return {
        'versions': sorted(versions, key=version_sort_key),
        'by_topology': {
            k: sorted(v, key=version_sort_key) for k, v in by_topology.items()
        },
        'counts_by_topology': counts_by_topology,
        'counts_by_minor': counts_by_minor,
        'eol_versions': eol_versions,
        'eol_known': eol_known,
        'topologies': [k for k, v in by_topology.items() if v],
        'cluster_count': counted,
        'total_reported': total if total is not None else counted,
        'api_url': api_url,
        'source': 'ocm_api',
    }


def get_static_fleet_inventory():
    """Static fallback fleet estimate (only used with --allow-static-fleet).

    Returns a conservative estimate based on known supported versions.
    Update this list as versions reach EOL or new versions GA.
    """
    eol_versions, eol_known = get_eol_versions()
    return {
        'versions': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22', '5.0'],
        'by_topology': {
            'HCP': ['4.17', '4.18', '4.19', '4.20', '4.21', '4.22', '5.0'],
            'Classic': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22', '5.0'],
            'OSD GCP': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22'],
            'OSD AWS': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22']
        },
        'counts_by_topology': {},
        'counts_by_minor': {},
        'eol_versions': eol_versions,
        'eol_known': eol_known,
        'topologies': ['HCP', 'Classic', 'OSD GCP', 'OSD AWS'],
        'cluster_count': 'unknown',
        'api_url': 'n/a (static)',
        'source': 'static_fallback',
        'note': ('Static inventory - may not reflect the current fleet. '
                 'Enabled via --allow-static-fleet because the OCM API was unavailable.')
    }


def unavailable_fleet_inventory():
    """Minimal fleet dict used when the live inventory is unavailable.

    The deterministic scan still runs (it does not depend on fleet data); the
    overlay just has no versions/topologies to map findings onto.
    """
    return {
        'versions': [], 'by_topology': {}, 'eol_versions': [], 'eol_known': False,
        'topologies': [], 'cluster_count': 'unknown',
        'source': 'inventory-unavailable', 'api_url': get_ocm_api_url(),
        'note': ('Live fleet inventory unavailable (OCM). Findings are not mapped '
                 'to fleet versions/topologies. Run "ocm login" or pass '
                 '--allow-static-fleet for a static estimate.')
    }


def load_risk_rules(rules_file):
    """Load and compile the deterministic risk-rule catalog.

    Returns:
        list of (rule_dict, [compiled_regex, ...]) tuples.

    Raises:
        RuntimeError: if the catalog is missing, invalid YAML, has a bad regex,
                      or contains no usable rules.
    """
    try:
        import yaml
    except ImportError as e:
        raise RuntimeError(
            "PyYAML not installed. Run: pip install -r requirements.txt"
        ) from e

    try:
        with open(rules_file, encoding='utf-8') as fh:
            data = yaml.safe_load(fh) or {}
    except FileNotFoundError as e:
        raise RuntimeError(f"Risk rule catalog not found: {rules_file}") from e
    except yaml.YAMLError as e:
        raise RuntimeError(f"Risk rule catalog is not valid YAML: {e}") from e

    compiled = []
    for rule in (data.get('rules') or []):
        if not isinstance(rule, dict):
            continue
        patterns = rule.get('patterns') or []
        try:
            regexes = [re.compile(p, re.IGNORECASE) for p in patterns]
        except re.error as e:
            raise RuntimeError(
                f"Rule {rule.get('id')!r} has an invalid regex: {e}"
            ) from e
        if not regexes:
            continue
        compiled.append((rule, regexes))

    if not compiled:
        raise RuntimeError(f"Risk rule catalog has no usable rules: {rules_file}")

    log_success(f"Loaded {len(compiled)} risk rules from {rules_file}")
    return compiled


def _build_line_index(text, heading_set):
    """Build (start_offset, is_heading, line_text) tuples for section lookup."""
    spans = []
    pos = 0
    for line in text.split('\n'):
        stripped = line.strip()
        is_heading = bool(stripped) and (
            stripped in heading_set or HEADING_RE.match(stripped) is not None
        )
        spans.append((pos, is_heading, stripped))
        pos += len(line) + 1  # +1 for the stripped '\n'
    return spans


def _nearest_heading(spans, starts, offset):
    """Return the nearest heading at or before `offset` (else 'Release notes')."""
    idx = bisect.bisect_right(starts, offset) - 1
    for j in range(min(idx, len(spans) - 1), -1, -1):
        if spans[j][1]:
            return spans[j][2].replace('\xa0', ' ')
    return 'Release notes'


def _line_bounds(text, match):
    """Return (start, end) offsets of the line containing `match`."""
    start = text.rfind('\n', 0, match.start()) + 1
    end = text.find('\n', match.end())
    if end == -1:
        end = len(text)
    return start, end


def _quote_for(text, match):
    """Extract the matched line as a normalized quote (<=240 chars)."""
    start, end = _line_bounds(text, match)
    return ' '.join(text[start:end].replace('\xa0', ' ').split())[:240]


def _best_match(text, regexes, spans, starts):
    """Pick the most prose-like match across all of a rule's patterns.

    First-hit often lands on a short table-of-contents / API-index line; the
    match whose surrounding line is longest is almost always the descriptive
    prose, which makes a far better source quote. Matches under "Fixed issues" /
    "Bug fixes" headings are ignored (resolved problems, not forward risks).
    """
    best = None
    best_len = -1
    for regex in regexes:
        for match in regex.finditer(text):
            if EXCLUDED_SECTION_RE.search(_nearest_heading(spans, starts, match.start())):
                continue
            start, end = _line_bounds(text, match)
            if (end - start) > best_len:
                best, best_len = match, end - start
    return best


def analyze_release_notes(text, heading_set, compiled_rules, fleet_data, version):
    """Deterministically scan release-notes text against the risk-rule catalog.

    A rule fires when ANY of its patterns matches (case-insensitive). The first
    match provides the source quote and nearest section heading; the fleet
    overlay provides affected versions/topologies.

    Returns:
        dict: {findings, metadata, analysis_completed, rules_evaluated}
    """
    spans = _build_line_index(text, heading_set)
    starts = [s[0] for s in spans]
    canonical = canonical_release_notes_url(version)
    minor = extract_minor_version(version)
    fleet_versions = fleet_data.get('versions') or []
    fleet_topologies = fleet_data.get('topologies') or []

    findings = []
    for rule, regexes in compiled_rules:
        match = _best_match(text, regexes, spans, starts)
        if not match:
            continue

        rule_topologies = rule.get('topologies') or []
        topologies = rule_topologies if rule_topologies else list(fleet_topologies)
        affected = list(fleet_versions) if fleet_versions else [minor]

        findings.append({
            'rule_id': rule.get('id'),
            'risk_type': rule.get('risk_type'),
            'title': rule.get('title'),
            'severity': rule.get('severity'),
            'affected_versions': affected,
            'topologies': topologies,
            'source_quote': _quote_for(text, match),
            'source_section': _nearest_heading(spans, starts, match.start()),
            'source_url': canonical,
            'recommended_action': rule.get('recommended_action'),
            'explanation': ' '.join((rule.get('explanation') or '').split()),
        })

    findings = sanitize_findings(findings, version)
    return {
        'findings': findings,
        'metadata': count_metadata(findings),
        'analysis_completed': True,
        'rules_evaluated': len(compiled_rules),
    }


def sanitize_findings(findings_list, version):
    """Normalize findings so templates can render them safely.

    - Coerces severity to lowercase and sorts high -> medium -> low -> other.
    - Guarantees topologies / affected_versions are lists.
    - Forces source_url to a docs.redhat.com URL (canonical fallback otherwise).
    """
    canonical = canonical_release_notes_url(version)

    def as_list(value):
        if value is None:
            return []
        if isinstance(value, list):
            return [str(v) for v in value]
        return [str(value)]

    clean = []
    for finding in findings_list:
        if not isinstance(finding, dict):
            continue
        finding['severity'] = str(finding.get('severity', '')).strip().lower()
        finding['topologies'] = as_list(finding.get('topologies'))
        finding['affected_versions'] = as_list(finding.get('affected_versions'))

        url = str(finding.get('source_url') or '')
        if not url.startswith(DOCS_URL_PREFIX):
            url = canonical
        finding['source_url'] = url

        clean.append(finding)

    clean.sort(key=lambda f: SEVERITY_RANK.get(f.get('severity'), 99))
    return clean


def write_reports(template_data, report_dir, minor):
    """Write JSON then HTML reports; return (html_file, json_file).

    JSON is written first so that a template rendering error cannot drop the
    structured findings captured in the JSON report.
    """
    os.makedirs(report_dir, exist_ok=True)
    timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
    html_file = f"{report_dir}/gap-analysis-release-notes-fleet-risk_{minor}_{timestamp_str}.html"
    json_file = f"{report_dir}/gap-analysis-release-notes-fleet-risk_{minor}_{timestamp_str}.json"

    generate_json_report(template_data, json_file)
    generate_html_report(template_data, html_file)
    return html_file, json_file


def print_summary(findings, html_file, json_file):
    """Print the analysis summary to stdout."""
    metadata = findings.get('metadata', {})
    print("\n=== Analysis Summary ===")
    if findings.get('error'):
        print(f"Status: ERROR - {findings['error']}")
    if findings.get('rules_evaluated') is not None:
        print(f"Rules evaluated: {findings['rules_evaluated']}")
    print(f"Total findings: {metadata.get('total_findings', 0)}")
    print(f"  High:   {metadata.get('high_severity', 0)}")
    print(f"  Medium: {metadata.get('medium_severity', 0)}")
    print(f"  Low:    {metadata.get('low_severity', 0)}")
    print("\nReports generated:")
    print(f"  HTML: {html_file}")
    print(f"  JSON: {json_file}")


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='Deterministic (non-AI) OCP release notes fleet risk analysis',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Prerequisites:
  Install dependencies:
      pip install -r requirements.txt

  (Optional) Log in to OCM for the live fleet overlay:
      ocm login --use-auth-code
    Without a live OCM inventory the release-notes scan still runs; pass
    --allow-static-fleet to map findings onto a static fleet estimate instead.

Examples:
  # Scan OCP 5.0 release notes against the risk catalog
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

  # Map findings onto a static fleet estimate when OCM is unavailable
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0 --allow-static-fleet

  # Use an alternate rule catalog
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0 --rules-file /path/to/rules.yaml

Environment Variables:
  OCM_TOKEN   Optional - OCM CLI token (or run: ocm login)
"""
    )

    parser.add_argument('--version', required=True,
                        help='OCP version to analyze (e.g., 5.0, 4.22)')
    parser.add_argument('--report-dir', default='reports',
                        help='Report output directory (default: reports/)')
    parser.add_argument('--rules-file', default=str(DEFAULT_RULES_FILE),
                        help='Risk-rule catalog YAML (default: release-notes-risk-rules.yaml)')
    parser.add_argument('--allow-static-fleet', action='store_true',
                        help='Map findings onto a static fleet estimate when the '
                             'live OCM inventory is unavailable')
    parser.add_argument('--verbose', action='store_true',
                        help='Verbose logging')

    args = parser.parse_args()

    version = args.version
    minor = extract_minor_version(version)

    log_info(f"Starting release notes fleet risk analysis for OCP {version}")

    def build_template_data(findings, fleet_data, status):
        return {
            'type': 'release-notes-fleet-risk',
            'version': version,
            'minor': minor,
            'status': status,
            'findings': findings,
            'fleet_data': fleet_data,
            'timestamp': datetime.now().isoformat(),
            'incident_reference': 'itn-2026-00265'
        }

    def fail(status, message, fleet_data=None):
        """Write an informational error report and exit 0."""
        log_error(message)
        findings = {'findings': [], 'metadata': zero_metadata(), 'error': message}
        fleet_data = fleet_data or {
            'versions': [], 'by_topology': {}, 'eol_versions': [], 'eol_known': False,
            'cluster_count': 'unknown', 'source': 'n/a', 'api_url': 'n/a'
        }
        html_file, json_file = write_reports(
            build_template_data(findings, fleet_data, status), args.report_dir, minor)
        print_summary(findings, html_file, json_file)
        sys.exit(0)

    # 1. Load the risk-rule catalog.
    try:
        compiled_rules = load_risk_rules(args.rules_file)
    except RuntimeError as e:
        fail('catalog-error', f"Failed to load risk catalog: {e}")

    # 2. Fetch release notes (direct HTTPS). On failure still write a report.
    try:
        release_notes, heading_set = fetch_release_notes_https(version)
    except Exception as e:
        fail('release-notes-error', f"Failed to fetch release notes: {e}")

    # 3. Get fleet inventory (live OCM API; static or unavailable otherwise).
    fleet_data = get_fleet_inventory()
    if fleet_data is None:
        if args.allow_static_fleet:
            log_warning("Live fleet inventory unavailable; using static inventory (--allow-static-fleet)")
            fleet_data = get_static_fleet_inventory()
        else:
            log_warning("Live fleet inventory unavailable; scanning without fleet overlay")
            log_warning("Run 'ocm login' or pass --allow-static-fleet to map findings onto fleet versions")
            fleet_data = unavailable_fleet_inventory()

    # 4. Deterministic scan.
    findings = analyze_release_notes(
        release_notes, heading_set, compiled_rules, fleet_data, version)

    # 5. Generate reports (JSON first, then HTML).
    html_file, json_file = write_reports(
        build_template_data(findings, fleet_data, 'completed'),
        args.report_dir, minor)
    log_success(f"Reports generated in {args.report_dir}/")
    print_summary(findings, html_file, json_file)

    # Always exit 0 (informational only, never fails CI)
    sys.exit(0)


if __name__ == '__main__':
    main()
