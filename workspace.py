"""File tools for the assigned task. No shell, dotfiles or shared home access."""
import os
from pathlib import Path
import stat
import tempfile

LIMIT = 256 * 1024


def schemas(context):
    if not context.get("execution") or not context.get("context", {}).get("taskDirectory"):
        return []
    return [dict(name=name, description=description, inputSchema=dict(type="object",
                 required=list(fields), additionalProperties=False,
                 properties={key: {"type": "string"} for key in fields}))
            for name, description, fields in [
                ("read_text", "Read UTF-8 from this task only. Use exact absolute paths.", ["path"]),
                ("write_text", "Save UTF-8 under outputDirectory or scratchDirectory.", ["path", "text"])]]


def invoke(context, name, args):
    info = context["context"]
    root = Path(info["taskDirectory"])
    path = Path(args["path"])
    if (not root.is_absolute() or root.name != context["execution"] or root.parent.name != "tasks"
            or root.resolve() != root or not path.is_relative_to(root)
            or path != path.resolve() or any(p.startswith(".") for p in path.relative_to(root).parts)):
        raise ValueError("invalid path")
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
    if (name != "write_text" or len(data) > LIMIT
            or not any(path != Path(info[key]) and path.is_relative_to(info[key])
                       for key in ("outputDirectory", "scratchDirectory"))):
        raise ValueError("invalid output")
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
