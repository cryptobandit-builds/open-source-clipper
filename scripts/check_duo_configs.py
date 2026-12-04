#!/usr/bin/env python3
"""Static checks for the GitLab Duo Agent Platform files and CI config (run in `lint:configs`).

Catches the common custom-flow mistakes listed in the GitLab Flow Registry v1 docs:
unsupported top-level keys, missing `unit_primitives`/`placeholder`, routers pointing at
unknown components, `{{ }}` in system prompts, and input aliases that don't match placeholders.
This is a local lint, not GitLab's real schema validation.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_TOP = {"name", "description", "product_group"}
COMPONENT_TYPES = {"AgentComponent", "OneOffComponent", "DeterministicStepComponent", "HumanInputComponent"}
# Snake_case names from https://docs.gitlab.com/user/duo_agent_platform/agents/tools/
# (web UI and IDE). A string not in this set is a typo the flow editor will reject.
KNOWN_TOOLS = {
    "add_merge_request_reviewers", "add_new_task", "build_review_merge_request_context", "ci_linter",
    "confirm_vulnerability", "create_branch", "create_commit", "create_epic", "create_file_with_contents",
    "create_issue", "create_issue_note", "create_merge_request", "create_merge_request_diff_note",
    "create_merge_request_note", "create_plan", "create_vulnerability_issue", "create_work_item",
    "create_work_item_note", "dismiss_vulnerability", "edit_file", "extract_lines_from_text", "find_files",
    "get_commit", "get_commit_comments", "get_commit_diff", "get_current_user", "get_downstream_pipelines",
    "get_epic", "get_epic_note", "get_failing_bridge_jobs", "get_issue", "get_issue_note", "get_job_logs",
    "get_merge_request", "get_pipeline_errors", "get_pipeline_failing_jobs", "get_plan", "get_project",
    "get_repository_file", "get_repository_files", "get_security_finding_details", "get_session_context",
    "get_vulnerability_details", "get_wiki_page", "get_work_item", "get_work_item_notes",
    "get_work_item_statuses", "gitlab_api_get", "gitlab_blob_search", "gitlab_commit_search",
    "gitlab_documentation_search", "gitlab_graphql", "gitlab_group_project_search", "gitlab_issue_search",
    "gitlab_merge_request_search", "gitlab_milestone_search", "gitlab_note_search", "gitlab__user_search",
    "gitlab_wiki_blob_search", "grep", "link_vulnerability_to_issue", "link_vulnerability_to_merge_request",
    "list_all_merge_request_notes", "list_commits", "list_dir", "list_epic_notes", "list_epics",
    "list_group_audit_events", "list_instance_audit_events", "list_issue_notes", "list_issues",
    "list_merge_request_diffs", "list_mr_discussions", "list_project_audit_events", "list_repository_tree",
    "list_security_findings", "list_vulnerabilities", "list_work_items", "mkdir", "notify_me_when",
    "post_sast_fp_analysis_to_gitlab", "read_file", "read_files", "remove_task", "reply_to_discussion",
    "revert_to_detected_vulnerability", "run_command", "run_git_command", "run_glql_query", "run_tests",
    "set_discussion_resolved", "set_task_status", "submit_mr_review", "update_epic", "update_issue",
    "update_merge_request", "update_task_description", "update_vulnerability_severity", "update_work_item",
}


def _tool_name(entry) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and len(entry) == 1:
        return next(iter(entry))
    return ""


def check_flow_doc(doc: dict, *, label: str = "flow") -> list[str]:
    errs: list[str] = []
    if not isinstance(doc, dict):
        return [f"{label}: expected a mapping"]
    if str(doc.get("version")) != "v1":
        errs.append("version must be v1")
    if doc.get("environment") != "ambient":
        errs.append("custom flows support only environment: ambient")
    if doc.get("coding_environment", "full") not in {"full", "none"}:
        errs.append("coding_environment must be full or none")
    for key in FORBIDDEN_TOP & set(doc):
        errs.append(f"top-level '{key}' is rejected by custom flows")
    comps = {c["name"]: c for c in doc.get("components", [])}
    prompts = {p["prompt_id"]: p for p in doc.get("prompts", []) or []}
    for name, c in comps.items():
        if re.search(r"[:.]", name):
            errs.append(f"component name {name!r} must not contain ':' or '.'")
        if c.get("type") not in COMPONENT_TYPES:
            errs.append(f"{name}: unknown type {c.get('type')!r}")
        if any(k in c for k in ("response_schema_id", "response_schema_version")):
            errs.append(f"{name}: response_schema_* is not supported in custom flows")
        if c.get("type") in {"AgentComponent", "OneOffComponent"} and "prompt_version" not in c:
            p = prompts.get(c.get("prompt_id"))
            if not p:
                errs.append(f"{name}: inline prompt {c.get('prompt_id')!r} not defined")
                continue
            if "model" in p:
                errs.append(f"prompt {p['prompt_id']}: 'model' is not supported")
            if p.get("unit_primitives") is None:
                errs.append(f"prompt {p['prompt_id']}: add unit_primitives: []")
            tmpl = p.get("prompt_template", {})
            if tmpl.get("placeholder") != "history":
                errs.append(f"prompt {p['prompt_id']}: add placeholder: history")
            if "{{" in tmpl.get("system", ""):
                errs.append(f"prompt {p['prompt_id']}: '{{{{' in system prompt breaks Jinja rendering")
            if "stop" in (p.get("params") or {}):
                errs.append(f"prompt {p['prompt_id']}: params.stop is not supported")
            aliases = set()
            for inp in c.get("inputs", ["context:goal"]):
                aliases.add(inp["as"] if isinstance(inp, dict) else inp.split(":")[-1].split(".")[-1])
            used = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", tmpl.get("user", "")))
            for missing in sorted(used - aliases):
                errs.append(f"{name}: placeholder {{{{ {missing} }}}} has no matching input alias")
        if c.get("type") == "AgentComponent" and "toolset" in c and not c["toolset"]:
            errs.append(f"{name}: empty toolset")
        for entry in c.get("toolset") or []:
            tool = _tool_name(entry)
            if tool not in KNOWN_TOOLS:
                errs.append(f"{name}: unknown tool {entry!r}")
    targets = set(comps) | {"end", "abort"}
    for r in doc.get("routers", []):
        if r.get("from") not in comps:
            errs.append(f"router from unknown component {r.get('from')!r}")
        dests = [r["to"]] if "to" in r else list((r.get("condition") or {}).get("routes", {}).values())
        errs += [f"router to unknown component {d!r}" for d in dests if d not in targets]
    entry = (doc.get("flow") or {}).get("entry_point")
    if entry not in comps:
        errs.append(f"flow.entry_point {entry!r} is not a component")
    return errs


def check_flow(path: Path) -> list[str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return check_flow_doc(doc, label=path.name)


def check_catalog_flow(path: Path) -> list[str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    errs: list[str] = []
    name = str(doc.get("name") or "")
    if not 3 <= len(name) <= 255:
        errs.append("catalog name must be 3-255 characters")
    description = str(doc.get("description") or "")
    if not description or len(description) > 1024:
        errs.append("catalog description must be 1-1024 characters")
    if doc.get("public") is not True:
        errs.append("catalog public must be true so judges can find the flow")
    errs += [f"definition: {e}" for e in check_flow_doc(doc.get("definition"), label=path.name)]
    sibling = ROOT / ".gitlab/duo/flows" / f"{path.stem}.flow.yaml"
    if not sibling.exists():
        errs.append(f"missing source flow {sibling.relative_to(ROOT)}")
    else:
        src = yaml.safe_load(sibling.read_text(encoding="utf-8"))
        if src != doc.get("definition"):
            errs.append("definition does not match .gitlab/duo/flows source")
    return errs


def _fenced_text(path: Path) -> str:
    match = re.search(r"```text\n(.*?)```", path.read_text(encoding="utf-8"), re.DOTALL)
    return match.group(1).strip() if match else ""


def check_catalog_agent(path: Path) -> list[str]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    errs: list[str] = []
    name = str(doc.get("name") or "")
    if not 3 <= len(name) <= 255:
        errs.append("catalog name must be 3-255 characters")
    description = str(doc.get("description") or "")
    if not description or len(description) > 1024:
        errs.append("catalog description must be 1-1024 characters")
    if doc.get("public") is not True:
        errs.append("catalog public must be true so judges can find the agent")
    prompt = str(doc.get("system_prompt") or "").strip()
    if not prompt:
        errs.append("system_prompt is required")
    for tool in doc.get("tools") or []:
        if tool not in KNOWN_TOOLS:
            errs.append(f"unknown tool {tool!r}")
    sibling = ROOT / ".gitlab/duo/agents" / f"{path.stem}.agent.md"
    if not sibling.exists():
        errs.append(f"missing chat copy {sibling.relative_to(ROOT)}")
    elif _fenced_text(sibling) != prompt:
        errs.append("system_prompt does not match the fenced prompt in .gitlab/duo/agents")
    return errs


def check_subagent(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    if not m:
        return ["missing YAML front matter"]
    meta = yaml.safe_load(m.group(1)) or {}
    errs = [] if meta.get("description") else ["front matter needs description"]
    if len(str(meta.get("name", path.stem))) > 64:
        errs.append("name longer than 64 characters")
    if not m.group(2).strip():
        errs.append("empty prompt body")
    return errs


def main() -> int:
    failures = 0
    checks = [(p, check_flow) for p in sorted((ROOT / ".gitlab/duo/flows").glob("*.yaml"))]
    checks += [(p, check_catalog_flow) for p in sorted((ROOT / "flows").glob("*.yml"))]
    checks += [(p, check_catalog_agent) for p in sorted((ROOT / "agents").glob("*.yml"))]
    checks += [(p, check_subagent) for p in sorted((ROOT / ".agents/agents").glob("*.md"))]
    for path, fn in checks:
        errs = fn(path)
        failures += bool(errs)
        print(f"{'OK  ' if not errs else 'FAIL'} {path.relative_to(ROOT)}")
        for e in errs:
            print(f"     - {e}")
    for plain in (".gitlab-ci.yml", ".gitlab/duo/agent-config.yml", ".gitlab/duo/mr-review-instructions.yaml"):
        try:
            yaml.safe_load((ROOT / plain).read_text(encoding="utf-8"))
            print(f"OK   {plain} (parses)")
        except (OSError, yaml.YAMLError) as e:
            failures += 1
            print(f"FAIL {plain}: {e}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
