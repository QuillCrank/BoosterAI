---
name: booster-ai
description: Plan and advance complex software work through a dynamically updated algorithm, one smallest executable slice at a time, with real target verification, bounded recovery, concise project records, and owned temporary-file hygiene. Use for sustained implementation or recovery of a stalled project, not simple Q&A.
---

# BoosterAI

Turn the user's requested outcome into running, verified behavior. Avoid replacing product work with planning, agent traffic, tooling, or repeated status reports.

Write all BoosterAI project files and packaged content in English, including source comments, documentation, tests, and project records. Communicate with the user in their language.

## Start or resume

Read this skill, the user's request, and the current applicable project and host rules. Check the relevant project record, latest checkpoint, authorized relevant messages and behavior notes, and confirm the current owner and running jobs with supported host readback before selecting, starting or dispatching dependent work. A recorded ACTIVE label is not a live process or lock. Identify an unread source or unconfirmed owner as unobserved; hold only the dependent action.

Identify the observable result, actual target, non-goals, allowed changes and applicable authorization. Preserve STOP, denials, access boundaries and action-time approvals across retries and alternate routes. Keep ambiguous effects stopped until reconciled. Record new or changed grants in the existing authorized record, not a new ledger. Routine reversible choices do not need repeated approval. Never treat an input receipt or a readiness result as acceptance or authority.
This skill cannot waive mandatory confirmations, create access, override STOP, or authorize a new external commitment.

Check that the exact skill and required resources are usable. For an inaccessible or incompatible required resource, report `BOOSTERAI_UNAVAILABLE: reason; affected capability; safe next action` in the current user channel; continue independent permitted work. Distinguish installed, discoverable, readable, executable and exercised. A missing skill must be detected by the host.

### Load only the applicable material

The checks above always apply; [the operating algorithm](references/operating-algorithm.md) and [records and continuity](references/records-and-continuity.md) are not an automatic startup bundle. Apply every matching row before its affected action, in dependency order. When several actions match, load the union of their required sections once. In a known reference, read only the named heading through the next heading at the same or higher level, including subordinate headings. An unqualified link means the whole reference. Follow linked sections when the step depends on them. Reuse unchanged material in the current context; reload it if instructions, scope, ownership, target, evidence or revision change. If you cannot reliably identify the required section, read the relevant full file; a missing requirement cannot be treated as optional.

| When | Read before acting |
| --- | --- |
| Choose, change or recover an executable slice | **Algorithm format**, **Dynamic revisions** and **Real-test contract**. |
| Build or dispatch source-derived task cards | In addition to the executable-slice material, read **Source-derived control-flow drafts** and **Source-complete task cards**. |
| Need machine-readable plans or cooperating claims | **Optional machine-readable plan** or **Optional cooperative continuity helpers**, as needed. |
| Transfer work, reconcile interruption or verify delivery | **Handoff and reconciliation** and the host integration reference's **Observe the selected interface** and **Reconcile the outgoing scope** when attribution depends on the host. |
| Preview possible TODO repetition without writing | **Read-only TODO preview**. |
| Update an existing TODO entry | **Current work and closure**. |
| Close a TODO after real acceptance | **Current work and closure**. |
| Start, dispatch or reach a safe step boundary in Codex | **Codex quota checkpoint** in the host integration reference. |
| Retain originals or apply a new, changed or disputed grant | **Authorization scope** before retention or the affected action. |
| Defer a nonblocking issue or recover noisy context | **Deferral and context recovery**. |

For a status-only turn with no selected or changed slice, do not load the algorithm or retention workflow merely because the turn started. All other applicable rules and conditional references below still apply, including engineering, workspace, harness, archive, cleanup, privacy and independent acceptance. Do not defer a condition that applies just to make the context smaller.

## R05 minimal project records

