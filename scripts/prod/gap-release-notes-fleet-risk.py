#!/usr/bin/env python3
"""Release Notes Fleet Risk Analysis - AI-powered fleet risk detection

Analyzes OCP release notes for ROSA/OSD fleet risks, addressing the gap exposed
by incident itn-2026-00265 (version-skew enforcement, default CRs, upgrade blockers).

Prerequisites:
    # 0. Install Python dependencies
    pip install -r requirements.txt

    # 1. Authenticate to Google Cloud (Claude on Vertex AI)
    gcloud auth application-default login
    export GOOGLE_CLOUD_PROJECT="your-project-id"

    # 2. Log in to OCM (live fleet inventory)
    ocm login --use-auth-code

Usage:
    # Manual execution (after completing prerequisites above)
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

    # Non-interactive execution (e.g. scheduled job) with a service account
    # instead of an interactive gcloud login
    export GOOGLE_CLOUD_PROJECT="your-project-id"
    export GOOGLE_APPLICATION_CREDENTIALS="/path/to/service-account.json"
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

    # Analyze against a static fleet estimate when OCM is unavailable
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0 --allow-static-fleet

Exit codes:
    0 - Always (informational only, never fails CI)

Related:
    - Ticket: ROSAENG-66061
    - Incident: itn-2026-00265
    - ITN Action: ROSAENG-65962 (AI-accelerated MC upgrade review)
"""

import argparse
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
        str: Release notes text content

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

    # Get text content
    text = soup.get_text(separator='\n', strip=True)

    # Require a release-notes marker so a generic error/landing page is rejected.
    if 'release notes' not in text.lower():
        raise RuntimeError(
            "Fetched page does not look like OCP release notes (marker not found)"
        )

    log_success(f"Fetched {len(text)} characters of release notes")
    return text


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


def build_analysis_prompt(release_notes, fleet_data, version):
    """Build structured prompt for Claude API analysis.

    Args:
        release_notes: Release notes text
        fleet_data: Fleet inventory dict
        version: OCP version being analyzed

    Returns:
        str: Prompt for Claude API
    """
    # Truncate release notes if too long (Claude has ~200k token context)
    max_chars = 400000  # ~100k tokens
    if len(release_notes) > max_chars:
        log_warning(f"Truncating release notes from {len(release_notes)} to {max_chars} chars")
        release_notes = release_notes[:max_chars]

    # Build topology breakdown text
    topology_info = []
    for topo, versions in fleet_data.get('by_topology', {}).items():
        if versions:
            topology_info.append(f"  - {topo}: {', '.join(versions)}")
    topology_text = '\n'.join(topology_info) if topology_info else "  (No topology data available)"

    eol_known = fleet_data.get('eol_known', True)
    eol_text = (', '.join(fleet_data.get('eol_versions', []))
                if eol_known else 'unknown (EOL source unavailable)')

    prompt = f"""You are analyzing OpenShift Container Platform {version} release notes for ROSA/OSD fleet risks.

INCIDENT CONTEXT (what to look for):
Based on incident itn-2026-00265, we need to detect these risk patterns:

1. **Default/Reserved CRs**: CVO-managed CRs with reserved names that could conflict with customer/managed objects
   - Example: ClusterImagePolicy named 'openshift' (caused itn-2026-00265)

2. **Version-Skew Enforcement**: Policies enforced by newer systems on older workloads
   - Example: 4.22 MC enforcing signature verification on 4.16 HCP images
   - Applies to: HyperShift MC <-> HCP, Hive <-> provisioned clusters

3. **Signature Verification Requirements**: Image signing, registry, mirror changes
   - Example: cosign/sigstore verification, OCI format requirements

4. **Upgrade-Blocking Conditions**: New Upgradeable=False triggers or conditions
   - Example: SELinuxMountGAReadinessWorkloadsDetected blocking 5.0->5.1

5. **Admin-Ack Gaps**: Upstream OCP gates that excluded ROSA/OSD topologies
   - Example: OCPBUGS-73884 added ack for standalone, excluded HyperShift MC path

FLEET CONTEXT:
- Versions still running: {', '.join(fleet_data.get('versions', []))}
- BY TOPOLOGY:
{topology_text}
- EOL versions: {eol_text}
- Total clusters: {fleet_data.get('cluster_count', 'unknown')}
- Fleet data source: {fleet_data.get('source', 'unknown')}

RELEASE NOTES:
{release_notes}

OUTPUT FORMAT (strict JSON only, no markdown fence):
{{
  "findings": [
    {{
      "risk_type": "version-skew-enforcement | default-cr-conflict | upgrade-blocker | signature-requirement | admin-ack-gap",
      "title": "Brief title (max 80 chars)",
      "severity": "high | medium | low",
      "affected_versions": ["4.16.0-4.16.14", "4.17.*"],
      "topologies": ["HCP", "Classic", "OSD GCP", "OSD AWS"],
      "source_quote": "Direct quote from release notes (200 chars max)",
      "source_section": "Section header where found",
      "source_url": "{canonical_release_notes_url(version)}",
      "recommended_action": "ack | mcc-change | sop | fleet-comms | no-op",
      "explanation": "Why this is a risk for ROSA/OSD fleet (3-4 sentences)"
    }}
  ]
}}

INSTRUCTIONS:
1. Focus on DEFAULT behaviors/policies that could impact existing clusters WITHOUT customer action
2. Flag cross-version enforcement (newer enforcing on older)
3. Only include findings with concrete evidence from release notes
4. Recommended actions:
   - 'ack': Needs OCP admin-ack file
   - 'mcc-change': Needs managed-cluster-config update
   - 'sop': Needs SOP/runbook update
   - 'fleet-comms': Needs fleet-wide notification
   - 'no-op': Informational only
5. Use "{DOCS_URL_PREFIX}..." docs.redhat.com URLs for source_url only
6. Return ONLY valid JSON (no preamble, no markdown fence)
"""

    return prompt


