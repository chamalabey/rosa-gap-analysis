#!/usr/bin/env python3
"""Release Notes Fleet Risk Analysis - AI-powered fleet risk detection

Analyzes OCP release notes for ROSA/OSD fleet risks, addressing the gap exposed
by incident itn-2026-00265 (version-skew enforcement, default CRs, upgrade blockers).

Prerequisites:
    # 1. Authenticate to Google Cloud (Claude on Vertex AI)
    gcloud auth application-default login
    export GOOGLE_CLOUD_PROJECT="your-project-id"

    # 2. Log in to OCM (live fleet inventory; static fallback used if skipped)
    ocm login --use-auth-code

Usage:
    # Manual execution (after completing prerequisites above)
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

    # CI execution (service account instead of interactive gcloud login)
    export GOOGLE_CLOUD_PROJECT="your-project-id"
    export GOOGLE_APPLICATION_CREDENTIALS="/path/to/service-account.json"
    python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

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

try:
    from anthropic import AnthropicVertex
except ImportError:
    print("ERROR: anthropic[vertex] package not installed. Run: pip install 'anthropic[vertex]'")
    sys.exit(1)

try:
    import requests
except ImportError:
    print("ERROR: requests package not installed. Run: pip install requests")
    sys.exit(1)

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("ERROR: beautifulsoup4 package not installed. Run: pip install beautifulsoup4")
    sys.exit(1)

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML package not installed. Run: pip install PyYAML")
    sys.exit(1)

# Standard gap analysis imports
sys.path.insert(0, str(Path(__file__).parent.parent / 'lib'))
from common import log_info, log_success, log_error, log_warning
from openshift_releases import extract_minor_version
from reporters import generate_html_report, generate_json_report


def version_sort_key(version):
    """Sort X.Y version strings numerically (so 4.5 < 4.22, not the reverse)."""
    try:
        return tuple(int(part) for part in version.split('.'))
    except (ValueError, AttributeError):
        return (float('inf'),)


def fetch_release_notes_https(version):
    """Fetch OCP release notes directly from docs.redhat.com (public).

    Args:
        version: OCP version (e.g., '5.0', '4.22')

    Returns:
        str: Release notes text content

    Raises:
        subprocess.CalledProcessError: If docs.redhat.com is unavailable
    """
    minor = extract_minor_version(version)
    url = f"https://docs.redhat.com/en/documentation/openshift_container_platform/{minor}/html-single/release_notes/index"

    log_info(f"Fetching release notes from {url}")

    try:
        # Use curl (Python requests library gets 403, curl works)
        result = subprocess.run(
            ['curl', '-s', '-L', url],
            capture_output=True,
            text=True,
            timeout=60,
            check=True
        )
        html_content = result.stdout

        if not html_content or len(html_content) < 1000:
            raise RuntimeError(f"Insufficient content fetched ({len(html_content)} bytes)")

    except subprocess.CalledProcessError as e:
        log_error(f"curl failed: {e}")
        raise
    except subprocess.TimeoutExpired:
        log_error("curl timed out after 60 seconds")
        raise
    except FileNotFoundError:
        log_error("curl command not found - install curl")
        raise

    # Parse HTML and extract text
    soup = BeautifulSoup(html_content, 'html.parser')

    # Remove script/style elements
    for script in soup(["script", "style"]):
        script.decompose()

    # Get text content
    text = soup.get_text(separator='\n', strip=True)

    log_success(f"Fetched {len(text)} characters of release notes")
    return text


def get_eol_versions():
    """Fetch EOL versions from authoritative clusterimagesets config.

    Returns:
        list: Versions that are past EOL as of today
    """
    url = "https://gitlab.cee.redhat.com/service/clusterimagesets/-/raw/master/config/prod.yaml"

    try:
        log_info("Fetching EOL versions from clusterimagesets config...")
        response = requests.get(url, timeout=10)
        response.raise_for_status()

        config = yaml.safe_load(response.text)
        eol_dates = config.get('osd_eol_dates', {})

        today = datetime.now().date()
        eol_versions = []

        for version, eol_date_str in eol_dates.items():
            eol_date = datetime.strptime(eol_date_str, '%Y-%m-%d').date()
            if eol_date < today:
                eol_versions.append(version)

        log_success(f"Found {len(eol_versions)} EOL versions from clusterimagesets")
        return sorted(eol_versions, key=version_sort_key)

    except Exception as e:
        log_warning(f"Failed to fetch EOL versions from clusterimagesets: {e}")
        # Fallback to conservative estimate based on today's date
        log_warning("Using fallback EOL detection")
        return ['4.16', '4.17', '4.18']  # Update manually if needed


def get_fleet_inventory():
    """Get ROSA/OSD fleet versions with topology breakdown via OCM CLI.

    Returns:
        dict: Fleet inventory with versions, EOL status, topologies
    """
    log_info("Fetching managed cluster fleet inventory...")

    try:
        # Query ready managed clusters only. Server-side 'state is ready' filter
        # plus a large page size keeps the ~5k-cluster fleet fetch under the timeout.
        result = subprocess.run(
            ['ocm', 'list', 'clusters',
             '--managed',  # Only Red Hat-managed clusters (ROSA/OSD)
             '--parameter', "search=state is 'ready'",
             '--parameter', 'size=1000',
             '--columns=version.id,product.id,state,hypershift.enabled,cloud_provider.id',
             '--no-headers'],
            capture_output=True,
            text=True,
            timeout=180
        )

        if result.returncode == 0 and result.stdout.strip():
            fleet = {
                'versions': set(),
                'by_topology': {
                    'HCP': set(),
                    'Classic': set(),
                    'OSD GCP': set(),
                    'OSD AWS': set()
                },
                'by_state': {},
                'cluster_count': 0
            }

            for line in result.stdout.strip().split('\n'):
                parts = line.strip().split()
                if len(parts) >= 2:
                    version = parts[0]  # version.id, e.g. openshift-v4.18.25-candidate
                    product_id = parts[1]  # product.id
                    state = parts[2] if len(parts) > 2 else 'unknown'
                    hypershift_enabled = parts[3] if len(parts) > 3 else 'false'
                    cloud_provider = parts[4].lower() if len(parts) > 4 else 'unknown'

                    # version.id is wrapped (openshift-v<ver>-<channel>); pull the X.Y minor
                    minor_match = re.search(r'(\d+\.\d+)', version)
                    if not minor_match:
                        continue
                    minor = minor_match.group(1)
                    fleet['versions'].add(minor)
                    fleet['cluster_count'] += 1

                    # Track state distribution
                    fleet['by_state'][state] = fleet['by_state'].get(state, 0) + 1

                    # Topology detection
                    is_hcp = hypershift_enabled.lower() == 'true'

                    if 'rosa' in product_id.lower():
                        if is_hcp:
                            fleet['by_topology']['HCP'].add(minor)
                        else:
                            fleet['by_topology']['Classic'].add(minor)
                    elif 'osd' in product_id.lower():
                        # Split OSD by cloud provider (gcp vs aws)
                        if cloud_provider == 'gcp':
                            fleet['by_topology']['OSD GCP'].add(minor)
                        else:
                            fleet['by_topology']['OSD AWS'].add(minor)

            # Get EOL versions dynamically
            eol_versions = get_eol_versions()

            # Convert sets to sorted lists
            result_data = {
                'versions': sorted(fleet['versions'], key=version_sort_key),
                'by_topology': {
                    k: sorted(v, key=version_sort_key) for k, v in fleet['by_topology'].items()
                },
                'by_state': fleet['by_state'],
                'eol_versions': eol_versions,
                'topologies': [k for k, v in fleet['by_topology'].items() if v],
                'cluster_count': fleet['cluster_count'],
                'source': 'ocm_cli_managed'
            }

            log_success(f"OCM CLI: Found {fleet['cluster_count']} managed clusters across {len(fleet['versions'])} versions")
            return result_data

        # Non-zero exit or empty output: surface why before falling back
        if result.returncode != 0:
            stderr = result.stderr.strip() or "(no stderr)"
            log_warning(f"OCM CLI returned exit code {result.returncode}: {stderr}")
        else:
            log_warning("OCM CLI returned no clusters (empty result) - check 'ocm login'")

    except FileNotFoundError:
        log_warning("OCM CLI not found in PATH")
    except subprocess.TimeoutExpired:
        log_warning("OCM CLI query timed out")
    except Exception as e:
        log_warning(f"OCM CLI unavailable: {e}")

    # Fallback to static inventory
    log_warning("Using static fleet inventory fallback")
    return get_static_fleet_inventory()


def get_static_fleet_inventory():
    """Static fallback when OCM CLI is unavailable.

    Returns conservative estimate based on known supported versions.
    Update this list as versions reach EOL or new versions GA.
    """
    return {
        'versions': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22', '5.0'],
        'by_topology': {
            'HCP': ['4.17', '4.18', '4.19', '4.20', '4.21', '4.22', '5.0'],
            'Classic': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22', '5.0'],
            'OSD GCP': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22'],
            'OSD AWS': ['4.16', '4.17', '4.18', '4.19', '4.20', '4.21', '4.22']
        },
        'by_state': {
            'ready': 'unknown',
            'error': 'unknown'
        },
        'eol_versions': get_eol_versions(),
        'topologies': ['HCP', 'Classic', 'OSD GCP', 'OSD AWS'],
        'cluster_count': 'unknown',
        'source': 'static_fallback',
        'note': 'Static inventory - may not reflect current fleet. OCM CLI was unavailable.'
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

    prompt = f"""You are analyzing OpenShift Container Platform {version} release notes for ROSA/OSD fleet risks.

