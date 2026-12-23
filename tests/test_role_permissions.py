"""Unit tests for Account Role Permission validation (Check #15).

Covers the deterministic comparison core of scripts/lib/role_permissions.py
(release-image mapping, wildcard-aware permission matching, minor ordering, and
the per-role baseline -> target permission-gap comparison), the report rendering,
the gap-account-roles.py exit behavior, and the combined-report wiring.
"""

import sys

import pytest

import role_permissions as rp
from reporters import generate_html_report
from tests.conftest import generate_combined_report, gap_account_roles as gar


# --- _release_image_for_version ------------------------------------------------

def test_release_image_minor_gets_z_zero():
    assert rp._release_image_for_version("4.21") == \
        "quay.io/openshift-release-dev/ocp-release:4.21.0-x86_64"


def test_release_image_candidate_rc():
    assert rp._release_image_for_version("4.22.0-rc.3") == \
        "quay.io/openshift-release-dev/ocp-release:4.22.0-rc.3-x86_64"


def test_release_image_pullspec_passthrough():
    pullspec = "registry.ci.openshift.org/ocp/release:4.22.0-0.nightly-2026-01-01"
    assert rp._release_image_for_version(pullspec) == pullspec


# --- wildcard-aware matching ---------------------------------------------------

def test_service_wildcard_grants_action():
    exact, globs = rp._granted_matchers({"ec2:*"})
    assert rp.action_is_granted("ec2:DescribeInstances", exact, globs)


def test_prefix_wildcard_grants_action():
    exact, globs = rp._granted_matchers({"ec2:Describe*"})
    assert rp.action_is_granted("ec2:DescribeInstances", exact, globs)
    assert not rp.action_is_granted("ec2:RunInstances", exact, globs)


def test_case_insensitive_match():
    exact, globs = rp._granted_matchers({"ec2:describeinstances"})
    assert rp.action_is_granted("ec2:DescribeInstances", exact, globs)


def test_find_missing_actions_basic():
    required = {"ec2:DescribeInstances", "ec2:RunInstances", "iam:PassRole"}
    granted = {"ec2:*"}
    assert rp.find_missing_actions(required, granted) == ["iam:PassRole"]


def test_find_missing_actions_none_missing():
    required = {"ec2:DescribeInstances", "iam:PassRole"}
    granted = {"ec2:DescribeInstances", "iam:PassRole", "s3:GetObject"}
    assert rp.find_missing_actions(required, granted) == []


# --- minor ordering ------------------------------------------------------------

def test_minor_sort_key_numeric():
    assert rp.minor_sort_key("4.9") < rp.minor_sort_key("4.16")  # numeric, not lexical
    assert rp.minor_sort_key("4.23") < rp.minor_sort_key("5.0")


def test_minor_lt():
    assert rp.minor_lt("4.16", "4.22")
    assert rp.minor_lt("4.23", "5.0")
    assert not rp.minor_lt("4.22", "4.22")
    assert not rp.minor_lt("5.0", "4.23")


# --- compare_upgrade_permissions ----------------------------------------------

def _policies():
    # Target 4.22 adds an ELB action on controlplane that 4.21/4.16 lack, and
    # a brand-new role file not present at 4.16.
    return {
        "4.16": {
            "controlplane.json": {"ec2:DescribeInstances"},
            "installer.json": {"iam:CreateRole"},
        },
        "4.21": {
            "controlplane.json": {"ec2:DescribeInstances"},
            "installer.json": {"iam:CreateRole", "iam:GetOpenIDConnectProvider"},
            "newrole.json": {"s3:GetObject"},
        },
        "4.22": {
            "controlplane.json": {"ec2:DescribeInstances",
                                  "elasticloadbalancing:DescribeTargetGroupAttributes"},
            "installer.json": {"iam:CreateRole", "iam:GetOpenIDConnectProvider"},
            "newrole.json": {"s3:GetObject"},
        },
    }


def _actions(entry_list):
    """Extract the action strings from a missing_roles entry list."""
    return [e["action"] for e in entry_list]


def test_compare_upgrade_baseline_to_target_only():
    # The check only ever compares the single baseline minor to the target; even
    # though 4.16 has policies, a 4.21 baseline produces exactly one row.
    res = rp.compare_upgrade_permissions(_policies(), "4.22", source_minors=["4.21"])
    assert [r["minor"] for r in res] == ["4.21"]


def test_compare_upgrade_catches_controlplane_gap():
    res = {r["minor"]: r for r in
           rp.compare_upgrade_permissions(_policies(), "4.22", source_minors=["4.21"])}
    # 4.21 -> 4.22: only the new ELB action missing on controlplane.
    assert _actions(res["4.21"]["missing_roles"]["controlplane.json"]) == \
        ["elasticloadbalancing:DescribeTargetGroupAttributes"]
    assert res["4.21"]["missing_count"] == 1
    # No release data -> required_by_release is None (unknown).
    assert res["4.21"]["missing_roles"]["controlplane.json"][0]["required_by_release"] is None


