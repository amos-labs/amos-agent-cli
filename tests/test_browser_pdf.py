import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import tempfile
import threading
import unittest

from harness import BrowserPage, read_pdf_pages


@unittest.skipUnless(importlib.util.find_spec("playwright") and shutil.which("chromium") and shutil.which("pdftotext"),
                     "requires the CLI browser and PDF dependencies")
class BrowserPDFTest(unittest.TestCase):
    def test_inline_attachment_save_and_navigation(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "letter.pdf"
            data = b""

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path == "/redirect":
                        self.send_response(302)
                        self.send_header("Location", "/inline")
                        self.end_headers()
                        return
                    is_pdf = self.path in {"/inline", "/download", "/bad"}
                    if is_pdf and self.headers.get("Cookie") != "session=test":
                        self.send_error(403)
                        return
                    self.send_response(200)
                    if is_pdf:
                        if self.path == "/download":
                            self.send_header("Content-Disposition", 'attachment; filename="letter.pdf"')
                        self.send_header("Content-Type", "application/pdf" if self.path != "/download" else "application/octet-stream")
                        body = b"Incorrect document response" if self.path == "/bad" else data
                    else:
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Set-Cookie", "session=test; Path=/")
                        body = b'<h1>Cover</h1><p style="break-before:page">Second page evidence</p>'
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

                def log_message(self, *args):
                    pass

            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                origin = f"http://127.0.0.1:{server.server_port}"
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.addCleanup(server.shutdown)
                browser = BrowserPage(read_pdf_pages)
                self.addCleanup(browser.close)
                browser.browser_open(origin)
                data = browser.current().pdf()
                for path in ("/redirect", "/download"):
                    self.assertIn("browser_read", browser.browser_open(origin + path))
                    self.assertIn("Second page evidence", browser.browser_read(page_number=2))
                    self.assertIn("No matching text on this PDF page", browser.browser_read(query="Second page", page_number=1))
                    self.assertFalse(target.exists())
                    browser.save_pdf(target)
                    self.assertEqual(target.read_bytes(), data)
                    with self.assertRaises(FileExistsError):
                        browser.save_pdf(target)
                    target.unlink()
                    browser.browser_open(origin)
                    self.assertIn("Cover", browser.browser_read())
                    with self.assertRaisesRegex(ValueError, "Open a PDF"):
                        browser.save_pdf(target)
                browser.browser_open(origin + "/bad")
                with self.assertRaisesRegex(ValueError, "PDF header"):
                    browser.save_pdf(target)
                self.assertFalse(target.exists())
