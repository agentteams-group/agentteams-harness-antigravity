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
