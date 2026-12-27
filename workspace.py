"""File tools for the assigned task. Project commands use a separate sandbox."""
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

import project_runner

LIMIT = 256 * 1024


def schemas(context):
    if not context.get("execution") or not context.get("context", {}).get("taskDirectory"):
        return []
    tools = [dict(name=name, description=description, inputSchema=dict(type="object",
                 required=list(fields), additionalProperties=False,
                 properties={key: {"type": "string"} for key in fields}))
            for name, description, fields in [
                ("read_text", "Read UTF-8 from this task only. Use exact absolute paths.", ["path"]),
                ("write_text", "Save UTF-8 under outputDirectory or scratchDirectory.", ["path", "text"])]]

    tools.append(dict(name="run_python", description=(
        "Run a Python script saved with write_text under outputDirectory in an offline sandbox. "
        "Use basenames for script and output. inputs accepts outputDirectory basenames or exact upstream "
        "shortPath/localPath entries, copied under their original filenames. "
        "Optional output is one file the script writes in its cwd, e.g. slides.pptx with python-pptx. "
        "Only that file is returned to outputDirectory on success. Submit it using task submit files. "
        "No shell, network, subprocesses, tempfile, mkdir or other writable paths. "
        "For file-based tests, import the module directly and mock file I/O in memory. "
        "10 CPU seconds, 16 MiB output."),
        inputSchema=dict(type="object", required=["script"], additionalProperties=False, properties={
            "script": {"type": "string"}, "inputs": {"type": "array", "items": {"type": "string"}},
            "output": {"type": "string"}})))
    if project_runner.enabled(context):
        tools.append(project_runner.schema())
    return tools


def checked_path(context, value):
    info = context["context"]
    root = Path(info["taskDirectory"])
    path = Path(value)
    # Only the Controller-declared scratch directory is a permitted hidden
    # component. Its children still obey the ordinary path restrictions.
    scratch = Path(info.get("outputDirectory", "")) / ".scratch"
    base = root
    if (str(scratch) == info.get("scratchDirectory") and scratch.is_relative_to(root)
            and path != scratch and path.is_relative_to(scratch)):
        base = scratch
    if (not root.is_absolute() or root.name != context["execution"] or root.parent.name != "tasks"
            or root.resolve() != root or not path.is_relative_to(root)
            or path != path.resolve() or any(p.startswith(".") for p in path.relative_to(base).parts)):
        raise ValueError("invalid path")
    return path