def sanitize_findings(findings_list, version):
    """Normalize model-provided findings so templates can render them safely.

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


def get_gcp_project():
    """Resolve the GCP project: GOOGLE_CLOUD_PROJECT env var, else active gcloud config."""
    project_id = os.getenv('GOOGLE_CLOUD_PROJECT')
    if project_id:
        return project_id

    try:
        result = subprocess.run(
            ['gcloud', 'config', 'get-value', 'project'],
            capture_output=True,
            text=True,
            timeout=10
        )
        project_id = result.stdout.strip()
        # gcloud prints "(unset)" to stdout when no project is configured
        if project_id and project_id != '(unset)':
            log_info(f"Using GCP project from gcloud config: {project_id}")
            return project_id
    except FileNotFoundError:
        log_warning("gcloud CLI not found in PATH")
    except subprocess.TimeoutExpired:
        log_warning("gcloud config query timed out")
    except Exception as e:
        log_warning(f"Failed to resolve GCP project via gcloud: {e}")

    return None


def analyze_with_claude(release_notes, fleet_data, version):
    """AI analysis using Claude on Google Cloud Vertex AI.

    Args:
        release_notes: Release notes text
        fleet_data: Fleet inventory dict
        version: OCP version

    Returns:
        dict: Findings structure or error dict (never raises for expected failures)
    """
    # Lazy import so a missing dependency produces an informational report
    # (exit 0) instead of aborting before any report is written.
    try:
        from anthropic import AnthropicVertex
    except ImportError:
        log_error("anthropic[vertex] package not installed. Run: pip install -r requirements.txt")
        return {
            "findings": [],
            "metadata": zero_metadata(),
            "error": "anthropic[vertex] package not installed (run: pip install -r requirements.txt)"
        }

    # Get Google Cloud configuration (env var, then gcloud config fallback)
    project_id = get_gcp_project()
    region = os.getenv('GOOGLE_CLOUD_REGION', 'global')

    if not project_id:
        log_error("Could not determine GCP project")
        log_error("Set GOOGLE_CLOUD_PROJECT or run: gcloud config set project <project-id>")
        return {
            "findings": [],
            "metadata": zero_metadata(),
            "error": "GCP project not set (GOOGLE_CLOUD_PROJECT unset and no gcloud default)"
        }

    prompt = build_analysis_prompt(release_notes, fleet_data, version)

    log_info("Running AI analysis via Claude on Google Cloud Vertex AI...")
    log_info(f"Project: {project_id}, Region: {region}")
    log_info(f"Prompt size: {len(prompt)} chars")

    response_text = ""
    try:
        # Initialize Vertex AI client (uses Application Default Credentials)
        client = AnthropicVertex(
            project_id=project_id,
            region=region
        )

        model = os.getenv('CLAUDE_MODEL', 'claude-opus-4-8')
        response = client.messages.create(
            model=model,
            max_tokens=16000,
            messages=[{"role": "user", "content": prompt}]
        )

        # Join all text blocks (do not assume content[0] is text).
        response_text = ''.join(
            block.text for block in response.content
            if getattr(block, 'type', None) == 'text'
        ).strip()

        # Remove markdown fence if present (sometimes Claude adds it despite instructions)
        if response_text.startswith('```'):
            response_text = response_text.split('```')[1]
            if response_text.startswith('json'):
                response_text = response_text[4:]
            response_text = response_text.strip()

        findings = json.loads(response_text)

        # Sanitize and always recompute metadata from the finding list so the
        # summary cannot disagree with the findings it describes.
        findings_list = sanitize_findings(findings.get('findings') or [], version)
        findings['findings'] = findings_list
        findings['metadata'] = count_metadata(findings_list)
        findings['analysis_completed'] = True

        log_success(f"AI analysis complete: {len(findings_list)} findings")
        return findings

    except json.JSONDecodeError as e:
        log_error(f"Failed to parse AI response as JSON: {e}")
        log_error(f"Response: {response_text[:500]}")
        return {
            "findings": [],
            "metadata": zero_metadata(),
            "error": f"Invalid JSON from AI: {str(e)}"
        }
    except Exception as e:
        log_error(f"Claude API error: {e}")
        return {
            "findings": [],
            "metadata": zero_metadata(),
            "error": str(e)
        }


def write_reports(template_data, report_dir, minor):
    """Write JSON then HTML reports; return (html_file, json_file).

    JSON is written first so that a template rendering error cannot drop the
    raw model output captured in the JSON report.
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
        description='AI-powered OCP release notes fleet risk analysis',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Prerequisites (run these BEFORE the script):
  0. Install dependencies:
       pip install -r requirements.txt

  1. Authenticate to Google Cloud (for Claude on Vertex AI):
       gcloud auth application-default login
       gcloud config set project <project-id>   # or export GOOGLE_CLOUD_PROJECT
     The project is auto-detected from your active gcloud config if unset.

  2. Log in to OCM (for live fleet inventory):
       ocm login --use-auth-code
     Without a live OCM inventory the AI analysis is skipped unless you pass
     --allow-static-fleet (which analyzes against a static fleet estimate).