def test_compare_upgrade_older_baseline_more_gaps_and_new_role():
    res = {r["minor"]: r for r in
           rp.compare_upgrade_permissions(_policies(), "4.22", source_minors=["4.16"])}
    # 4.16 -> 4.22: controlplane ELB + installer OIDC missing; newrole.json is new.
    r416 = res["4.16"]
    assert _actions(r416["missing_roles"]["controlplane.json"]) == \
        ["elasticloadbalancing:DescribeTargetGroupAttributes"]
    assert _actions(r416["missing_roles"]["installer.json"]) == ["iam:GetOpenIDConnectProvider"]
    assert r416["missing_count"] == 2
    assert "newrole.json" in r416["new_roles"]  # new role, not a missing-permission FAIL


def test_compare_upgrade_annotates_release_required():
    # Only the OIDC action is "release-declared"; the ELB control-plane action is
    # policy-curated (not in the release set) but is still kept as missing.
    release = {"iam:GetOpenIDConnectProvider"}
    res = {r["minor"]: r for r in rp.compare_upgrade_permissions(
        _policies(), "4.22", source_minors=["4.16"], release_required=release)}
    r416 = res["4.16"]
    cp = r416["missing_roles"]["controlplane.json"][0]
    inst = r416["missing_roles"]["installer.json"][0]
    assert cp["action"] == "elasticloadbalancing:DescribeTargetGroupAttributes"
    assert cp["required_by_release"] is False     # policy-curated, still reported
    assert inst["required_by_release"] is True     # release-declared
    assert r416["release_required_count"] == 1
    assert r416["policy_only_count"] == 1
    assert r416["missing_count"] == 2              # nothing dropped


def test_compare_upgrade_no_lower_versions():
    assert rp.compare_upgrade_permissions({"4.22": {}}, "4.22") == []


def test_compare_upgrade_source_filter_drops_missing_and_same_minor():
    # Sources without policies or not below target are ignored.
    res = rp.compare_upgrade_permissions(
        _policies(), "4.22", source_minors=["4.21", "4.99", "4.22", "5.0"])
    assert [r["minor"] for r in res] == ["4.21"]


# --- report rendering ----------------------------------------------------------

def _report(result, sources=None, total_missing=0, with_gaps=0):
    sources = sources or []
    return {
        "type": "Account Role Permission Validation",
        "baseline": "4.21.44", "target": "4.22.0-rc.5",
        "baseline_minor": "4.21", "target_minor": "4.22",
        "ref": "master", "timestamp": "2026-12-09T00:00:00",
        "validation_result": result,
        "summary": {"source_count": len(sources), "sources_with_gaps": with_gaps,
                    "roles_with_gaps": sum(len(s.get("missing_roles", {})) for s in sources),
                    "total_missing": total_missing,
                    "differences_count": total_missing,
                    "release_required": total_missing, "policy_only": 0,
                    "release_check_available": True},
        "sources": sources,
        "source": {"ref": "master", "path": "resources/sts",
                   "url": "https://github.com/openshift/managed-cluster-config/tree/master/resources/sts",
                   "minor_count": len(sources) + 1, "error": None},
        "release_check": {"available": True, "action_count": 79},
    }


def test_render_fail_report_lists_missing():
    sources = [{"minor": "4.21", "missing_count": 1, "new_roles": [],
                "release_required_count": 0, "policy_only_count": 1,
                "missing_roles": {"sts_instance_controlplane_permission_policy.json":
                                  [{"action": "elasticloadbalancing:DescribeTargetGroupAttributes",
                                    "required_by_release": False}]}}]
    html = generate_html_report(_report("FAIL", sources, total_missing=1, with_gaps=1))
    assert "CHECK #15" in html
    assert "elasticloadbalancing:DescribeTargetGroupAttributes" in html
    assert "policy-curated" in html  # annotation badge rendered
    assert "FAIL" in html
    assert "4.21 &rarr; 4.22" in html or "4.21 → 4.22" in html


def test_render_pass_report():
    html = generate_html_report(_report("PASS", [{"minor": "4.21", "missing_count": 0,
                                                  "release_required_count": 0, "policy_only_count": 0,
                                                  "missing_roles": {}, "new_roles": []}]))
    assert "CHECK #15" in html and "PASS" in html


def test_render_skip_report():
    data = _report("SKIP")
    data["note"] = "no STS policies for target minor 4.22"
    assert "SKIP" in generate_html_report(data)


def test_full_gap_fail_banner_has_no_zero_missing():
    # A FAIL must not render "0 missing" in the combined-report banner.
    data = {
        "type": "Full Gap Analysis",
        "baseline": "4.21.44", "target": "4.22.0-rc.5",
        "account_roles": _report("FAIL", [
            {"minor": "4.21", "missing_count": 1, "new_roles": [],
             "release_required_count": 0, "policy_only_count": 1,
             "missing_roles": {"controlplane.json":
                               [{"action": "elasticloadbalancing:DescribeTargetGroupAttributes",
                                 "required_by_release": False}]}}],
            total_missing=1, with_gaps=1),
    }
    html = generate_html_report(data)
    banner = html.split('id="account-roles"')[1].split("</table>")[0]
    assert "elasticloadbalancing:DescribeTargetGroupAttributes" in banner
    assert "0 missing" not in banner
    assert "would be missing 1 permission" in banner
    assert "across 1 role file(s)" in banner  # roles_with_gaps, not sources_with_gaps
    assert "z-stream (ref" not in html  # the removed z-stream scorecard cell is gone


