"""The Duo YAML lint is deterministic and does not call GitLab."""

import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _checker():
    spec = importlib.util.spec_from_file_location(
        "check_duo_configs", ROOT / "scripts" / "check_duo_configs.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_duo_configs_pass():
    assert _checker().main() == 0


def test_plan_flow_accepts_issue_goal_and_opens_an_mr():
    doc = yaml.safe_load((ROOT / ".gitlab/duo/flows/plan.flow.yaml").read_text(encoding="utf-8"))
    assert doc["flow"]["entry_point"] == "plan_reader"
    assert doc["coding_environment"] == "none"
    reader = next(p for p in doc["prompts"] if p["prompt_id"] == "plan_reader_prompt")
    system = reader["prompt_template"]["system"]
    assert "Issue IID" in system and "Work item IID" in system
    writer = next(c for c in doc["components"] if c["name"] == "plan_writer")
    assert "create_merge_request" in writer["toolset"]
    assert "create_commit" in writer["toolset"]
    aliases = {item["as"] for item in writer["inputs"]}
    assert {"project_id", "goal", "issue_brief", "primary_branch", "agents_dot_md"} <= aliases


def test_ci_triage_covers_webhook_and_mention():
    doc = yaml.safe_load((ROOT / ".gitlab/duo/flows/ci-triage.flow.yaml").read_text(encoding="utf-8"))
    assert doc["flow"]["entry_point"] == "ci_reader"
    system = next(p for p in doc["prompts"] if p["prompt_id"] == "ci_reader_prompt")["prompt_template"]["system"]
    assert "object_attributes.id" in system
    assert "Pipeline ID" in system
    report = next(p for p in doc["prompts"] if p["prompt_id"] == "ci_reporter_prompt")["prompt_template"]["system"]
    assert "CI triage: BLOCKING" in report and "NON-BLOCKING" in report
    assert "test:whisper-smoke" in report


def test_catalog_items_are_public_and_match_the_paste_files():
    checker = _checker()
    for name in ("plan", "ci-triage"):
        wrapped = yaml.safe_load((ROOT / "flows" / f"{name}.yml").read_text(encoding="utf-8"))
        source = yaml.safe_load((ROOT / ".gitlab/duo/flows" / f"{name}.flow.yaml").read_text(encoding="utf-8"))
        assert wrapped["public"] is True
        assert wrapped["definition"] == source
        # The wrapper is catalog metadata. The flow editor rejects it as a flow.
        assert any("version" in err for err in checker.check_flow_doc(wrapped))
    agent = yaml.safe_load((ROOT / "agents" / "clip-quality.yml").read_text(encoding="utf-8"))
    assert agent["public"] is True
    assert agent["name"] == "Clip Quality"
    assert "Clip Quality: SHIP" in agent["system_prompt"]


def test_unknown_tool_is_rejected():
    errs = _checker().check_flow_doc({
        "version": "v1",
        "environment": "ambient",
        "components": [{
            "name": "only",
            "type": "AgentComponent",
            "prompt_id": "p",
            "toolset": ["not_a_real_tool"],
        }],
        "prompts": [{
            "prompt_id": "p",
            "unit_primitives": [],
            "prompt_template": {"system": "Stop.", "user": "{{ goal }}", "placeholder": "history"},
        }],
        "routers": [{"from": "only", "to": "end"}],
        "flow": {"entry_point": "only"},
    })
    assert any("not_a_real_tool" in err for err in errs)
