from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from edit_steps import EditSteps
from harness import Workspace
from session import Session


class EditStepsTest(unittest.TestCase):
    def test_restore_across_checkouts_survives_reopen_and_guards_later_changes(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            root = Path(temp)
            app = root / "client"
            app.mkdir()
            ws = Workspace(root, [], None, None)
            secondary = Workspace(app, [], None, None)
            ws.projects[app] = secondary
            session = Session(root / "conversation.json", load=False)
            session.history = [{"role": "user", "content": "Keep the conversation"}]
            session.save()
            secondary.edit_session = session
            path = app / "client.py"
            path.write_bytes(b"field = 'old'\r\n")
            path.chmod(0o751)
            ws.apply_edit(str(path), "old", "rows")
            journal = EditSteps(session.path)
            step = journal.entries()[0]["id"]
            path.write_text("my later change")
            with self.assertRaisesRegex(ValueError, "changed after"):
                journal.restore(step, ws.projects)
            self.assertEqual(path.read_text(), "my later change")
            path.write_bytes(b"field = 'rows'\r\n")
            journal.restore(step, ws.projects)
            self.assertEqual(path.read_bytes(), b"field = 'old'\r\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o751)
            self.assertIn("Keep the conversation", session.path.read_text())
            ws.apply_edit(str(app / "new.py"), "", "created")
            journal.restore(journal.entries()[0]["id"], ws.projects)
            self.assertFalse((app / "new.py").exists())
