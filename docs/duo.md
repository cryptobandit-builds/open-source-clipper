# GitLab Duo Agent Platform — flows and agents

Path B submission for the GitLab Transcend hackathon, filed under the alias **cryptobandit**. Judges run these on the mirrored
project (project id **87486156**).

A YAML file in the git repo does **not** register a flow or an agent. GitLab stores the
live item in the AI Catalog. This page is the click path. The files are what you paste,
or what the catalog-sync component publishes after a tag.

Checked against GitLab docs on 13 October 2026:

- [Custom flows](https://docs.gitlab.com/user/duo_agent_platform/flows/custom/)
- [Custom flow YAML schema](https://docs.gitlab.com/user/duo_agent_platform/flows/custom_flows_schema/)
- [Flow Registry v1](https://docs.gitlab.com/user/duo_agent_platform/flows/claude-edit-v1-flow-registry/)
- [Triggers](https://docs.gitlab.com/user/duo_agent_platform/triggers/)
- [Custom agents](https://docs.gitlab.com/user/duo_agent_platform/agents/custom/)
- [Agent tools](https://docs.gitlab.com/user/duo_agent_platform/agents/tools/)
- [AI Catalog](https://docs.gitlab.com/user/duo_agent_platform/ai_catalog/)
- [AGENTS.md](https://docs.gitlab.com/user/duo_agent_platform/customize/agents_md/)
- [AI Catalog Sync component](https://gitlab.com/components/ai-catalog) (tag `0.0.32`)

## Where each file lives

| Path | What GitLab does with it |
|---|---|
| `.gitlab/duo/flows/*.flow.yaml` | Flow Registry v1 YAML. Paste this into **AI > Flows > New flow**. No top-level `name` or `description` (custom flows reject those). |
| `flows/*.yml` | Catalog wrapper: `name`, `description`, `public: true`, and a `definition` that matches the `.flow.yaml`. The [catalog-sync component](https://gitlab.com/components/ai-catalog) reads the `flows/` directory on a tag pipeline. Do not paste a wrapper into the flow editor. |
| `agents/*.yml` | Catalog agent: `name`, `description`, `public: true`, `system_prompt`, `tools`. Same component, `agents/` directory. |
| `.gitlab/duo/agents/*.agent.md` | The same prompt, laid out for the **New agent** form. |
| `AGENTS.md` | Project rules. Custom flows only see it when a component inputs `context:inputs.user_rule`. Plan and CI triage do. Foundational flows and Duo Chat pick it up on their own. |
| `.gitlab/duo/agent-config.yml` | Image and setup for flows that run in CI/CD. Read **only from the default branch**. |
| `.gitlab/duo/mr-review-instructions.yaml` | Extra rules for the foundational Code Review Flow. |
| `.agents/agents/*.md` | Workspace subagents for the Developer Flow. Not the same as a catalog agent. |

`public: true` means anyone on the instance can view the item and a Maintainer can enable
it in a project that meets the prerequisites. Private items stay inside the managing
project. Restricted items stay inside the top-level group and cannot be created from
**Explore > AI Catalog**.

Custom flows build their own agents from the YAML. A flow cannot call the Clip Quality
catalog agent. That is why the review instructions are in the agent prompt, and the
automated golden check stays in `.gitlab/duo/flows/clip-qa.flow.yaml`.

## What you still have to click

Nothing in this repository turns the items on. A Maintainer (or Owner) of the showcase
project does the steps in [UI checklist](#ui-checklist). You need the Developer role to
*run* a flow after that.

Expected service-account usernames, after enable, in the top-level group **GitLab AI
Hackathon** (id **121124982**):

| Item | Likely username |
|---|---|
| Plan | `ai-plan-gitlab-ai-hackathon` |
| CI triage | `ai-ci-triage-gitlab-ai-hackathon` |

GitLab shows the real username on the flow page. If it differs, use the one on the page.
The pattern is `ai-<flow-slug>-<group-slug>`.

## Plan flow

Turns a clip-request issue into `docs/plans/issue-<IID>.md` on branch
`duo/plan-issue-<IID>`, opens a merge request, and comments the link on the issue.
It does not change product code, tests, or the golden plan.

- Paste file: [`.gitlab/duo/flows/plan.flow.yaml`](../.gitlab/duo/flows/plan.flow.yaml)
- Catalog wrapper: [`flows/plan.yml`](../flows/plan.yml) (`public: true`)
- Display name: **Plan**
- Description: `Turns a clip-request issue into a plan file and opens a merge request. Does not change product code.`
- Visibility: **Public**
- Triggers: **Mention**, **Assign**
- Goal (both events): `Turn this clip-request issue into a plan and open a merge request. Do not change product code.`

Mention passes `Input: <comment>` plus `Context: {Issue IID: N}` (or a work item IID).
Assign passes the IID. The flow accepts either, including a bare number.

Two components: `plan_reader` (small model, reads the issue and the clip policy) then
`plan_writer` (opens the branch, commits the plan, opens the MR, posts `Plan: <url>`).
`coding_environment: none` — it uses GitLab API tools, not a local checkout.
`AGENTS.md` arrives as `context:inputs.user_rule`.

### Run it

1. Finish the [UI checklist](#ui-checklist) for **Plan**.
2. Open a new issue in the showcase project. Title: `Clip the sample talk into three Shorts`. Body:

```text
Source: tests/fixtures/sample_talk.mp4 (I generated this file; I own it).
I want three vertical clips, 30-45 seconds, captions burned in, YouTube and TikTok sidecars.
Audience note: Austin, ages 25-34. No YouTube download. Do not change the public demo.
```

3. Either assign **Plan**'s service account, or comment:

```text
@ai-plan-gitlab-ai-hackathon plan this clip request
```

4. Open **AI > Flows**, select **Plan**, and open the session. When it finishes, the issue
   has a note that starts with `Plan:` and a link to a merge request
   `docs: clip plan for issue #<IID>`. The MR contains only `docs/plans/issue-<IID>.md`.

The service account is a Developer. `duo/plan-issue-*` is a new branch, so protected
`main` does not need a force-push exception. If the branch create fails, a push rule is
blocking the service account: **Settings > Repository > Push rules**, or the protected
branch list if every branch is protected.

## CI triage flow

Reads a failed pipeline, classifies each failed job, and posts one note. It does not
push a fix. `test:whisper-smoke` alone is `NON-BLOCKING` (that job is `allow_failure`).
`test:golden-clips`, lint, unit, image build, and staging are `BLOCKING`. Secret values
are redacted.

- Paste file: [`.gitlab/duo/flows/ci-triage.flow.yaml`](../.gitlab/duo/flows/ci-triage.flow.yaml)
- Catalog wrapper: [`flows/ci-triage.yml`](../flows/ci-triage.yml) (`public: true`)
- Display name: **CI triage**
- Description: `Classifies a failed pipeline and posts one triage note on the merge request or a new issue. Does not push a fix.`
- Visibility: **Public**
- Trigger: **Pipeline events**, **Run when: Failed**
- Optional second trigger, so a judge can point at an existing failed pipeline: **Mention**
- Goal: `Triage the failed jobs. Post one note. Do not push commits or repeat secrets.`

A pipeline event's goal is the webhook payload (`object_attributes.id`, and
`merge_request.iid` when the pipeline belongs to an MR). A mention can carry a bare
pipeline id, a `/pipelines/<id>` URL, or `Pipeline ID: N`. The note goes on the merge
request when there is one. Otherwise the flow opens (or updates) an issue titled
`CI triage: pipeline <id>`.

### Run it

1. Finish the [UI checklist](#ui-checklist) for **CI triage**, with the Failed pipeline trigger.
2. Open a merge request whose pipeline fails a blocking job (for example a ruff finding).
   The flow runs as the pipeline's human user plus the service account. A bot push does
   not start it.
3. Or, on any issue or merge request, comment with a real failed pipeline:

```text
@ai-ci-triage-gitlab-ai-hackathon Pipeline ID: 12345678
```

4. The note starts with `CI triage: BLOCKING` or `CI triage: NON-BLOCKING`.

`coding_environment: none`, so this flow does not install ffmpeg. Job logs still come
from the GitLab API. The gateway keeps about the last 150 KiB of a job log.

## Clip Quality agent

Chat agent. It reviews one merge request and answers `Clip Quality: SHIP`, `REVISE`, or
`BLOCK`. Policy, caption sidecars, cut quality, golden-plan drift, and `PUBLIC_DEMO`
guards. It posts a note only when you ask. No trigger exists for a custom agent; triggers
belong to flows.

- Catalog file: [`agents/clip-quality.yml`](../agents/clip-quality.yml) (`public: true`)
- Form copy: [`.gitlab/duo/agents/clip-quality.agent.md`](../.gitlab/duo/agents/clip-quality.agent.md)
- Display name: **Clip Quality**
- Description: `Reviews a merge request for clip policy, caption sidecars, golden-plan drift, and public-demo safety.`
- Visibility: **Public**
- Tools (all available in the web UI): Get Merge Request, List Merge Request Diffs, Get Repository File, Get Repository Files, List Repository Tree, Get Pipeline Errors, Get Job Logs, List All Merge Request Notes, Create Merge Request Note

The automated golden-check flow is still **Clip-QA** (`.gitlab/duo/flows/clip-qa.flow.yaml`),
triggered by **Assign reviewer** or **Mention**. Clip Quality does not replace it.

### Run it

1. Create and enable the agent ([UI checklist](#ui-checklist)).
2. Open a merge request.
3. On the GitLab Duo sidebar, select **Add new chat**.
4. Select **Clip Quality**.
5. Ask: `Review this merge request. Verdict first.`
6. The first line is `Clip Quality: SHIP`, `Clip Quality: REVISE`, or `Clip Quality: BLOCK`.

IDE-only tools (Read File, Run Command) are intentionally left off so this works in the
web UI. In VS Code or JetBrains, the same agent is under the GitLab Duo Agent Platform
panel, **Chat**, **New chat**.

## Other flows already in the repo

| Flow | Paste file | What a judge sees |
|---|---|---|
| Clip-QA | `.gitlab/duo/flows/clip-qa.flow.yaml` | One MR note: `Clip-QA verdict: PASS`, `INTENTIONAL DRIFT`, or `REGRESSION`. Runs `scripts/golden_check.py` and `pytest`. |
| Test-Writer | `.gitlab/duo/flows/test-writer.flow.yaml` | Pushes pytest files onto the MR branch and comments the pytest summary. |
| Release-notes | `.gitlab/duo/flows/release-notes.flow.yaml` | Opens a CHANGELOG merge request since the last tag. |

Same create-and-enable clicks as Plan. Clip-QA and Test-Writer use
`coding_environment: full`, so they need `.gitlab/duo/agent-config.yml` on the default
branch (it is already there) and a runner. Release-notes is API-only, like Plan.

## Optional: publish with catalog-sync

Use this when you want a tag pipeline to create the catalog items. Enabling and
attaching triggers is still a UI step unless the token is a Maintainer of the top-level
group.

1. **Settings > Access tokens**. Create a project access token, role **Maintainer**, scope `api`.
2. **Settings > CI/CD > Variables**. Add `CATALOG_SYNC_TOKEN`, masked. Protected is fine if the tag is on a protected branch.
3. Add this include to `.gitlab-ci.yml` only after that variable exists. `enable_in_project` stays `false` so the job does not need a group Maintainer token. Top-level group id, if you later flip it to `true` with a group token, is **121124982**.

```yaml
include:
  - component: $CI_SERVER_HOST/components/ai-catalog/catalog-sync@0.0.32
    inputs:
      agent_directory: "agents"
      flow_directory: "flows"
      enable_in_project: "false"
      public: "true"
```

4. Merge to the default branch, then tag and push (`git tag v0.2.0-duo && git push origin v0.2.0-duo`). The component validates on the pipeline and syncs on the tag. It writes `.ai-catalog-mapping.json` back to the default branch.
5. Enable each new item and add triggers in the UI. The component does not attach the Plan or CI triage triggers when `enable_in_project` is false.

Do not commit the token. `0.0.32` is the component tag this page was written against; the component is pre-1.0 and its inputs can change.

## UI checklist

Do these in the showcase project unless a step says the top-level group. Role needed:
**Maintainer** on the project, except the group toggles, which need **Owner** on
GitLab AI Hackathon. Those group toggles are already on for a normal hackathon project;
use them only if **AI > Flows** is missing.

### 1. Confirm Duo and flow execution

1. Top bar, **Search or go to**, open the showcase project.
2. Left sidebar, **Settings > General**.
3. Expand **GitLab Duo**.
4. Turn on **GitLab Duo** and **Allow flow execution**. Save.
5. On the same expansion, the **CI/CD runner** row should be healthy (GitLab.com hosted runners already pick up flow jobs). If it is not, select **Check again**. A self-managed runner needs the tag `gitlab--duo`, a Docker executor, and assignment to the top-level group.
6. The **Agent configuration file** row should link to `.gitlab/duo/agent-config.yml` on `main`. Flows ignore that file on any other branch.

If the left sidebar has no **AI** menu:

1. Top bar, **Search or go to**, open the group **GitLab AI Hackathon**.
2. **Settings > GitLab Duo > Change configuration**.
3. Under **GitLab Duo Agent Platform**, select **Turn on GitLab Duo Agentic Chat, agents, and flows**.
4. Under **Flow execution**, select **Allow flow execution**.
5. Under **Custom and external agents and flows**, select **Allow custom flows** and **Allow custom agents**.
6. **Save changes**.

### 2. Create and enable Plan

1. Showcase project, left sidebar, **AI > Flows**.
2. **New flow**.
3. **Display name:** `Plan`
4. **Description:** `Turns a clip-request issue into a plan file and opens a merge request. Does not change product code.`
5. **Visibility:** **Public**.
6. Under **Configuration**, select **Flow**.
7. Paste the entire contents of `.gitlab/duo/flows/plan.flow.yaml` (comments are valid YAML). Do not paste `flows/plan.yml`.
8. **Create flow**.
9. Open the **Managed** tab, select **Plan**, then **Enable**.
10. **Project:** this showcase project.
11. **Add triggers:** **Mention** and **Assign**.
12. For each event, set **Goal** to: `Turn this clip-request issue into a plan and open a merge request. Do not change product code.`
13. **Enable**. Copy the service-account username from the flow page.

If the enable dialog does not list events, add them from **AI > Triggers**:

1. **AI > Triggers > New flow trigger**.
2. **Description:** `Plan a clip-request issue`.
3. **Add condition > On an event**. Event: **Mention**. **Add event**.
4. **Add condition > On an event**. Event: **Assign**. **Add event**.
5. **Service account:** the Plan service account.
6. **Configuration source:** **AI Catalog**, then select **Plan**.
7. For each condition, **Edit event**, paste the goal above, **Save**.
8. **Create flow trigger**.

### 3. Create and enable CI triage

Same clicks as Plan, with these values:

- **Display name:** `CI triage`
- **Description:** `Classifies a failed pipeline and posts one triage note on the merge request or a new issue. Does not push a fix.`
- **Visibility:** **Public**
- YAML: `.gitlab/duo/flows/ci-triage.flow.yaml`
- Trigger: **Pipeline events**. **Run when:** **Failed** only.
- Optional second condition: **Mention**, so a comment can pass `Pipeline ID: <id>`.
- **Goal:** `Triage the failed jobs. Post one note. Do not push commits or repeat secrets.`

On **AI > Triggers > New flow trigger**, the pipeline condition is **Add condition > On an event > Pipeline events**, then **Run when > Failed > Add event**.

### 4. Create and enable Clip Quality

1. Left sidebar, **AI > Agents**.
2. **New agent**.
3. **Display name:** `Clip Quality`
4. **Description:** `Reviews a merge request for clip policy, caption sidecars, golden-plan drift, and public-demo safety.`
5. **Visibility:** **Public**.
6. **System prompt:** the fenced block in `.gitlab/duo/agents/clip-quality.agent.md` (the same text as `system_prompt` in `agents/clip-quality.yml`).
7. **Tools:** Get Merge Request, List Merge Request Diffs, Get Repository File, Get Repository Files, List Repository Tree, Get Pipeline Errors, Get Job Logs, List All Merge Request Notes, Create Merge Request Note.
8. **Create agent**.
9. **Managed** tab, select **Clip Quality**, **Enable**, choose this project, **Enable**.

There is no trigger step. Agents are started from **Add new chat**.

### 5. Prove it to a judge

1. Issue with the sample body under [Plan flow](#plan-flow), then assign or mention the Plan service account. Expect an MR whose only file is `docs/plans/issue-<IID>.md` and an issue note starting with `Plan:`.
2. A failed pipeline, or a comment `Pipeline ID: <id>` mentioning the CI triage account. Expect one note starting with `CI triage:`.
3. On that MR, **Add new chat > Clip Quality**, and ask for a verdict. Expect a first line of `Clip Quality: SHIP`, `REVISE`, or `BLOCK`.

Sessions from before `AGENTS.md` was added do not pick up later edits. Start a new session after changing it.
