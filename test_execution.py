"""Run with the packaged Linux interpreter as UID 10302, network disabled."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest import mock
from zipfile import ZipFile

import workspace
import isolated_python


class Execution(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.getuid(), 10302)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name) / "tasks" / "assigned"
        self.out = root / "workspace"
        self.out.mkdir(parents=True)
        self.context = dict(execution="assigned", context=dict(taskDirectory=str(root),
                            outputDirectory=str(self.out), scratchDirectory=str(root / "scratch")))

    def execute(self, code, **args):
        (self.out / "job.py").write_text(code)
        return workspace.invoke(self.context, "run_python", dict(script="job.py", **args))

    def test_no_fallback_if_isolation_fails(self):
        for boundary in ("filesystem", "syscalls"):
            with self.subTest(boundary=boundary), mock.patch("sys.argv", ["runner", "job.py", ""]), \
                    mock.patch("resource.setrlimit"), mock.patch("isolated_python.filesystem") as fs, \
                    mock.patch("isolated_python.syscalls") as sec, mock.patch("runpy.run_path") as execute:
                (fs if boundary == "filesystem" else sec).side_effect = RuntimeError("denied")
                with self.assertRaisesRegex(RuntimeError, "denied"):
                    isolated_python.main()
                execute.assert_not_called()

    def test_prepared_task_handoff(self):
        import hashlib
        batch = self.out.parent / "inputs" / "prepare-1234"
        source = batch / "upstream" / "library.py"
        source.parent.mkdir(parents=True)
        source.write_text("VALUE = 42")
        source.chmod(0o444)
        alias = batch / "input-1-1"
        os.link(source, alias)
        short = "../inputs/prepare-1234/input-1-1"
        item = dict(name=source.name, localPath=str(source), shortPath=short, size=source.stat().st_size,
                    sha256=hashlib.sha256(source.read_bytes()).hexdigest())
        upstream = dict(readOnly=True, files=[item])
        self.context["context"]["inputs"] = [upstream]
        def read(path):
            return workspace.invoke(self.context, "read_text", {"path": str(path)})
        for path in (short, alias, source, self.out / short):
            self.assertEqual(read(path), "VALUE = 42")
        self.assertIn("42", self.execute("import library; print(library.VALUE)", inputs=[short]))
        with self.assertRaises(ValueError):
            workspace.invoke(self.context, "write_text", {"path": str(source), "text": "change"})
        alias.unlink()
        alias.symlink_to(source)
        with self.assertRaises(ValueError):
            read(short)
        alias.unlink()
        alias.write_text("VALUE = 42")
        with self.assertRaises(ValueError):
            read(short)
        source.chmod(0o644)
        source.write_text("VALUE = 43")
        source.chmod(0o444)
        with self.assertRaises(ValueError):
            read(source)
        self.context["context"]["inputs"] = []
        with self.assertRaises(ValueError):
            read(source)
        os.link(source, self.out / "unlisted")
        with self.assertRaises(ValueError):
            read(self.out / "unlisted")

    def test_recovery_preserves_outputs_until_inspected(self):
        existing = self.out / "report.txt"
        existing.write_text("completed")
        (self.out / "symlink").symlink_to(existing)
        self.context["resuming"] = True
        self.assertEqual(list(workspace.output_index(self.context)), ["report.txt"])
        def correct():
            workspace.invoke(self.context, "write_text", dict(path=str(existing), text="correction"))
        with self.assertRaisesRegex(ValueError, "Inspect"):
            correct()
        with self.assertRaisesRegex(ValueError, "Inspect"):
            self.execute('open("report.txt","w").write("overwrite")', output="report.txt")
        self.assertEqual(workspace.invoke(self.context, "read_text", dict(path=str(existing))), "completed")
        existing.write_text("another revision")
        with self.assertRaisesRegex(ValueError, "Inspect"):
            correct()
        workspace.invoke(self.context, "read_text", dict(path=str(existing)))
        correct()
        self.assertEqual(existing.read_text(), "correction")

    def test_direct_delivery(self):
        result = self.execute("""from pptx import Presentation