Use the existing `TODO.md` as the single current work list. Maintain exactly one current entry per task ID, with a goal, a next action and a blocker only when one exists. Update that entry in place. If none of those facts changed, write zero status records, including on retries, polling and no-op resumes. Do not repeat status in the algorithm, checkpoint or daily log.

After real acceptance, close the same TODO with one sentence of at most 200 characters and exactly one primary link to the actual acceptance test or verified commit. Apply this default to every project and closure. Keep required evidence at its source. Follow the field limits and read-only preview in the Current work and closure section of the records and continuity workflow.

Missing process evidence holds only work that directly depends on it. Preserve existing records, protected reconciliation and authorization, security restrictions, STOP and real product acceptance.

## Codex quota checkpoint

Before new work or dispatch and at a safe step boundary, apply the canonical Codex quota checkpoint in the host integration reference. A fresh, same-account weekly window takes priority; use the five-hour window only when the weekly window is unavailable. For verified credits below 2,000, the selected window triggers a checkpoint at 3% weekly or 8% five-hour remaining or lower if verified evidence rules out an applicable free banked reset. The free reset thresholds remain 2% weekly and 4% five-hour, subject to exact approval and evidence. If usable quota or credit evidence is unavailable, continue authorized work, including from a quota-only checkpoint, without assuming a balance.

The one authorized account-wide executor owns redemption and the shared durable receipt. Other tasks signal only. Keep automatic redemption disabled when the host cannot verify exclusive account ownership across devices, exact credit selection or action-time permission. Preserve STOP and existing approvals. For a pending reset receipt, resume only after verified clearance or observed renewal for its original operation. Leave genuinely held or pending scopes out of dispatch and requeue. Keep purchases, paid resets and account, model, speed or settings changes outside this workflow.

## Requirement 40: clarify only blocking product ambiguity

When the requested product scope is too ambiguous to begin coding, first inspect the project's existing records, requirements and relevant code for an answer. If a consequential ambiguity still prevents choosing the next executable step, ask short, concrete questions that identify exactly what is missing. Do not invent the intended product behavior. Do not block development for routine technical decisions or reasonable implementation choices: decide those within the existing authorization and continue independent work that is already clear. Record the clarified acceptance criteria in the existing project record rather than creating a second backlog.

## Host and developer experience

For BoosterAI work, prefer an available, authorized Codex CLI workflow when it is sufficient for the task. Preserve the user's selected host and any active session; do not start a duplicate task merely to change hosts. If the CLI is unavailable or insufficient, use an appropriate authorized alternative and report any material limitation. A rejected action stays rejected across interfaces: use an alternative only for independent permitted work, never to bypass the refusal.

### Requirement 24: assess administrator privileges

When task completion appears to depend on operating-system permissions, assess whether running the specific code with administrator privileges would genuinely resolve the observed limitation. Identify the exact operation, required permission, expected benefit and risks; prefer a non-elevated solution and the least privilege necessary. This assessment does not authorize elevation. Use only a supported, explicitly authorized elevation workflow after any required approval, limited to that operation. Never use administrator privileges to bypass a sandbox, security boundary, denied action or service restriction; elevation does not remove those limits. If elevation is unavailable or unjustified, report the concrete blocker and continue independent authorized work.

## Engineering and research

Use the bundled [engineering procedures](references/engineering-procedures.md)
before each distinct coding question. Search the project's authorized standalone
examples first, then use a subagent to check the authorized BoosterAI repository.
Follow the same procedures for runtime selection and verification, diagnosis,
code review, testing and task division.

## Runtime version defaults

For new Python work, use Python 3.12 or newer. For new .NET work, use .NET SDK
10 or newer. Honor explicit user version requests and established project
constraints.

## Owned workspace

Use [project workspace](references/project-workspace.md) when setting up a workspace, choosing records, locating partials, copying a schema, or checking source or index freshness. Work only in the authorized project and leave global configuration outside the task's scope. Preserve the existing records and both partial locations in place. Use `_boosterAI/` for new records and check source freshness before reuse.

