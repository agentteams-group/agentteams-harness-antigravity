# AgentTeams Antigravity Harness

Docker runtime for Manager, Leader and Worker. The official `agy` CLI chooses
the account model and talks to Google over its supported native connection.
No model API key or gateway model is configured. Availability and quota depend
on the signed-in account. See [the tracking issue](https://github.com/agentscope-ai/AgentTeams/issues/2043).

Each member authorizes its own session. Members signed in with the same
Google account draw on that account’s quota. In AgentTeams, select
`antigravity` to use this connection. Other Harnesses cannot select it
as a shared gateway provider.

## Build and try

Use matching AgentTeams Core and Dashboard revisions with Antigravity support.
From this checkout, point AT at Core and initialize the Matrix transport.

```sh
git -C "$AT" submodule update --init deepseek-harness
docker buildx build --load --build-context at="$AT" -t agentteams/antigravity:dev .
bash test_startup.sh agentteams/antigravity:dev
docker run -i --rm --network none --tmpfs /var/lib/antigravity \
  --entrypoint /opt/venv/bin/python agentteams/antigravity:dev - -v < test_offline.py
```

Set `AGENTTEAMS_ANTIGRAVITY_IMAGE` on the Docker Controller to this image
(use an immutable image reference in deployment). Create a member with runtime
`antigravity`, omitting model and provider. A Leader uses a Worker resource.
In Dashboard open Model Connections, select the member, request a sign-in
link, sign in at Google and enter the single-use code only in the protected
card. Alternatively request a card in a private Manager conversation.
If Google requests extra account verification, follow the Google link in the
submitting card, complete verification there and request a fresh sign-in.
The challenge is transient. Never paste a verification link in chat.
Check status on the card, or sign out before retiring a member. Submitting a
new code or requesting sign-out pauses work across restarts. If either fails,
retry sign-out to clear the CLI account or complete a fresh login to resume. Reauthorization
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
  requests are denied. ACP approvals authorize one exact tool and argument
  set. Assigned HTTP MCP services use the member consumer token only at
  the configured gateway. Google credentials never enter that transport. The only MCP
  transport is a fixed relay to the TeamHarness process running as UID 10302
  with no new privileges. This process has member service credentials, never
  the CLI home, authorization code or control socket.
* Use only the pinned CLI version until the offline tool-surface test passes
  for a replacement. The test substitutes a loopback response in a disposable
  network-disabled container. It cannot establish Google account eligibility,
  real usage, or a successful live collaboration.

## Runtime behavior

The Controller stores member configuration in AgentFS. The adapter reloads
Matrix policy, assigned skills and MCP bindings every five seconds. Each
turn follows the account by default and uses a role-filtered TeamHarness
catalog. Set desired.nativeModel and/or desired.nativeEffort per Manager,
Leader or Worker to override preferences. Empty or omitted preferences in
the synchronized configuration follow the account. The adapter validates
the selected model and thinking level through ACP on both new and resumed
sessions before sending a prompt. Unsupported selections fail closed.
The private account service lists models without sending a prompt. Select an assigned HTTP MCP service with `remote_<name>` and
empty arguments to discover its available tools. Only the configured
gateway origin and matching server path are accepted.

Matrix intake uses independent room sessions, durable input identities,
device-bound Worker delivery and the common Task recovery APIs. In a
verified private Manager room, request a sign-in card for the target member.
Authorization must be completed in Dashboard. Never paste codes into chat.
A first Manager without a usable account must be authorized in Dashboard.
When the CLI reports an expired login or exhausted quota, the adapter
pauses further calls across restarts. Wait for quota to reset when needed,
then reconnect in Model Connections to resume. No fallback provider is used.
The private volume is scoped to one member UID and stays on this Docker host.

See [admission evidence](ADMISSION.md) before deploying. The adapter does
not support encrypted Matrix rooms, unrestricted host shells or a standalone
model health probe. Account health stays unknown until live eligibility and
model behavior are verified. Installing a fresh stack still requires an
operator-provided image.

## Task Python execution

An assigned execution can use `write_text` to stage UTF-8 source in
`outputDirectory`. Call `run_python` with basenames, for example
`{"script":"test_scale.py","inputs":["scale.py"]}` to run a test suite,
or `{"script":"deck.py","output":"debate.pptx"}` to generate a file with
python-pptx. Write to the declared filename in the current directory.
Use Task submit with the resulting filenames for delivery. Generating a
file alone does not publish it.

The normal tool policy and one-shot approval checks apply. A fresh process
gets a private copy of the script and up to 12 named UTF-8 inputs (256 KiB
each). It has no inherited service variables, login home access, network,
shell or subprocess access. It can write a single pre-created output and
a bounded log. Only a successful exit with a nonempty output replaces the
destination. Review any generated file before opening it.

Requires native Linux arm64 or amd64 with Landlock ABI 3 or newer, seccomp
and libseccomp2. Unsupported hosts fail the execution without running the
script unrestricted. Limits are 10 CPU seconds, 15 wall seconds, 384 MiB of
address space, 16 MiB per file and 4096 log bytes returned to the agent.
Run the execution suite independently of the login tests.

```sh
docker run --rm -i --network none --cap-drop ALL --security-opt no-new-privileges \
  --user 10302:10302 --entrypoint /opt/venv/bin/python agentteams/antigravity:dev - -v < test_execution.py
```

Prepared read-only task inputs can be supplied to read_text or in the
run_python inputs list by their exact localPath or shortPath. The adapter
checks the current preparation, file size and SHA-256 before reading.
In the sandbox use the original basename. Test scripts can use in-memory
streams and unittest.mock where temporary directory creation is unavailable.

Use ask_human for a single question or an array of questions, including
multiple selections and free text. Tool permission is separate and one-shot.
A remote MCP session change allows one replay only for a discovered read-only
tool with unchanged definition. An unconfirmed write requires verification.

## Matrix progress and workbenches

The adapter sends one editable Matrix card per native call. Chat uses the
standard read, write, command and TeamHarness Task renderers. Permission
requests, trace spans and recovery keep the original tool identities.
An addressed public ACP answer streams as a bounded preview. Private
inspections, background coordination and login markers stay out of previews.
The final reply is authoritative. Stop and text supplements are available
in verified two-member conversations. A directed Task change reuses the
same native session at a tool boundary and requires a verified input row
before retirement. A change can invalidate a pending one-shot permission.

Development activity uses Core file metadata and successful sandbox output
changes. A task directory need not be a Git checkout. The adapter does not
invent branch names or infer changed files from script text. Use the
standard Task files_put action to publish optional intermediate drafts and
their version-matched locator. Slide and video workbenches follow the
locator while the execution is active. Keep final delivery separate.

The CLI manages its own request timeouts. To impose a prompt deadline,
set AGENTTEAMS_AGY_PROMPT_TIMEOUT_SECONDS to a positive integer in the
adapter environment. The default is unlimited. Login and approval expiry
remain independent.

## Login routing and tool approvals

With the matching Docker Controller (agentscope-ai/AgentTeams#2059), set
`AGENTTEAMS_ANTIGRAVITY_HTTPS_PROXY` on the **Controller** to an operator-managed
proxy such as `http://egress:8080` reachable from the member container. The
same prefix accepts `HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY`. Do not embed
credentials. Prefer explicit HTTP and HTTPS settings since CLI support for
ALL_PROXY varies. Replace the container while retaining the member UID to
pick up changes. Only the native login and ACP processes receive standard
proxy variables. The Controller includes loopback and configured service
hosts in the bypass list. Each member retains a separate login volume.

Use the member approval setting (`ask` or `allow`) for TeamHarness calls.
An assigned MCP service can override this choice. Automatic approval does
not enable shell access or native subagents. When ACP reports an
`invoke_subagent` call, the progress card shows dispatch status, not child
completion. The default profile keeps native tools disabled.

## Isolated project execution

Use this optional Docker Worker mode with [Core #2060](https://github.com/agentscope-ai/AgentTeams/pull/2060).
The native login profile keeps command execution off. Only an assigned Worker
execution sees the TeamHarness `execute_command` tool. It uses the existing
approval, operation journal, tracing and progress path. Start with `ask`.
Setting `allow` approves project scripts too, including code run by build plugins.

### Operator setup

1. Build the matching image and configure it as the Antigravity image on the
   Controller. The host needs unprivileged user namespaces and, on AppArmor
   systems, the AgentTeams Bubblewrap profile. Keep normal Docker resource limits
   and a storage quota for build workloads.
2. With the matching Docker Controller, the managed Worker receives the
   Bubblewrap setup profile and the project volume. Project code receives a
   further seccomp filter denying namespace and mount operations. Recreate
   containers without changing member UIDs when upgrading the Harness.
3. Install Linux tools and offline dependencies as an operator in the Worker
   volume under `/opt/agent-data/tools`. Put executables in its `bin` directory.
   Provide a **credential-free** project copy in
   `/opt/agent-data/projects/<task-id>` owned by UID/GID 10302, or let the
   command create an empty repository. Remove repository credentials, sensitive
   files, embedded tokens and authenticated Git remotes before import.
   Task files, including hidden build files, are visible to the model via commands.
   Do not reuse an old task ID for an unrelated project.

### Approved HTTPS for assigned Skills

This image advertises `io.agentteams.harness.envproxy=project-https-v1`.
Use a matching Docker Controller and EnvProxy build. When private variables
are configured, the Controller starts a separate unprivileged TLS listener.
It leaves login, ACP model traffic and the system trust store unchanged.
The root bridge receives a file of opaque handles. Only an approved
`execute_command` gets a temporary copy and a read-only view of the assigned
Skill packages under `/skills/<name>`. The bridge checks the package contents
against the current turn before execution. Bash and Python scripts use their
normal environment names. Clients must honor HTTPS proxy and CA settings.
The command can reach HTTPS on port 443 through a per-command relay. Direct
networking remains isolated. The separate `run_python` tool stays offline.

The Controller checks each credential and the resolved HTTPS hostname
independently of command approval. Dashboard administrators can deny, allow
once, or remember the exact hostname for this Worker and credential name.
Only authorize trusted recipients. A recipient can store or return the key. The proxy blocks private and loopback IP destinations for this
channel. Missing private configuration keeps project commands offline.

### Task behavior

Run commands from `/project` using Bash with errexit and pipefail. For example,
run `git status --short; pnpm test; git diff > fix.patch` with `output` set to
`fix.patch`. Only a successful command can publish one named regular file
(up to 16 MiB) to the task output directory. Submit it through the normal task
protocol. The project survives another command and container replacement.
The toolchain is read-only. Up to 12 validated UTF-8 prepared task inputs
(256 KiB each) can be selected via `inputs` and read under `/inputs`.
The existing `read_text` and `write_text` boundaries remain unchanged.

The sandbox gets a new PID and network namespace, no login or member home,
no service environment or Docker socket, a disposable home in `/tmp` and
no host procfs. Without approved HTTPS, use offline dependencies and Git.
Some compilers and build daemons require additional runtime files. Prefer
offline builds without background daemons. Each call has a 180-second wall
limit, 150 CPU seconds per process, a 256 MiB file limit, a 16 GiB virtual
address limit per process and a 16 KiB log preview. Use container limits for
aggregate memory and CPU. Failed commands may leave project edits. Inspect
`git diff` before retrying. Sandbox setup failure never triggers a direct shell.
