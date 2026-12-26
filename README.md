# AgentTeams Antigravity Harness (experimental)

Docker runtime for Manager, Leader and Worker. The official `agy` CLI chooses
the account model and talks to Google over its supported native connection.
No model API key or gateway model is configured. Availability and quota depend
on the signed-in account. See [the tracking issue](https://github.com/agentscope-ai/AgentTeams/issues/2043).

## Build and try

Use matching AgentTeams Core and Dashboard revisions with Antigravity support.
From this checkout, point AT at Core and initialize the Matrix transport.

```sh
git -C "$AT" submodule update --init deepseek-harness
docker buildx build --load --build-context at="$AT" -t agentteams/antigravity:dev .
docker run -i --rm --network none --tmpfs /var/lib/antigravity \
  --entrypoint /opt/venv/bin/python agentteams/antigravity:dev - -v < test_offline.py
```

Set `AGENTTEAMS_ANTIGRAVITY_IMAGE` on the Docker Controller to this image
(use an immutable image reference in deployment). Create a member with runtime
`antigravity`, omitting model and provider. A Leader uses a Worker resource.
In Dashboard open Model Connections, select the member, request a sign-in
link, sign in at Google and enter the single-use code only in the protected
card. Alternatively request a card in a private Manager conversation.
Check status there, or sign out before retiring a member. Reauthorization
is per member. No public callback listener is required.

## Trust boundary

* The Docker daemon, host administrators, Controller and image are trusted.
  Docker host access can expose credentials. Keep the socket and account
  volume out of shared mounts. Do not export the volume to AgentFS.
* The Controller binds the private volume to the resource UID. Its root-owned
  journal tracks Matrix cursors, delivery and per-room ACP session IDs. Only
  the CLI identity (10301) and trusted root can access the private CLI home.
  Removing a member does not delete the detached volume. Review retention
  separately and revoke the account before removal.
* A fixed agent profile excludes default tools. Native file and terminal
  requests and interactive permission prompts are denied. The only MCP
  transport is a fixed relay to the TeamHarness process running as UID 10302
  with no new privileges. This process has member service credentials, never
  the CLI home, authorization code or control socket.
* Use only the pinned CLI version until the offline tool-surface test passes
  for a replacement. The test substitutes a loopback response in a disposable
  network-disabled container. It cannot establish Google account eligibility,
  real usage, or a successful live collaboration.

## Current limits

Only text turns and the primary administrator's private Manager room are
supported by this adapter. Additional Manager rooms, interactive approval
routing, arbitrary shell execution, full artifact delivery, and cold-start
installation still need integration work. Verify live sign-in, revocation,
runtime handoff and a complete team task before deployment.