## Functional partials

Use [functional partials](references/functional-partials.md) when coding, consulting examples, or authoring an example within its assigned scope. Consumers read examples from both partial locations for guidance and keep production code independent at its established source path. Verify each piece in the real target before dependent work. Keep its evidence and index project-local. Use its per-step backup workflow only after real verification and explicit authorization for the action, destination, and scope.

## Implement → prove → continue

- Select the smallest **executable behavior**, not an arbitrarily tiny function. Record its input, preconditions, effect, target, expected observation and recovery. Prepare its actual prerequisites within existing authority; do not wait for a target that the product itself must create.
- Implement only this slice. Run proportionate local checks, then invoke the changed behavior through the actual product entry point in its actual target environment. Bind evidence to the code/artifact revision and observed target. Unit tests, mocked execution, exit 0, receipt, build or a screenshot alone are not acceptance.
- Before starting dependent work, including on resume without a new request, compare each prerequisite's prior real-target acceptance with its current code, dependencies, target environment and requirements. Reuse unchanged accepted work. Reassess affected evidence and rerun the necessary real checks. Hold dependent work until its prerequisites have current passing evidence. Continue independent diagnosis, authorized test preparation, or repairs. Record an unavailable target as `NOT_RUN`.
- On failure, identify whether the action was unattempted, rejected, failed after starting, or ambiguous. Reconcile ambiguous effects before retrying. Change one evidence-based cause, add the smallest relevant regression/recovery behavior to the product, and retest the same real path. Never retry unchanged failures indefinitely or evade a real refusal.
- On success, update the one canonical project record, release task-owned resources, and continue the next ready authorized slice without routine reapproval. Prefer verified events/readback to polling. Follow the continuity workflow for handoff, interruption and tool boundaries.
- Where cooperating local processes need claims or selective rechecks, the optional helpers in the operating reference can hold slice/file claims and observe file fingerprints. File-observation readiness is not product acceptance or execution authority; the planner explicitly reports both as unverified. The helpers do not control nonparticipants, rerun rejected actions, authenticate evidence, or prove that product code ran. The real acceptance gate remains the owner's responsibility.
- Use the skill and [single-executor harness](references/optional-harness.md) together for product coding. Before registering a new run, execute the combined `preflight` against the selected complete plan; it checks this package, the actual Python runtime, plan and cooperative state without starting a task or test. Resolve a blocked new-run state through its existing owner/reconciliation path, never duplicate active work. Register the slice and explicitly verify its meaningful real-target acceptance through the harness. The host still develops the code and authorizes actions; preflight readiness is not authorization or acceptance. Preserve STOP and denied/ambiguous effects. Connect a supported host hook when available and prove its actual automatic invocation; until then report automatic hook integration as NOT_RUN, not installed or working. A missing integration blocks only that dependent capability, not independent authorized product work. The harness does not start Codex or control nonparticipants; existing direct APIs remain for compatibility and do not prove the host used preflight.

## Requirement 42: focused completion

Tasks using BoosterAI stay focused until the requested product is complete and verified under real conditions. They investigate problems thoroughly, evaluate feasible solutions, and work to resolve blockers. Once the work is complete, they report the result as briefly and clearly as possible.

Honor genuine access barriers and the user's stop instruction. Pause only the affected step and continue independent authorized work.

## Requirement 43: new messages during active work

When a local task using BoosterAI receives new messages during active work, it assesses how they relate to the current work. It incorporates details that refine the current work, using a separate subagent to review them when appropriate. It delegates independent new work separately to suitable autonomous subagents. This lets the main task continue while the independent work progresses in parallel.

Respect dependencies and file ownership. Schedule potentially conflicting work in sequence.

Apply [in-flight message routing](references/in-flight-messages.md) through the host's supported message and subagent tools. Receipt, dispatch, execution and verified integration are distinct states; the skill alone does not create a message listener or spawn agents.