INCIDENT CONTEXT (what to look for):
Based on incident itn-2026-00265, we need to detect these risk patterns:

1. **Default/Reserved CRs**: CVO-managed CRs with reserved names that could conflict with customer/managed objects
   - Example: ClusterImagePolicy named 'openshift' (caused itn-2026-00265)

2. **Version-Skew Enforcement**: Policies enforced by newer systems on older workloads
   - Example: 4.22 MC enforcing signature verification on 4.16 HCP images
   - Applies to: HyperShift MC ↔ HCP, Hive ↔ provisioned clusters

3. **Signature Verification Requirements**: Image signing, registry, mirror changes
   - Example: cosign/sigstore verification, OCI format requirements

4. **Upgrade-Blocking Conditions**: New Upgradeable=False triggers or conditions
   - Example: SELinuxMountGAReadinessWorkloadsDetected blocking 5.0→5.1

5. **Admin-Ack Gaps**: Upstream OCP gates that excluded ROSA/OSD topologies
   - Example: OCPBUGS-73884 added ack for standalone, excluded HyperShift MC path

FLEET CONTEXT:
- Versions still running: {', '.join(fleet_data.get('versions', []))}
- BY TOPOLOGY:
{topology_text}
- EOL versions: {', '.join(fleet_data.get('eol_versions', []))}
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
      "source_url": "https://docs.redhat.com/en/documentation/openshift_container_platform/{version}/html-single/release_notes/",
      "recommended_action": "ack | mcc-change | sop | fleet-comms | no-op",
      "explanation": "Why this is a risk for ROSA/OSD fleet (3-4 sentences)"
    }}
  ],
  "metadata": {{
    "total_findings": 0,
    "high_severity": 0,
    "medium_severity": 0,
    "low_severity": 0
  }}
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
5. Return ONLY valid JSON (no preamble, no markdown fence)
"""

    return prompt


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
        dict: Findings structure or error dict
    """
    # Get Google Cloud configuration (env var, then gcloud config fallback)
    project_id = get_gcp_project()
    region = os.getenv('GOOGLE_CLOUD_REGION', 'global')

    if not project_id:
        log_error("Could not determine GCP project")
        log_error("Set GOOGLE_CLOUD_PROJECT or run: gcloud config set project <project-id>")
        return {
            "findings": [],
            "metadata": {"total_findings": 0},
            "error": "GCP project not set (GOOGLE_CLOUD_PROJECT unset and no gcloud default)"
        }

    prompt = build_analysis_prompt(release_notes, fleet_data, version)

    log_info(f"Running AI analysis via Claude on Google Cloud Vertex AI...")
    log_info(f"Project: {project_id}, Region: {region}")
    log_info(f"Prompt size: {len(prompt)} chars")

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

        # Parse JSON response
        response_text = response.content[0].text.strip()

        # Remove markdown fence if present (sometimes Claude adds it despite instructions)
        if response_text.startswith('```'):
            response_text = response_text.split('```')[1]
            if response_text.startswith('json'):
                response_text = response_text[4:]
            response_text = response_text.strip()

        findings = json.loads(response_text)

        # Calculate metadata if not provided
        if 'metadata' not in findings or not findings['metadata']:
            findings_list = findings.get('findings', [])
            findings['metadata'] = {
                'total_findings': len(findings_list),
                'high_severity': len([f for f in findings_list if f.get('severity') == 'high']),
                'medium_severity': len([f for f in findings_list if f.get('severity') == 'medium']),
                'low_severity': len([f for f in findings_list if f.get('severity') == 'low'])
            }

        total = len(findings.get('findings', []))
        log_success(f"AI analysis complete: {total} findings")

        return findings

    except json.JSONDecodeError as e:
        log_error(f"Failed to parse AI response as JSON: {e}")
        log_error(f"Response: {response_text[:500]}")
        return {
            "findings": [],
            "metadata": {"total_findings": 0},
            "error": f"Invalid JSON from AI: {str(e)}"
        }
    except Exception as e:
        log_error(f"Claude API error: {e}")
        return {
            "findings": [],
            "metadata": {"total_findings": 0},
            "error": str(e)
        }


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='AI-powered OCP release notes fleet risk analysis',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Prerequisites (run these BEFORE the script):
  1. Authenticate to Google Cloud (for Claude on Vertex AI):
       gcloud auth application-default login
       gcloud config set project <project-id>   # or export GOOGLE_CLOUD_PROJECT
     The project is auto-detected from your active gcloud config if unset.

  2. Log in to OCM (for live fleet inventory):
       ocm login --use-auth-code
     Without an OCM login the script falls back to a static fleet estimate.

