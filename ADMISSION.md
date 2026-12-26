# Antigravity admission evidence

Status is experimental. [Core guide](https://github.com/agentscope-ai/AgentTeams/blob/main/docs/design/harness-integration-guide.md)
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

## Release gate

A signed-in Docker stack with Core dd451d07e executed live Manager
messages and the debate squad's Leader plan and Worker submissions.
After restart, a pending assignment ran without a second sign-in. Only
handoff, task_submitted and main_task_ready need phase admission.
Ordinary task_assigned packets still pass through prepare_event.

These smoke checks do not certify free-tier access, billing, revocation
or formal admission. Guide counts remain 0/10 simple and 0/10 complex.
Run both guide cases with one Manager, one Leader and two Workers from
fresh Human events. Record the resulting task graph, tool history, trace,
elapsed time, user-visible results and artifact digests. Check the 300 s and
900 s targets separately. Also run one simple and one complex task in each
mixed direction with an admitted partner. Test independent reminders,
stale generations, cancellation, corrections and duplicate input, recovery
after replacement, switching away and back, and a fresh installation.
Do not use this candidate as the default until those gates are met.