def test_full_gap_error_scorecard_not_pass():
    # An execution error must render ERROR in the scorecard, never PASS.
    data = {
        "type": "Full Gap Analysis",
        "baseline": "4.21.44", "target": "4.22.0-rc.5",
        "account_roles": {**_report("ERROR"),
                          "error_message": "git clone failed: fatal"},
    }
    html = generate_html_report(data)
    row = html.split("CHECK #15:")[1].split("</tr>")[0]
    assert "ERROR" in row
    assert "PASS" not in row
    assert "git clone failed" in row


# --- gap-account-roles.py exit behavior ----------------------------------------

def _run_main(monkeypatch, tmp_path, policies, meta, release=None,
              baseline="4.21.44", target="4.22.0-rc.5"):
    """Invoke gap-account-roles.main() with the MCC fetch and release lookup stubbed."""
    monkeypatch.setattr(gar, "resolve_gap_versions", lambda **k: (baseline, target))
    monkeypatch.setattr(gar, "collect_sts_policies", lambda ref="master": (policies, meta))
    monkeypatch.setattr(gar, "extract_release_required_actions",
                        lambda v, cloud="aws": release)
    monkeypatch.setattr(sys, "argv",
                        ["gap-account-roles.py", "--baseline", "4.21", "--target", "4.22",
                         "--report-dir", str(tmp_path)])
    monkeypatch.setenv("GAP_FULL_REPORT", "1")  # JSON + status only, skip HTML
    with pytest.raises(SystemExit) as exc:
        gar.main()
    import json
    status = json.loads((tmp_path / "status-check-15.json").read_text())
    return (exc.value.code or 0), status


def _ok_meta():
    return {"ref": "master", "path": "resources/sts",
            "url": "https://github.com/openshift/managed-cluster-config/tree/master/resources/sts",
            "minor_count": 2, "error": None}


def test_main_infra_failure_exits_1(monkeypatch, tmp_path):
    # A fetch failure (clone/checkout/sparse) must be an execution error, not SKIP.
    meta = {"ref": "master", "path": "resources/sts", "url": "u", "minor_count": 0,
            "error": "git clone failed: fatal: could not read"}
    code, status = _run_main(monkeypatch, tmp_path, None, meta)
    assert code == 1
    assert status["status"] == "ERROR"


def test_main_missing_target_minor_skips(monkeypatch, tmp_path):
    code, status = _run_main(monkeypatch, tmp_path,
                             {"4.21": _policies()["4.21"]}, _ok_meta())
    assert code == 0
    assert status["status"] == "SKIP"


def test_main_missing_baseline_minor_skips(monkeypatch, tmp_path):
    code, status = _run_main(monkeypatch, tmp_path,
                             {"4.22": _policies()["4.22"]}, _ok_meta())
    assert code == 0
    assert status["status"] == "SKIP"


def test_main_same_minor_zstream_skips(monkeypatch, tmp_path):
    # baseline and target share a minor -> no cross-minor role-policy diff -> SKIP.
    code, status = _run_main(monkeypatch, tmp_path, _policies(), _ok_meta(),
                             baseline="4.22.1", target="4.22.2")
    assert code == 0
    assert status["status"] == "SKIP"


def test_main_missing_permission_fails(monkeypatch, tmp_path):
    code, status = _run_main(monkeypatch, tmp_path, _policies(), _ok_meta())
    assert code == 1
    assert status["status"] == "FAIL"
    assert "0 missing" not in status["details"]["message"]


def test_main_no_gap_passes(monkeypatch, tmp_path):
    # Baseline already grants everything the target requires.
    policies = {"4.21": {"controlplane.json": {"ec2:*"}},
                "4.22": {"controlplane.json": {"ec2:DescribeInstances"}}}
    code, status = _run_main(monkeypatch, tmp_path, policies, _ok_meta())
    assert code == 0
    assert status["status"] == "PASS"


# --- combined-report wiring ----------------------------------------------------

def test_find_latest_reports_includes_account_roles(tmp_path):
    import json
    name = "gap-analysis-account-roles_4.21.44_to_4.22.0-rc.5_20260101_000000.json"
    (tmp_path / name).write_text(json.dumps(_report("PASS")))
    reports = generate_combined_report.find_latest_reports(
        "4.21.44", "4.22.0-rc.5", str(tmp_path))
    assert reports["account_roles"] is not None and reports["account_roles"].endswith(name)


def test_find_latest_reports_account_roles_absent(tmp_path):
    reports = generate_combined_report.find_latest_reports(
        "4.21.44", "4.22.0-rc.5", str(tmp_path))
    assert reports["account_roles"] is None
