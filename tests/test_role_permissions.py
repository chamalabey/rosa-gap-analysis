"""Unit tests for Account Role Permission validation (Check #14).

Covers the deterministic comparison core of scripts/lib/role_permissions.py
(release-image mapping, wildcard-aware permission matching, minor ordering, and
the per-role upgrade permission-gap comparison), plus report rendering and the
combined-report wiring.
"""

import json

import role_permissions as rp
from reporters import generate_html_report
from tests.conftest import generate_combined_report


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


def test_compare_upgrade_newest_source_first():
    res = rp.compare_upgrade_permissions(_policies(), "4.22")
    assert [r["minor"] for r in res] == ["4.21", "4.16"]  # newest upgrade-from first


def _actions(entry_list):
    """Extract the action strings from a missing_roles entry list."""
    return [e["action"] for e in entry_list]


def test_compare_upgrade_catches_controlplane_gap():
    res = {r["minor"]: r for r in rp.compare_upgrade_permissions(_policies(), "4.22")}
    # 4.21 → 4.22: only the new ELB action missing on controlplane.
    assert _actions(res["4.21"]["missing_roles"]["controlplane.json"]) == \
        ["elasticloadbalancing:DescribeTargetGroupAttributes"]
    assert res["4.21"]["missing_count"] == 1
    # No release data → required_by_release is None (unknown).
    assert res["4.21"]["missing_roles"]["controlplane.json"][0]["required_by_release"] is None


def test_compare_upgrade_older_source_more_gaps_and_new_role():
    res = {r["minor"]: r for r in rp.compare_upgrade_permissions(_policies(), "4.22")}
    # 4.16 → 4.22: controlplane ELB + installer OIDC missing; newrole.json is new.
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
    res = {r["minor"]: r for r in
           rp.compare_upgrade_permissions(_policies(), "4.22", release_required=release)}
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


def test_compare_upgrade_respects_source_filter():
    # Only the supported source (4.21) is compared, even though 4.16/4.20 have policies.
    res = rp.compare_upgrade_permissions(_policies(), "4.22", source_minors=["4.21"])
    assert [r["minor"] for r in res] == ["4.21"]


def test_compare_upgrade_source_filter_drops_missing_and_same_minor():
    # Sources without policies or not below target are ignored.
    res = rp.compare_upgrade_permissions(
        _policies(), "4.22", source_minors=["4.21", "4.99", "4.22", "5.0"])
    assert [r["minor"] for r in res] == ["4.21"]


# --- _cincinnati_source_minors (direct upgrade edges only) ---------------------

class _FakeResp:
    def __init__(self, payload):
        self._payload = payload
    def read(self):
        return self._payload
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def test_cincinnati_source_minors_direct_only(monkeypatch):
    # Graph: 4.20.1 -> 4.21.1 -> 4.22.1 (no direct 4.20 -> 4.22 edge).
    graph = {
        "nodes": [{"version": "4.20.1"}, {"version": "4.21.1"}, {"version": "4.22.1"}],
        "edges": [[0, 1], [1, 2]],
    }
    monkeypatch.setattr(rp.urllib.request, "urlopen",
                        lambda *a, **k: _FakeResp(json.dumps(graph).encode()))
    # Only the direct edge into 4.22 counts: 4.21 (with its z-stream version).
    # The multi-hop origin 4.20 is excluded.
    assert rp._cincinnati_source_minors("stable-4.22", "4.22") == {"4.21": {"4.21.1"}}


def test_cincinnati_source_minors_none_on_error(monkeypatch):
    def boom(*a, **k):
        raise OSError("network down")
    monkeypatch.setattr(rp.urllib.request, "urlopen", boom)
    assert rp._cincinnati_source_minors("stable-4.22", "4.22") is None


# --- supported_upgrade_source_minors (Cincinnati) ------------------------------

def test_supported_sources_from_cincinnati(monkeypatch):
    # Even target → eus channel also queried; only cross-minor sources below target kept.
    def fake(channel, target_minor, arch="amd64"):
        return {"4.21": {"4.21.5"}} if "stable" in channel else {}
    monkeypatch.setattr(rp, "_cincinnati_source_minors", fake)
    minors, meta = rp.supported_upgrade_source_minors("4.22")
    assert minors == ["4.21"]
    assert meta["method"] == "cincinnati"
    assert "eus-4.22" in meta["channels"]  # 4.22 is even/EUS
    assert meta["source_versions"] == {"4.21": ["4.21.5"]}  # z-stream-granular labeling


def test_supported_sources_newest_first(monkeypatch):
    monkeypatch.setattr(rp, "_cincinnati_source_minors",
                        lambda c, t, arch="amd64": {"4.20": {"4.20.9"}, "4.21": {"4.21.3"}})
    minors, meta = rp.supported_upgrade_source_minors("4.22")
    assert minors == ["4.21", "4.20"]  # newest upgrade-from first
    assert meta["source_versions"]["4.21"] == ["4.21.3"]