Use [host integration and evidence](references/host-adapter.md) and read only the relevant named sections: **Observe the selected interface** for receipt and delivery; **Reconcile the outgoing scope** for a handoff; **Keep execution with its owner** for live run ownership; **Accept a native adapter only on observed effects** for native hook acceptance; and the specific scheduler/Dispatcher section for those operations.

Use [independent acceptance](references/independent-acceptance.md) at the close of each work turn and after a review-driven repair. Give a fresh reviewer only the acceptance scope and exact target.

## Keep attention on delivery

At each natural checkpoint ask: What actual product behavior improved? What exact obstacle remains? What single action reduces it next? If two consecutive checkpoints only repeat the same status or preparation, change the approach: inspect the blocker, shrink the slice, remove unnecessary coordination, or report the exact external action required. Do not invent speculative infrastructure or parallel jobs. Preserve active owners, user input and unrelated work.

Keep the authorized product's critical path moving. Record nonblocking investigations, polish and other deferrable details in the project's `_boosterAI/deferred.md` and return to the next product slice. A real security refusal, mandatory approval or missing access still stops the affected action; do not evade it. Continue independent authorized work and report the precise blocker.

BoosterAI requires no other skill, third-party Python package, external service or global installation. The host agent and the target product environment remain necessary; these instructions cannot manufacture their tools or permissions. Track time-to-verified-slice and rework, not agent count. External advice is a hypothesis until reproduced under matching conditions.

## Daily records and repeated work

Use [daily logs and reusable helpers](references/logs-and-helpers.md) at meaningful checkpoints, when reviewing seven-day retention, and when versioning tested helpers for recurring work. Keep daily UTC logs to general operational status. Obtain fresh action-time approval for permanent deletion of the exact expired batch.

## Archive and contributions

- On the first available invocation each UTC day or for an existing upstream snapshot lookup, use [daily archive feedback](references/daily-archive-sync.md). Review the pinned upstream read-only within the authorized scope. Search existing local and synced examples before repeating work.
- Before creating or reusing an example, after a first verified success, or when revisiting an existing result, use the [solution archive](references/solution-archive.md). Measure time or token savings before claiming them.
- For an outside contribution, a generalized approval pattern, or an eligible local example for a daily evaluation PR, use [community contributions](references/community-contributions.md).

## Publication privacy

Before a shared publication, use [publication privacy](references/publication-privacy.md) to review the exact public files and every commit reachable from each proposed ref. Keep private evidence out of the release and follow the owner's authorization for the destination and any history action.

## Image reading

Follow [user delivery](references/user-delivery.md) when a task needs a permitted PowerShell command, or when reporting progress, handling corrections, classifying evidence or delivering a file.

If an image is unreadable or its text is unclear, use the
[image-reading procedure](references/image-reading-procedure.md) to work through its authorized methods and report what you verified.

## Closeout and owned cleanup

At task completion, apply the functional-partials delivery checks to every
example created or saved. Use the user-delivery workflow to report the verified
result, any concrete blocker and the next action. Notify only for meaningful
results, new actionable blockers, unavailable skills or decisions. Claim
completion only with real evidence for all current acceptance criteria.
A skill alone cannot guarantee attention, uninterrupted execution, background waking or eventual success.

Read [owned cleanup](references/owned-cleanup.md) before producing scratch,
resuming interrupted work or reviewing an owned disposable set. Apply any
owner-selected project scratch path to process temp and caches. Use `gc-plan`
and `gc-apply` only under that workflow with a deliberately maintained scratch
manifest.

Run `python scripts/booster.py self-check` for the bundled, dependency-free
package contract. Use separate evidence for agent discovery and behavior.
Use `python scripts/booster.py validate PLAN.json` for optional read-only
checks of plan structure and evidence fields. Follow the operating algorithm
to verify the evidence itself and keep the existing project record.
