from pathlib import Path
import subprocess
import tempfile
import unittest

from harness import BLOCKED, Workspace
from project_map import ranked_map


class ProjectMapTest(unittest.TestCase):
    def test_cross_project_reference_and_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            api, client = (Path(temp) / name for name in ("api", "client"))
            for repo in (api, client):
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (api / "contract.py").write_text("class BillingEvent:\n    pass\n")
            (client / "test_wire.ts").write_text("export function parse(data: BillingEvent) { return data; }\n")
            (client / "secrets").mkdir()
            (client / "secrets/keys.py").write_text("class BillingEventSecret: pass\n")
            (client / "link.py").symlink_to(api / "contract.py")
            scopes = [Workspace(p, [], None, None) for p in (api, client)]
            result = ranked_map(scopes, "BillingEvent", BLOCKED)
            self.assertIn("BillingEvent:1", result)
            self.assertIn("parse:1", result)
            self.assertIn(f"related: {client / 'test_wire.ts'}", result)
            self.assertNotIn("keys.py", result)
            self.assertNotIn("link.py", result)