Examples:
  # Analyze OCP 5.0 release notes (after completing prerequisites above)
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

  # CI execution (service account instead of interactive gcloud login)
  export GOOGLE_CLOUD_PROJECT="your-project-id"
  export GOOGLE_APPLICATION_CREDENTIALS="/path/to/key.json"
  python3 scripts/prod/gap-release-notes-fleet-risk.py --version 5.0

Environment Variables:
  GOOGLE_CLOUD_PROJECT             Optional - GCP project ID
                                   (falls back to: gcloud config get-value project)
  GOOGLE_CLOUD_REGION              Optional - Vertex AI region (default: global)
  GOOGLE_APPLICATION_CREDENTIALS   Optional - Service account key (CI only)
  OCM_TOKEN                        Optional - OCM CLI token (or run: ocm login)
"""
    )

    parser.add_argument('--version', required=True,
                       help='OCP version to analyze (e.g., 5.0, 4.22)')
    parser.add_argument('--report-dir', default='reports',
                       help='Report output directory (default: reports/)')
    parser.add_argument('--verbose', action='store_true',
                       help='Verbose logging')

    args = parser.parse_args()

    version = args.version
    minor = extract_minor_version(version)

    log_info(f"Starting release notes fleet risk analysis for OCP {version}")

    # 1. Fetch release notes (direct HTTPS)
    try:
        release_notes = fetch_release_notes_https(version)
    except Exception as e:
        log_error(f"Failed to fetch release notes: {e}")
        log_error("Cannot proceed without release notes")
        sys.exit(0)  # Exit 0 (informational only)

    # 2. Get fleet inventory
    fleet_data = get_fleet_inventory()

    # 3. AI analysis
    findings = analyze_with_claude(release_notes, fleet_data, version)

    if findings.get('error'):
        log_warning(f"AI analysis error: {findings['error']}")

    # 4. Generate reports
    template_data = {
        'type': 'release-notes-fleet-risk',
        'version': version,
        'minor': minor,
        'findings': findings,
        'fleet_data': fleet_data,
        'timestamp': datetime.now().isoformat(),
        'incident_reference': 'itn-2026-00265'
    }

    os.makedirs(args.report_dir, exist_ok=True)

    # Build report filenames
    timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
    html_file = f"{args.report_dir}/gap-analysis-release-notes-fleet-risk_{minor}_{timestamp_str}.html"
    json_file = f"{args.report_dir}/gap-analysis-release-notes-fleet-risk_{minor}_{timestamp_str}.json"

    generate_html_report(template_data, html_file)
    generate_json_report(template_data, json_file)

    log_success(f"Reports generated in {args.report_dir}/")

    # Print summary
    metadata = findings.get('metadata', {})
    total = metadata.get('total_findings', 0)
    high = metadata.get('high_severity', 0)
    medium = metadata.get('medium_severity', 0)
    low = metadata.get('low_severity', 0)

    print(f"\n=== Analysis Summary ===")
    print(f"Total findings: {total}")
    print(f"  High:   {high}")
    print(f"  Medium: {medium}")
    print(f"  Low:    {low}")
    print(f"\nReports generated:")
    print(f"  HTML: {html_file}")
    print(f"  JSON: {json_file}")

    # Always exit 0 (informational only, never fails CI)
    sys.exit(0)


if __name__ == '__main__':
    main()
