"""The native sandbox installs a local fixture; regression tests do not need the registry."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

import coding_checks
import harness
import jobs
import worker_gems


class WorkerGemTest(unittest.TestCase):
    def test_invalid_package_input_is_rejected_before_fetch(self):
        process = Mock()
        for name, version in [("--remote", ""), ("https://example.org/file", ""), ("rspec", "--local")]:
            with self.subTest(name=name, version=version), self.assertRaises(ValueError):
                coding_checks.install_gem(Path("/unused"), name, version, process)
        process.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("linux") and os.environ.get("AMOS_TEST_LINUX_SANDBOX") == "1"
                         and shutil.which("gem"), "requires RubyGems and native Linux sandbox tests")
    def test_install_available_after_reopen_and_failed_install_rolls_back(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            jobs.git(source, "init", "-q")
            jobs.git(source, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                     "commit", "--allow-empty", "-qm", "initial")
            job = root / "job"
            job.mkdir()
            repo = jobs.edit_worktree(job, {"repo": str(source), "base": jobs.git(source, "rev-parse", "HEAD").strip()})
            (root / "bin").mkdir()
            (root / "bin" / "amos_fixture").write_text("#!/usr/bin/env ruby\nputs 'fixture works'\n")
            (root / "fixture.gemspec").write_text("""
Gem::Specification.new do |s|
  s.name = "amos_fixture"
  s.version = "1.0"
  s.summary = "Sandbox fixture"
  s.authors = ["Test"]
  s.files = ["bin/amos_fixture"]
  s.executables = ["amos_fixture"]
end
""")
            subprocess.run(["gem", "build", "fixture.gemspec"], cwd=root, check=True, capture_output=True)

            def local_registry(argv, cwd, **options):
                if worker_gems.FETCH_GEMS in argv:
                    self.assertNotEqual(cwd, repo)
                    if argv[-2] == "amos_fixture":
                        shutil.copyfile(root / "amos_fixture-1.0.gem", cwd / "amos_fixture-1.0.gem")
                    else:
                        (cwd / "broken-1.0.gem").write_bytes(b"invalid fixture")
                    return 0, ""
                return harness.process(argv, cwd, **options)

            self.assertIn("Successfully installed", coding_checks.install_gem(repo, "amos_fixture", "1.0", local_registry))
            installed = worker_gems.active(repo)
            with self.assertRaisesRegex(ValueError, "installation failed"):
                coding_checks.install_gem(repo, "broken", "1.0", local_registry)
            self.assertEqual(worker_gems.active(repo), installed)
            never_called = Mock(side_effect=AssertionError("unexpected download"))
            self.assertIn("already installed", coding_checks.install_gem(repo, "amos_fixture", "1.0", never_called))
            self.assertEqual(coding_checks.run_worktree_shell("amos_fixture", repo, harness.process, timeout=10),
                             (0, "fixture works\n"))
            self.assertEqual(coding_checks.run_check("amos_fixture", repo, harness.process, worker=True),
                             (0, "fixture works\n"))
            self.assertEqual(jobs.edit_patch(job, repo), b"")
