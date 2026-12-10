"""Offline regression tests for the workflow step resolver.

`gap-all.sh` cannot run a single check unless `scripts/run-workflow.py` can parse
the workflow YAML, the `rosa-gap-analysis-checks` chain, and every ref YAML in the
step registry. A broken registry file (an unresolved merge conflict, bad
indentation, a renamed ref) therefore fails every nightly periodic before the first
check starts, and `make lint` does not catch it: `hack/verify.sh` only greps the
chain for the feature-gates ordering rule.

These tests drive the real resolver (`scripts/run-workflow.py`, imported in
conftest) against the real registry, including its `main()` entry point with the
same argument shape `gap-all.sh` uses. They read YAML only -- no step, no
`commands.sh`, and no network call is ever executed.
"""

import sys
from pathlib import Path

import pytest
import yaml
from tests.conftest import ROOT, run_workflow

REGISTRY = ROOT / "ci-operator" / "step-registry" / "rosa" / "gap-analysis"
WORKFLOWS = sorted(REGISTRY.glob("*/*-workflow.yaml"))
PHASES = ("pre", "test", "post")

# The checks chain, spelled out independently of the YAML so that a reordered or
# dropped step is a test failure rather than a silently updated expectation.
EXPECTED_CHECK_REFS = [
    "rosa-gap-analysis-aws-sts",
    "rosa-gap-analysis-gcp-wif",
    "rosa-gap-analysis-ocp-gate-ack",
    "rosa-gap-analysis-versions-channels",
    "rosa-gap-analysis-ocm-version-gate",
    "rosa-gap-analysis-api-resources",
    "rosa-gap-analysis-critical-alerts-diff",
    "rosa-gap-analysis-cluster-install",
    "rosa-gap-analysis-e2e-validation",
    "rosa-gap-analysis-upgrade-e2e",
    "rosa-gap-analysis-release-notes",
    "rosa-gap-analysis-account-roles",
    "rosa-gap-analysis-feature-gates",
]


@pytest.fixture(scope="module")
def registry_index():
    """``(refs, chains)`` built once from the real step registry."""
    return run_workflow.build_index(str(REGISTRY))


def _workflow_steps(path):
    return (yaml.safe_load(path.read_text()) or {}).get("workflow", {}).get("steps") or {}


def test_workflows_discovered():
    """Pin the workflow set so a rename cannot empty the parametrized tests below."""
    assert {path.stem for path in WORKFLOWS} == {
        "rosa-gap-analysis-aggregated-workflow",
        "rosa-gap-analysis-independent-workflow",
    }


def test_registry_yaml_files_all_parse():
    """Every registry YAML must be loadable -- conflict markers break the resolver."""
    paths = sorted(REGISTRY.rglob("*.yaml"))
    assert paths, f"no registry YAML found under {REGISTRY}"
    for path in paths:
        try:
            yaml.safe_load(path.read_text())
        except yaml.YAMLError as exc:
            pytest.fail(f"{path.relative_to(ROOT)} is not valid YAML: {exc}")


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.stem)
def test_workflow_refs_and_chains_resolve(workflow, registry_index):
    """Every pre/test/post entry of each workflow resolves in the registry index.

    Covers the standalone lifecycle refs (setup, ocm-auth, resolve-versions,
    report, cleanup) that the resolver's own output deliberately skips.
    """
    refs, chains = registry_index
    entries = [entry for phase in PHASES for entry in (_workflow_steps(workflow).get(phase) or [])]
    assert entries, f"{workflow.name} declares no pre/test/post steps"

    for entry in entries:
        if "ref" in entry:
            name = entry["ref"]
            assert name in refs, f"{workflow.name}: ref '{name}' not found in registry"
            assert Path(refs[name]).is_file(), f"ref '{name}' points at a missing commands script"
        elif "chain" in entry:
            name = entry["chain"]
            assert name in chains, f"{workflow.name}: chain '{name}' not found in registry"
            for ref in run_workflow.expand(chains[name], chains):
                assert ref in refs, f"chain '{name}': ref '{ref}' not found in registry"
                assert Path(refs[ref]).is_file(), f"ref '{ref}' points at a missing commands script"


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.stem)
def test_resolver_main_emits_the_plan_gap_all_consumes(workflow, monkeypatch, capsys):
    """Drive the real entry point the way `gap-all.sh` does and check its output.

    `scripts/gap-all.sh` runs ``run-workflow.py <workflow>`` with no ``--registry``
    and splits each line on a tab, so this exercises the default registry
    derivation and the output contract, not just the helper functions.
    """
    monkeypatch.setattr(sys, "argv", ["run-workflow.py", str(workflow)])
    run_workflow.main()

    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()

    resolved = []
    for line in lines:
        fields = line.split("\t")
        assert len(fields) == 2, f"expected '<ref>\\t<commands path>', got {line!r}"
        ref, commands = fields
        assert Path(commands).is_file(), f"ref '{ref}' points at a missing commands script: {commands}"
        resolved.append(ref)

    assert resolved == EXPECTED_CHECK_REFS, "resolved check order changed"
    assert resolved[-1] == "rosa-gap-analysis-feature-gates", "feature gates must run last"
