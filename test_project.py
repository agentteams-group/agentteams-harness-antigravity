"""Run offline as the tool UID on a disposable project volume."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import project_runner
import workspace


class Project(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.task = Path(home.name) / "tasks" / Path(home.name).name
        self.out = self.task / "out"
        self.out.mkdir(parents=True)
        self.context = dict(role="worker", execution=self.task.name,
                            context=dict(taskDirectory=str(self.task), outputDirectory=str(self.out)))
        env = patch.dict(os.environ, AGENTTEAMS_AGY_PROJECT_EXEC="1", AGENTTEAMS_AUTH_TOKEN="private")
        env.start()
        self.addCleanup(env.stop)

    def command(self, command, **args):
        return workspace.invoke(self.context, "execute_command", dict(command=command, **args))

    def test_policy(self):
        for change in (dict(role="manager"), dict(role="leader"), dict(review=True), dict(execution="")):
            self.assertNotIn("execute_command", {t["name"] for t in workspace.schemas(dict(self.context, **change))})
        with patch.dict(os.environ, AGENTTEAMS_AGY_PROJECT_EXEC=""):
            with self.assertRaises(ValueError):
                self.command("true")
        with patch.object(project_runner, "restrict_child", side_effect=RuntimeError()), \
                patch("subprocess.run") as run, self.assertRaises(RuntimeError):
            self.command("true")
        run.assert_not_called()

    def test_project(self):
        self.assertIn("execute_command", {t["name"] for t in workspace.schemas(self.context)})
        self.command("git init -q; echo 'stages: [test]' > .gitlab-ci.yml; echo 'assert False' > test.py; "
                     "git add .; git -c user.name=dev -c user.email=dev@example.invalid commit -qm init")
        with self.assertRaisesRegex(ValueError, "AssertionError"):
            self.command("python3 test.py")
        self.command("grep stages .gitlab-ci.yml; echo 'assert True' > test.py; "
                     "python3 -m compileall -q .; python3 test.py; git diff --check; git diff > fix.patch",
                     output="fix.patch")
        self.assertIn("+assert True", (self.out / "fix.patch").read_text())
        self.context["resuming"] = True
        with self.assertRaisesRegex(ValueError, "Inspect"):
            self.command("echo overwrite > fix.patch", output="fix.patch")

    def test_isolation(self):
        private = self.out / "token"
        private.write_text("private")
        self.command(f'test ! -e {private}; test ! -e /proc/1/environ; test ! -e /var/run/docker.sock; '
                     'test ! -e /var/lib/antigravity; test -z "$AGENTTEAMS_AUTH_TOKEN"; '
                     'test ! -w /opt/agent-data/tools; test ! -w /usr/bin; '
                     'if unshare -U true; then exit 1; fi')
        for cmd in ("touch /opt/agent-data/tools/bin/unsafe", "cat /run/member/runtime.yaml",
                    "python3 -c 'import socket; socket.create_connection((\"192.0.2.1\", 443),1)'"):
            with self.assertRaisesRegex(ValueError, "exited"):
                self.command(cmd)
        with self.assertRaises(OSError):
            self.command("ln -s /etc/passwd leak", output="leak")
        for output in ("../other", ".secret", "/etc/passwd"):
            with self.assertRaises(ValueError):
                self.command("true", output=output)

    def test_deadline(self):
        with patch.object(project_runner, "TIMEOUT", 0.5), self.assertRaisesRegex(ValueError, "time limit"):
            self.command("sleep 2; touch late")
        self.command("sleep 2; test ! -e late")


if __name__ == "__main__":
    unittest.main()
