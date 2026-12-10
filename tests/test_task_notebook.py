import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from progress_watch import field_observation
from session import Session
from task_notebook import fit_model_history, open_notebook, with_saved_evidence


class NotebookTest(unittest.TestCase):
    def test_large_latest_result_keeps_recoverable_evidence_and_call_id(self):
        call = {"role": "assistant", "tool_calls": [{"id": "one"}]}
        result = {"role": "tool", "tool_call_id": "one", "content": "x" * 5000}
        prompt = [{"role": "user", "content": "Keep the original request"}, call, result]
        self.assertIs(fit_model_history(prompt, [], 1700, {id(result): 9}), prompt)
        fitted = fit_model_history(prompt, [], 1700, {id(result): 9}, clip_latest=True)
        self.assertEqual(fitted[:2], prompt[:2])
        self.assertEqual(fitted[-1]["tool_call_id"], "one")
        self.assertIn("note-9", fitted[-1]["content"])
        self.assertLessEqual(len(json.dumps([fitted, []])), 1700)
        self.assertEqual(len(result["content"]), 5000)

    def test_shared_prompt_budget_recalls_source_bodies_without_changing_history(self):
        task = {"role": "user", "content": "Investigate the mismatch."}
        prompt = [{"role": "system", "content": "Investigate."}, task]
        with open_notebook(None, private=False) as book:
            self.assertIs(with_saved_evidence(book, prompt, [], None, task, ""), prompt)
            book.save("remote", "", "mcp_use {}", "superseded value")
            book.save("remote", "", "mcp_use {}", "The remote observation. " * 400)
            book.save("file", "", "read_file {}", "The file observation. " * 400)
            book.scope = "other agent"
            book.save("foreign", "", "read_file {}", "foreign data")
            book.scope = ""
            for original in (prompt, [{"role": "user", "content": "Produce the final report."}]):
                enriched = with_saved_evidence(book, original, [], 5000, task, "")
                result = enriched[-1]["content"]
                self.assertLessEqual(len(result), 5000)
                for expected in ("The remote observation.", "The file observation.", "note-2", "note-3"):
                    self.assertIn(expected, result)
                for absent in ("superseded value", "foreign data", "Saved task observations"):
                    self.assertNotIn(absent, original[-1]["content"])
                self.assertNotIn("superseded value", result)
                self.assertNotIn("foreign data", result)
            self.assertIs(with_saved_evidence(book, prompt, [{"schema": "x" * 5000}], 5000, task, ""), prompt)
            visible = [*prompt, {"role": "tool", "content": "The remote observation. " * 400 + "The file observation. " * 400}]
            self.assertIs(with_saved_evidence(book, visible, [], None, task, ""), visible)

    def test_scope_and_private_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = Session(root / "session.json")
            session.start(root, "Check one record")
            with open_notebook(session, private=True) as book:
                self.assertIsNone(book)
            with open_notebook(session.in_memory(), private=False) as book:
                book.save("call", "", "lookup", "volatile content")
            self.assertFalse((root / "notebooks").exists())
            with open_notebook(session, private=False) as book:
                book.scope = "coding"
                book.save("call", "", "lookup", "test\x00é")
                self.assertTrue(book.page("note-1", 4, 2).endswith("\x00é"))
                book.scope = "different capabilities"
                self.assertEqual(book.latest(), 0)
                self.assertIsNone(book.previous("call"))
                self.assertEqual(book.context("test", 1, 1000), "")
                with self.assertRaises(ValueError):
                    book.page("note-1", 0, 5)

    def test_quoted_and_structured_receipts_respect_scope_and_provenance(self):
        with open_notebook(None, private=False) as book:
            payload = {"rows": [{"name": "example"}], "total": 31, "next": {"offset": 1}}
            body = json.dumps({"content": [{"type": "text", "text": json.dumps(payload)}]})
            book.save("find", "", "mcp_find {}", body)
            self.assertIsNone(book.observation("note-1", ""))
            book.save("service", "", 'mcp_use {"handle":"fixture:records","arguments":{}}', body)
            row = book.observation(quote='"name": "example"')
            self.assertEqual(row["id"], 2)
            self.assertEqual(field_observation(row["body"], "rows"), "rows: 1 returned rows")
            self.assertEqual(field_observation(row["body"], "next.offset"), "next.offset: 1")
            with self.assertRaises(ValueError):
                field_observation(row["body"], "count")
            with self.assertRaises(ValueError):
                field_observation(json.dumps({"isError": True, "structuredContent": payload}), "rows")
            book.scope = "restricted"
            self.assertIsNone(book.observation("note-2", ""))
            self.assertEqual(book.external_context(), "")

    def test_review_shows_sibling_records_and_selectable_fields_after_compaction(self):
        with open_notebook(None, private=False) as book:
            book.scope = "first"
            for number, title in ((1, "Old"), (2, "Second"), (3, "Third"), (1, "Updated")):
                args = {"handle": "fixture:cases", "arguments": {"action": "show", "id": number}}
                record = {"case": {"id": number, "title": title, "body": "x" * 2000}, "thread": []}
                result = json.dumps({"content": [{"type": "text", "text": json.dumps(record)}]})
                book.save(str(number), "", "mcp_use " + json.dumps(args), result)
            book.scope = "other"
            book.save("1", "", "fixture__cases {}", '{"case":{"title":"Unrelated"}}')
            book.scope = "first"
            panel = book.external_context()
            self.assertEqual(panel.count("fixture:cases"), 3)
            for title in ("Updated", "Second", "Third"):
                self.assertIn("case.title: " + title, panel)
            for text in ("note-1 ", "Unrelated", "Old", "case.body"):
                self.assertNotIn(text, panel)
            self.assertIn("thread: 0 returned rows", panel)
            with self.assertRaisesRegex(ValueError, "case.title"):
                field_observation(result, "title")
            self.assertEqual(field_observation(result, "case.title"), 'case.title: "Updated"')

    def test_unavailable_storage_preserves_checkpoint_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = Session(root / "session.json")
            session.start(root, "Keep working")
            (root / "notebooks").write_text("cannot create notebook directory")
            with open_notebook(session, private=False) as book, contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertIsNone(book.save("call", "", "lookup", "sample"))
                self.assertEqual(book.context("sample", 1, 500), "")
                self.assertIn("Using the session checkpoint", output.getvalue())