Examples:
  # Analyze OCP 5.0 release notes (after completing prerequisites above)
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

  # Non-interactive execution (service account instead of interactive gcloud login)
  export GOOGLE_CLOUD_PROJECT="your-project-id"
  export GOOGLE_APPLICATION_CREDENTIALS="/path/to/key.json"
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

  # Analyze against a static fleet estimate when OCM is unavailable
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0 --allow-static-fleet

Environment Variables:
  GOOGLE_CLOUD_PROJECT             Optional - GCP project ID
                                   (falls back to: gcloud config get-value project)
  GOOGLE_CLOUD_REGION              Optional - Vertex AI region (default: global)
  GOOGLE_APPLICATION_CREDENTIALS   Optional - Service account key (non-interactive)
  OCM_TOKEN                        Optional - OCM CLI token (or run: ocm login)
"""
    )

    parser.add_argument('--version', required=True,
                       help='OCP version to analyze (e.g., 5.0, 4.22)')
    parser.add_argument('--report-dir', default='reports',
                       help='Report output directory (default: reports/)')
    parser.add_argument('--allow-static-fleet', action='store_true',
                       help='Analyze against a static fleet estimate when the live '
                            'OCM inventory is unavailable (default: skip AI analysis)')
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

    # 1. Fetch release notes (direct HTTPS). On failure still write a report.
    try:
        release_notes = fetch_release_notes_https(version)
    except Exception as e:
        log_error(f"Failed to fetch release notes: {e}")
        findings = {
            'findings': [], 'metadata': zero_metadata(),
            'error': f"Failed to fetch release notes: {e}"
        }
        fleet_data = {
            'versions': [], 'by_topology': {}, 'eol_versions': [], 'eol_known': False,
            'cluster_count': 'unknown', 'source': 'n/a', 'api_url': 'n/a'
        }
        html_file, json_file = write_reports(
            build_template_data(findings, fleet_data, 'release-notes-error'),
            args.report_dir, minor)
        print_summary(findings, html_file, json_file)
        sys.exit(0)

    # 2. Get fleet inventory (live OCM API; None if unavailable)
    fleet_data = get_fleet_inventory()
    if fleet_data is None:
        if args.allow_static_fleet:
            log_warning("Live fleet inventory unavailable; using static inventory (--allow-static-fleet)")
            fleet_data = get_static_fleet_inventory()
        else:
            log_error("Live fleet inventory unavailable; skipping AI analysis")
            log_error("Run 'ocm login' and retry, or pass --allow-static-fleet to analyze a static estimate")
            findings = {
                'findings': [], 'metadata': zero_metadata(),
                'error': ("Fleet inventory unavailable (OCM API). AI analysis skipped. "
                          "Re-run after 'ocm login', or pass --allow-static-fleet to "
                          "analyze against a static inventory.")
            }
            fleet_data = {
                'versions': [], 'by_topology': {}, 'eol_versions': [], 'eol_known': False,
                'cluster_count': 'unknown', 'source': 'inventory-unavailable',
                'api_url': get_ocm_api_url()
            }
            html_file, json_file = write_reports(
                build_template_data(findings, fleet_data, 'inventory-unavailable'),
                args.report_dir, minor)
            print_summary(findings, html_file, json_file)
            sys.exit(0)

    # 3. AI analysis
    findings = analyze_with_claude(release_notes, fleet_data, version)
    if findings.get('error'):
        log_warning(f"AI analysis error: {findings['error']}")

    # 4. Generate reports (JSON first, then HTML)
    status = 'analysis-error' if findings.get('error') else 'completed'
    html_file, json_file = write_reports(
        build_template_data(findings, fleet_data, status),
        args.report_dir, minor)
    log_success(f"Reports generated in {args.report_dir}/")
    print_summary(findings, html_file, json_file)

    # Always exit 0 (informational only, never fails CI)
    sys.exit(0)


if __name__ == '__main__':
    main()
