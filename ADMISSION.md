# Antigravity admission evidence

[Core guide](https://github.com/agentscope-ai/AgentTeams/blob/main/docs/design/harness-integration-guide.md)
and [task-room standard](https://github.com/agentscope-ai/AgentTeams/blob/main/docs/design/task-room-data-flow-standard.zh-CN.md)
govern admission. No live run is counted from a local fixture.

## Reproduction

Use the build and test commands in README on Linux arm64 or amd64 with
Core dd8526640aa606452872eefe2556e0b3ec2e7887 and its pinned Matrix transport.
Use a clean temporary volume and disabled container networking. Record both
Git SHAs and the resulting Docker image ID. The CLI is pinned to 1.6.4.
The test substitutes a loopback model and a local Task command fixture.
It never uses a Google account. Production starts agy with an environment
allowlist and no model selector.

## Coverage

| Task flow cases | Local evidence | Still required on a deployed stack |
| --- | --- | --- |
| FLOW-01–03, 13 | Leader create verifies original event and requester, native receipt and a single reply | Room overview before dispatch, reply and room identity |
| FLOW-04–06, 14 | Role catalogs, registered Team resource lookup with a different display name and actual ACP tool result | Execution, review, completion and original-room return |
| FLOW-07–08, 16, 21, 27–29 | Official CLI, MCP process, Task terminal hook, local trace parentage, content disabled | Real provider, Collector, UI visibility, performance |
| FLOW-09–12, 19 | Two rooms per role, one waiting on approval, duplicate suppression, native transcript digest, saved reply recovery on a changed device, corrupt reply rejection | Interruptions, live pending delivery, restart, handoff and return |
| FLOW-15, 17–18 | Role filtering and bounded Task file access | Rework DAG, mixed roles and large contexts |
| FLOW-20, 22–23 | Wrong room, participant, agent and context rejected, valid approval and question answered | Live stop, steer, approval expiry across restart |
| FLOW-24–26 | Assigned workspace boundary, symlink denial, remote session loss | Large artifacts, checksum and exact revision delivery |
| FLOW-30–32 | Raw tool status blocks checked | Original and Task room cards, downloads and collapsed UI |

The offline fault test injects authorization and quota exceptions at the
turn boundary. Each blocks further turns across restarts and sends one
sanitized progress notice. Live provider error mapping remains unverified.

## Subscription validation on Docker

The 2026-12-27 run used Harness `5c7e1188`, Core `5a208352` and Dashboard
`53278d17`. The signed-in Google AI Pro account used Gemini Helium at low
thinking intensity. Each trial began with a separate request. All ten CSV
tasks and all ten settlement tasks passed protocol, business and timing
checks. The slowest runs took 274.231 and 316.303 seconds, respectively.
The trial recorded 120 attachments. Four failed tool calls recovered without
human intervention.

These figures apply to this version and same-Harness teams. They exclude
later Git and shell changes, cross-Harness combinations and device coverage.
Build matching images locally before testing a different version.

## Earlier release gate snapshot

A signed-in Docker stack with Core dd451d07e executed live Manager
messages and the debate squad's Leader plan and Worker submissions.
After restart, a pending assignment ran without a second sign-in. Only
handoff, task_submitted and main_task_ready need phase admission.
Ordinary task_assigned packets still pass through prepare_event.

These smoke checks do not certify free-tier access, billing, revocation
or formal admission. At this point no full trial sets had been run.
Run both guide cases with one Manager, one Leader and two Workers from
fresh Human events. Record the resulting task graph, tool history, trace,
elapsed time, user-visible results and artifact digests. Check the 300 s and
900 s targets separately. Also run one simple and one complex task in each
mixed direction with an admitted partner. Test independent reminders,
stale generations, cancellation, corrections and duplicate input, recovery
after replacement, switching away and back, and a fresh installation.
Do not use this candidate as the default until those gates are met.

## Docker execution and negative cases (Core 1166175fb)

A signed-in Pro test stack used Neon Low with a local test-only selector.
Two Workers ran in parallel. One ran six Python tests, the other generated
an editable PPTX. The Leader returned all three files via the Manager DM.
All three Matrix media downloads matched the task artifact digests.
A separate correction task returned one PPTX with a caption, verified by
filename, digest, rendered pages and the six official speaking positions.
That follow-up is not proof of in-plan rework (FLOW-15).

- FLOW-09–11, 19–23: offline checks for duplicate delivery, corrupt saved
  results, stale contexts, rejected votes, cancellation, expiry and replay.
- FLOW-24–27, 32: direct file delivery above plus disposable Linux tests
  for missing, partial and oversized outputs, timeout, cross-task reads,
  path traversal, blocked subprocess/network access and successful retry.
- Real Docker checks used a disposable login volume, invalid code, wrong
  member identity and stopped tool children before container name reuse.
  Auth expiry and provider quota exhaustion were injected, not induced on
  a real account. No throughput ceiling or full admission is claimed.

## Interoperability regression checks

- FLOW-15 was exercised on a live two-Worker task. The original submission
  remained accessible and a new execution under the same main task corrected
  the large-integer boundary cases. Downloaded code passed independent checks.
- FLOW-18, 21–23 used a live Matrix multi-question card and a second room
  during the same wait. Missing answers and a different room were ignored.
  Two selections plus free text reached the waiting conversation. A separate
  rejection did not dispatch a tool. The earlier build retried the input
  after a silent CLI exit, so test_real_acp now covers that case.
- FLOW-25 exposed a compatibility bug during the first CSV trial. Core creates
  a second hard link for an immutable input. test_prepared_task_handoff covers
  both path forms, replacement, hash mismatch and unlisted links. The reader
  also verified both names on the three files staged by the deployed CLI.
  The original run used a fallback read and is not counted as a clean rerun.
- test_http_session_and_receipts uses a real local HTTP service, a fixture
  dispatch boundary and Core's operation evidence functions. It checks session
  replacement, a changed read policy, lost writes, definite business errors,
  malformed replies and connection refusal. This does not certify a live
  gateway, upstream persistence or the full Controller recovery path.
- test_acp_protocol_failures injects ACP frames for disconnects, malformed
  replies, concurrent session IDs, authorization, quota, deadline and cancel.
  These do not require exhausting a subscription.

## Restart checks

An interrupted CSV delivery retained the same Task and advanced the execution
generation. The previous adapter regenerated three existing outputs, so the
run failed the restart gate even though its workflow continued. The adapter
now inventories existing output files during recovery and requires an
inspection before replacing one. A new process retires persisted waiters
under the same Matrix actor. The retry fence delegates release of a closed
transport to Core and permits one automatic release per task in this member
store. The tests cover unknown effects, checkpoint service failure and
duplicate discovery. A clean delivery alone is insufficient for this gate.

### Optional Docker coding checks

Run the isolated project CI on amd64 and arm64 with approved namespace
settings. Verify policy gating, Git edits, hidden project files, a failing
then passing build, output publication, recovery, timeout and access denial.
Run the packaged offline suite with the coding Worker profile and an empty
tools/project volume to exercise the actual MCP transport. Replace the
container and verify the same member retains its tools and project. Verify
a new member UID gets a separate volume. Confirm approval, denial, stop,
file progress and the final patch in the task room before live admission.
