"""File tools for the assigned task. No shell, dotfiles or shared home access."""
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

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
        "Use basenames only. inputs lists other files to copy from outputDirectory, e.g. modules for tests. "
        "Optional output is one file the script writes in its cwd, e.g. slides.pptx with python-pptx. "
        "Only that file is returned to outputDirectory on success. Submit it using task submit files. "
        "No shell, network, subprocesses or other writable paths. 10 CPU seconds, 16 MiB output."),
        inputSchema=dict(type="object", required=["script"], additionalProperties=False, properties={
            "script": {"type": "string"}, "inputs": {"type": "array", "items": {"type": "string"}},
            "output": {"type": "string"}})))
    return tools


def checked_path(context, value):
    info = context["context"]
    root = Path(info["taskDirectory"])
    path = Path(value)
    if (not root.is_absolute() or root.name != context["execution"] or root.parent.name != "tasks"
            or root.resolve() != root or not path.is_relative_to(root)
            or path != path.resolve() or any(p.startswith(".") for p in path.relative_to(root).parts)):
        raise ValueError("invalid path")
    return path


def invoke(context, name, args):
    if name == "run_python":
        return run_python(context, args)
    path = checked_path(context, args["path"])
    if name == "read_text":
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("unsafe file")
            body = stream.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise ValueError("file too large")
            return body.decode()
    data = args["text"].encode()
    info = context["context"]
    if (name != "write_text" or len(data) > LIMIT
            or not any(path != Path(info[key]) and path.is_relative_to(info[key])
                       for key in ("outputDirectory", "scratchDirectory"))):
        raise ValueError("invalid output")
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
    files = [script, *other]
    names = files + ([output] if output else [])
    if (not all(isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,126}", n) for n in names)
            or len(set(names)) != len(names) or not script.endswith(".py")):
        raise ValueError("invalid names")
    directory = checked_path(context, context["context"]["outputDirectory"])
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, tempfile.TemporaryFile() as log:
        for name in files:
            text = invoke(context, "read_text", {"path": str(directory / name)})
            (Path(tmp) / name).write_text(text, encoding="utf-8")
        if output:
            target = checked_path(context, directory / output)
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
            message += "\n" + save(target, artifact.read_bytes())
        return "Python exited successfully. " + message