p = Presentation()
p.slides.add_slide(p.slide_layouts[0]).shapes.title.text = "Example"
p.save("result.pptx")
""", output="result.pptx")
        self.assertIn("Saved", result)
        with ZipFile(self.out / "result.pptx") as z:
            self.assertIn(b"Example", z.read("ppt/slides/slide1.xml"))

    def test_no_ambient_authority(self):
        secret = self.out / "hidden"
        secret.write_text("not in the staged set")
        with mock.patch.dict(os.environ, {"AGENTTEAMS_FS_SECRET_KEY": "private"}):
            result = self.execute(f"""import os, socket, subprocess
assert "AGENTTEAMS_FS_SECRET_KEY" not in os.environ
for attempt in [
    lambda: open({str(secret)!r}),
    lambda: open('/proc/self/environ'),
    lambda: open('/proc/1/environ'),
    lambda: open('/etc/passwd'),
    lambda: open('job.py', 'w'),
    lambda: open('undeclared', 'w'),
    lambda: open('/tmp/escape', 'w'),
    lambda: os.kill(os.getpid(), 0),
    lambda: socket.socket(),
    lambda: socket.socket(socket.AF_UNIX),
    lambda: subprocess.run(['/bin/true']),
]:
    try: attempt()
    except PermissionError: continue
    raise AssertionError('unexpected permission')
print('isolated')
""")
        self.assertIn("isolated", result)

    def test_declared_scratch_only(self):
        draft = self.out / ".scratch"
        path = draft / "current.json"
        def write(target):
            workspace.invoke(self.context, "write_text", {"path": str(target), "text": "draft"})
        with self.assertRaises(ValueError):
            write(path)
        self.context["context"]["scratchDirectory"] = str(draft)
        write(path)
        self.assertEqual(workspace.invoke(self.context, "read_text", {"path": str(path)}), "draft")
        (draft / "link").symlink_to(self.out)
        for other in [draft / ".secret", draft / "link" / "x", self.out / ".login" / "x",
                      draft / ".." / "x", draft / ".nested" / "x", draft]:
            with self.subTest(other=other), self.assertRaises(ValueError):
                write(other)

    def test_input_scope(self):
        self.assertEqual(workspace.schemas({}), [])
        (self.out / "dep.py").write_text("value = 42")
        self.assertIn("42", self.execute("import dep; print(dep.value)", inputs=["dep.py"]))
        (self.out / "link.py").symlink_to(self.out / "dep.py")
        os.link(self.out / "dep.py", self.out / "hard.py")
        for args in (dict(inputs=["../dep.py"]), dict(inputs=["link.py"]), dict(inputs=["hard.py"]),
                     dict(inputs=["job.py"]), dict(output="job.py"), dict(output="/tmp/x"),
                     dict(output=".login"), dict(output="link.py"), dict(inputs="job.py")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.execute("pass", **args)

    def test_failures_do_not_publish_or_block_recovery(self):
        original = self.out / "final"
        original.write_bytes(b"first")
        for code in ("pass", "raise MemoryError()", "open('final','wb').write(b'x'*(17<<20))",
                     "open('final','w').write('partial'); raise ValueError('failed')"):
            with self.subTest(code=code), self.assertRaises(ValueError):
                self.execute(code, output="final")
            self.assertEqual(original.read_bytes(), b"first")
        self.execute("open('final','wb').write(b'second')", output="final")
        self.assertEqual(original.read_bytes(), b"second")

    def test_timeout_and_retry(self):
        with self.assertRaisesRegex(ValueError, "time limit"):
            self.execute("import time; time.sleep(60)", output="late")
        self.assertFalse((self.out / "late").exists())
        self.assertIn("alive", self.execute("print('alive')"))


if __name__ == "__main__":
    unittest.main()
