"""Task builds with isolated networking and optional EnvProxy HTTPS."""
import ctypes
import errno
import json
import sys
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, "/opt/at")
import project_https

DATA = Path("/opt/agent-data")
TIMEOUT = 180


def enabled(context):
    return (os.environ.get("AGENTTEAMS_AGY_PROJECT_EXEC") == "1"
            and context.get("role") == "worker" and bool(context.get("execution"))
            and not any(context.get(k) for k in ("planning", "review", "completion", "leaderCheck")))


def schema():
    access = ("HTTPS via the credential proxy only. Assigned Skill files are read-only in /skills. "
              if project_https.HANDLES.exists() else "No network. ")
    return dict(name="execute_command", description=(
        "Run Bash in this task's persistent /project (Git, builds and tests). " + access +
        "Installed tools are read-only under /opt/agent-data/tools. Optional inputs are exact "
        "prepared task paths copied to /inputs by basename. Optional output is one regular "
        "file basename from /project to publish to outputDirectory on success. Submit separately. "
        "180 seconds, 16 KiB log. Use git diff to inspect changes."),
        inputSchema=dict(type="object", required=["command"], additionalProperties=False, properties={
            "command": {"type": "string", "maxLength": 12000},
            "inputs": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
            "output": {"type": "string"}}))


def restrict_child(stream):
    # Namespace setup needs extra syscalls. Remove them again before any
    # project code runs, even when the operator profile permits them.
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))
    if not ctx:
        raise RuntimeError("seccomp unavailable")
    try:
        deny = 0x00050000 | errno.EPERM
        for name in ("unshare", "setns", "mount", "umount2", "pivot_root", "ptrace", "open_tree",
                     "fsopen", "fsmount", "fsconfig", "move_mount", "mount_setattr", "fspick"):
            nr = lib.seccomp_syscall_resolve_name(name.encode())
            if nr < 0 or lib.seccomp_rule_add(ctx, deny, nr, 0):
                raise RuntimeError("cannot filter namespace changes")
        # Preserve ordinary fork and thread creation.
        class Comparison(ctypes.Structure):
            _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_uint),
                        ("mask", ctypes.c_uint64), ("value", ctypes.c_uint64)]
        for bit in (0x80, 0x20000, 0x2000000, 0x4000000, 0x8000000, 0x10000000, 0x20000000, 0x40000000):
            match = Comparison(0, 7, bit, bit)  # SCMP_CMP_MASKED_EQ
            if lib.seccomp_rule_add_array(ctx, deny, lib.seccomp_syscall_resolve_name(b"clone"),
                                          1, ctypes.byref(match)):
                raise RuntimeError("cannot filter clone")
        if (lib.seccomp_rule_add(ctx, 0x00050000 | errno.ENOSYS, lib.seccomp_syscall_resolve_name(b"clone3"), 0)
                or lib.seccomp_export_bpf(ctx, stream.fileno())):
            raise RuntimeError("cannot export build policy")
        stream.seek(0)
    finally:
        lib.seccomp_release(ctx)


def run(context, args):
    import workspace
    if not enabled(context) or os.getuid() != 10302 or os.uname().machine not in ("x86_64", "aarch64"):
        raise ValueError("Project execution unavailable")
    if not isinstance(args, dict) or set(args) - {"command", "inputs", "output"}:
        raise ValueError("Unexpected command fields")
    command, inputs, output = args.get("command"), args.get("inputs", []), args.get("output", "")
    if (not isinstance(command, str) or not command.strip() or len(command.encode()) > 12000
            or "\0" in command or not isinstance(inputs, list) or len(inputs) > 12
            or not isinstance(output, str) or (output and not re.fullmatch(r"[\w-][\w.-]{0,199}", output))):
        raise ValueError("Invalid command, inputs or output basename")
    directory = workspace.checked_path(context, context["context"]["outputDirectory"])
    task = context["execution"]
    if not re.fullmatch(r"[\w-][\w.-]{0,199}", task):
        raise ValueError("Invalid task identity")
    project = DATA / "projects" / task
    tools = DATA / "tools"
    if project.resolve() != project or tools.resolve() != tools or not tools.is_dir():
        raise ValueError("Unsafe project or tools path")
    project.mkdir(mode=0o700, exist_ok=True)
    if output:
        target = workspace.checked_path(context, directory / output)
        workspace.protect_output(context, target)
    with (project_https.project_channel() as (mounts, launcher),
          tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as policy,
          tempfile.TemporaryFile() as log):
        if launcher and (skills := os.environ.get("AGENTTEAMS_PROJECT_SKILLS")):
            mounts.extend(["--ro-bind", skills, "/skills", "--symlink", "/skills", "/tmp/skills"])
        for value in inputs:
            if not isinstance(value, str):
                raise ValueError("Invalid input")
            source, item = workspace.prepared_input(context, value)
            if not item or source.name != item.get("name") or (Path(tmp) / source.name).exists():
                raise ValueError("Invalid prepared input")
            text = workspace.invoke(context, "read_text", {"path": value})
            (Path(tmp) / source.name).write_text(text, encoding="utf-8")
        restrict_child(policy)
        argv = ["/usr/bin/prlimit", "--cpu=150", "--nproc=96", "--nofile=512", "--core=0",
                "--fsize=268435456", "--as=17179869184", "--", "/usr/bin/bwrap",
                "--unshare-all", "--unshare-user", "--die-with-parent", "--new-session",
                "--cap-drop", "ALL", "--clearenv", "--seccomp", str(policy.fileno()),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
                "--dev", "/dev", "--dir", "/tmp", "--setenv", "HOME", "/tmp",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "GIT_TERMINAL_PROMPT", "0",
                "--setenv", "PATH", "/opt/agent-data/tools/bin:/usr/local/bin:/usr/bin:/bin",
                "--ro-bind", str(tools), str(tools), "--ro-bind", tmp, "/inputs",
                "--bind", str(project), "/project", "--chdir", "/project",
                *mounts, "--", "/usr/bin/setpriv", "--no-new-privs", *launcher,
                "/bin/bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command]
        try:
            proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                  env={}, pass_fds=(policy.fileno(),), timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ValueError("Project command time limit reached") from None
        log.seek(0)
        message = log.read(16384).decode("utf-8", "replace")
        if proc.returncode:
            raise ValueError(f"Project command exited {proc.returncode}. {message}")
        if output:
            with os.fdopen(os.open(project / output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as artifact:
                info = os.fstat(artifact.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 16 << 20:
                    raise ValueError("Unsafe or oversized artifact")
                workspace.protect_output(context, target)
                message += "\n" + workspace.save(target, artifact.read(16 << 20))
        return "Project command exited 0. " + message

if __name__ == "__main__":
    request = json.load(sys.stdin)
    try:
        message = run(request["context"], request["arguments"])
    except (KeyError, OSError, TypeError, ValueError) as exc:
        message = str(exc) if type(exc) is ValueError else "Check task project, input and output paths."
        reply = dict(isError=True, content=[dict(type="text", text=message)], _meta=dict(confirmed=True))
    else:
        reply = dict(content=[dict(type="text", text=message)])
    print(json.dumps(reply))