def output_index(context):
    """Read existing output metadata as the file tool UID after re-claim."""
    directory = checked_path(context, context["context"]["outputDirectory"])
    rows = {}
    if not directory.is_dir():
        return rows
    with os.scandir(directory) as entries:
        for entry in entries:
            if len(rows) >= 64:
                break
            if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                continue
            with os.fdopen(os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                info = os.fstat(stream.fileno())
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 16 << 20:
                    rows[entry.name] = dict(size=info.st_size, sha256=hashlib.file_digest(stream, "sha256").hexdigest())
    return rows


def protect_output(context, path):
    """An interrupted turn may have left a valid deliverable or a partial file."""
    directory = Path(context["context"]["outputDirectory"])
    if context.get("resuming") and path.is_relative_to(directory) and path.exists():
        current = context.get("_inspected", {}).get(str(path))
        if not current or output_index(context).get(path.name, {}).get("sha256") != current or path.parent != directory:
            raise ValueError("Inspect the recovered output with read_text before correcting it, or use a new filename.")


def prepared_input(context, value):
    """Resolve only this agt task begin manifest, never a stale preparation."""
    info = context["context"]
    root = Path(info["taskDirectory"])
    for upstream in info.get("inputs") or []:
        if upstream.get("readOnly") is not True:
            continue
        for item in upstream.get("files") or []:
            local = Path(item.get("localPath") or ".")
            if not local.is_relative_to(root / "inputs"):
                continue
            parts = local.relative_to(root / "inputs").parts
            if len(parts) < 2 or not re.fullmatch(r"prepare-[0-9]+", parts[0]):
                continue
            short = item.get("shortPath") or ""
            if short and re.fullmatch(r"\.\./inputs/prepare-[0-9]+/input-[0-9]+-[0-9]+", short):
                alias = root / short[3:]
                if alias.parent.name != parts[0]:
                    continue
                if value in (short, str(alias), str(Path(info["outputDirectory"]) / short)):
                    if alias.is_symlink() or not alias.samefile(local):
                        raise ValueError("input alias changed")
                    return checked_path(context, local), item
            if value == str(local):
                return checked_path(context, local), item
    return checked_path(context, value), None


def invoke(context, name, args):
    if name == "execute_command":
        return project_runner.run(context, args)
    if name == "run_python":
        return run_python(context, args)
    if name == "read_text":
        path, item = prepared_input(context, args["path"])
        if path.is_relative_to(Path(context["context"]["taskDirectory"]) / "inputs") and not item:
            raise ValueError("unlisted input")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_nlink != 1 and not item):
                raise ValueError("unsafe file")
            body = stream.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise ValueError("file too large")
            if item and (info.st_mode & 0o222 or len(body) != item.get("size")
                         or hashlib.sha256(body).hexdigest() != item.get("sha256")):
                raise ValueError("prepared input changed")
            text = body.decode()
            if context.get("resuming") and path.parent == Path(context["context"]["outputDirectory"]):
                context.setdefault("_inspected", {})[str(path)] = hashlib.sha256(body).hexdigest()
            return text
    path = checked_path(context, args["path"])
    data = args["text"].encode()
    info = context["context"]
    if (name != "write_text" or len(data) > LIMIT
            or not any(path != Path(info[key]) and path.is_relative_to(info[key])
                       for key in ("outputDirectory", "scratchDirectory"))):
        raise ValueError("invalid output")
    protect_output(context, path)
    return save(path, data)


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)
    return f"Saved {len(data)} bytes."


def run_python(context, args):
    script, other, output = args["script"], args.get("inputs", []), args.get("output", "")
    if not isinstance(other, list) or len(other) > 12 or not isinstance(output, str):
        raise ValueError("invalid inputs")
    files = [script]
    prepared = {}
    for value in other:
        if not isinstance(value, str):
            raise ValueError("invalid input")
        if "/" not in value:
            files.append(value)
            continue
        source, item = prepared_input(context, value)
        if not item or source.name != item.get("name"):
            raise ValueError("invalid prepared input")
        files.append(source.name)
        prepared[source.name] = str(source)
    names = files + ([output] if output else [])
    if (not all(isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,126}", n) for n in names)
            or len(set(names)) != len(names) or not script.endswith(".py")):
        raise ValueError("invalid names")
    directory = checked_path(context, context["context"]["outputDirectory"])
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, tempfile.TemporaryFile() as log:
        for name in files:
            text = invoke(context, "read_text", {"path": prepared.get(name, str(directory / name))})
            (Path(tmp) / name).write_text(text, encoding="utf-8")
        if output:
            target = checked_path(context, directory / output)
            protect_output(context, target)
            artifact = Path(tmp) / output
            artifact.touch()
        try:
            result = subprocess.run(
                ["/opt/venv/bin/python", "-IB", "/opt/at/isolated_python.py", script, output],
                cwd=tmp, env={"LANG": "C.UTF-8"}, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, timeout=15, close_fds=True)
        except subprocess.TimeoutExpired:
            raise ValueError("Python time limit reached") from None
        log.seek(0)
        message = log.read(4096).decode("utf-8", "replace").replace(tmp, ".")
        if result.returncode:
            raise ValueError(f"Python failed ({result.returncode}). {message}")
        if output:
            if not 0 < artifact.stat().st_size <= 16 << 20:
                raise ValueError("Missing or oversized output")
            protect_output(context, target)
            message += "\n" + save(target, artifact.read_bytes())
        return "Python exited successfully. " + message