def test_supported_sources_fallback_when_cincinnati_down(monkeypatch):
    monkeypatch.setattr(rp, "_cincinnati_source_minors", lambda c, t, arch="amd64": None)
    minors, meta = rp.supported_upgrade_source_minors("4.22")
    assert minors == ["4.21"]  # previous minor fallback
    assert meta["method"] == "fallback-previous-minor"
    assert meta["error"]


# --- report rendering ----------------------------------------------------------

def _report(result, sources=None, total_missing=0, with_gaps=0):
    sources = sources or []
    return {
        "type": "Account Role Permission Validation",
        "baseline": "4.21.44", "target": "4.22.0-rc.5", "target_minor": "4.22",
        "ref": "master", "timestamp": "2026-12-09T00:00:00",
        "validation_result": result,
        "summary": {"source_count": len(sources), "sources_with_gaps": with_gaps,
                    "total_missing": total_missing, "zstream_added": 0,
                    "differences_count": total_missing,
                    "release_required": total_missing, "policy_only": 0,
                    "release_check_available": True},
        "sources": sources,
        "source": {"ref": "master", "path": "resources/sts",
                   "url": "https://github.com/openshift/managed-cluster-config/tree/master/resources/sts",
                   "minor_count": len(sources) + 1, "error": None},
        "upgrade_sources": {"method": "cincinnati",
                            "channels": ["stable-4.22", "fast-4.22", "candidate-4.22", "eus-4.22"],
                            "supported_minors": [s["minor"] for s in sources],
                            "source_versions": {s["minor"]: [s["minor"] + ".5"] for s in sources},
                            "missing_policy_minors": [], "error": None},
        "release_check": {"available": True, "action_count": 79},
        "zstream": {"available": True, "minor": "4.22",
                    "first_commit": {"sha": "abc123", "date": "2026-01-05", "subject": "init"},
                    "added_roles": {}, "new_roles": [], "added_count": 0, "error": None},
    }


def test_render_fail_report_lists_missing():
    sources = [{"minor": "4.16", "missing_count": 1, "new_roles": [],
                "release_required_count": 0, "policy_only_count": 1,
                "missing_roles": {"sts_instance_controlplane_permission_policy.json":
                                  [{"action": "elasticloadbalancing:DescribeTargetGroupAttributes",
                                    "required_by_release": False}]}}]
    html = generate_html_report(_report("FAIL", sources, total_missing=1, with_gaps=1))
    assert "CHECK #14" in html
    assert "elasticloadbalancing:DescribeTargetGroupAttributes" in html
    assert "policy-curated" in html  # annotation badge rendered
    assert "FAIL" in html


def test_render_pass_report():
    html = generate_html_report(_report("PASS", [{"minor": "4.21", "missing_count": 0,
                                                  "release_required_count": 0, "policy_only_count": 0,
                                                  "missing_roles": {}, "new_roles": []}]))
    assert "CHECK #14" in html and "PASS" in html


def test_render_skip_report():
    data = _report("SKIP")
    data["note"] = "no STS policies for target minor 4.22"
    assert "SKIP" in generate_html_report(data)


def test_render_zstream_section():
    data = _report("FAIL", [], total_missing=0)
    data["summary"]["zstream_added"] = 1
    data["summary"]["differences_count"] = 1
    data["zstream"] = {
        "available": True, "minor": "4.22",
        "first_commit": {"sha": "abc123", "date": "2026-01-05", "subject": "init"},
        "added_roles": {"sts_instance_controlplane_permission_policy.json":
                        [{"action": "elasticloadbalancing:DescribeTargetGroupAttributes",
                          "required_by_release": False}]},
        "new_roles": [], "added_count": 1, "error": None}
    html = generate_html_report(data)
    assert "Z-stream drift within 4.22" in html
    assert "elasticloadbalancing:DescribeTargetGroupAttributes" in html


# --- combined-report wiring ----------------------------------------------------

def test_find_latest_reports_includes_account_roles(tmp_path):
    name = "gap-analysis-account-roles_4.21.44_to_4.22.0-rc.5_20260101_000000.json"
    (tmp_path / name).write_text(json.dumps(_report("PASS")))
    reports = generate_combined_report.find_latest_reports(
        "4.21.44", "4.22.0-rc.5", str(tmp_path))
    assert reports["account_roles"] is not None and reports["account_roles"].endswith(name)


def test_find_latest_reports_account_roles_absent(tmp_path):
    reports = generate_combined_report.find_latest_reports(
        "4.21.44", "4.22.0-rc.5", str(tmp_path))
    assert reports["account_roles"] is None
