"""An ephemeral Chromium context with one addressable page per CLI conversation."""
import base64
from email.message import Message
from functools import wraps
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from urllib.parse import urldefrag, urlsplit

from computer_use import ScreenImage


def browser_operation(function):
    @wraps(function)
    def run(self, *args, **kwargs):
        try:
            from playwright.sync_api import Error
        except ImportError as error:
            raise ValueError("Install the CLI's Playwright dependency to use the browser.") from error
        try:
            return function(self, *args, **kwargs)
        except Error as error:
            raise ValueError(str(error).split("Call log:")[0][:500]) from error
    return run


class BrowserPage:
    def __init__(self, read_pdf_pages):
        self.read_pdf_pages = read_pdf_pages
        self.pdf_url = None
        self.pdf_status = None
        self.pdf_cache = None
        self.driver = None
        self.browser = None
        self.page = None

    def clear_pdf(self):
        self.pdf_url = None
        self.pdf_status = None
        if self.pdf_cache:
            self.pdf_cache.cleanup()
            self.pdf_cache = None

    def observe_navigation(self, response):
        request = response.request
        if not request.is_navigation_request() or request.frame != self.page.main_frame or 300 <= response.status < 400:
            return
        self.clear_pdf()
        if request.method != "GET" or not 200 <= response.status < 300 or urlsplit(response.url).scheme not in {"http", "https"}:
            return
        headers = response.headers
        media = headers.get("content-type", "").partition(";")[0].strip().lower()
        disposition = Message()
        disposition["Content-Disposition"] = headers.get("content-disposition", "")
        name = disposition.get_filename() or urlsplit(response.url).path
        if media == "application/pdf" or (media in {"application/octet-stream", "binary/octet-stream", ""}
                                            and name.lower().endswith(".pdf")):
            self.pdf_url = response.url
            self.pdf_status = response.status

    def close(self):
        self.clear_pdf()
        if self.driver:
            try:
                self.driver.stop()
            finally:
                self.driver = self.browser = self.page = None

    def current(self):
        if self.page is None or self.page.is_closed():
            raise ValueError("Open an HTTP(S) URL with browser_open first.")
        return self.page

    @browser_operation
    def browser_open(self, url):
        address = urlsplit(url)
        if address.scheme not in {"http", "https"} or not address.hostname or address.username or address.password:
            raise ValueError("Use an HTTP(S) URL without embedded credentials.")
        if self.page is None or self.page.is_closed() or not self.browser.is_connected():
            from playwright.sync_api import sync_playwright
            self.close()
            binary = Path("/usr/lib/chromium/chromium")
            executable = str(binary) if binary.is_file() else shutil.which("chromium")
            if not executable:
                raise ValueError("Chromium is required for browser tools.")
            self.driver = sync_playwright().start()
            try:
                self.browser = self.driver.chromium.launch(executable_path=executable, chromium_sandbox=True)
                self.page = self.browser.new_page(viewport={"width": 1152, "height": 800}, accept_downloads=False)
                self.page.set_default_timeout(6000)
                self.page.on("response", self.observe_navigation)
                self.page.on("popup", lambda popup: popup.close())
            except Exception:
                self.close()
                raise
        from playwright.sync_api import Error
        self.clear_pdf()
        try:
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=25000)
        except Error:
            # Chromium cancels navigation for an attachment after receiving its headers.
            if not self.pdf_url:
                raise
            response = None
        if self.pdf_url:
            return f"HTTP {self.pdf_status} | PDF | {self.pdf_url}\nUse browser_read with page_number (starts at 1), or browser_save_pdf to keep a copy."
        status = f"HTTP {response.status}" if response else "Navigation"
        return f"{status} | {self.page.url}\n{self.page.title()}"

    def pdf_file(self):
        if not self.pdf_url:
            raise ValueError("Open a PDF with browser_open first.")
        if self.pdf_cache:
            return Path(self.pdf_cache.name) / "document.pdf"
        page = self.current()
        url = self.pdf_url
        deadline = monotonic() + 45
        cache = TemporaryDirectory(prefix="amos-browser-pdf-")
        file = Path(cache.name) / "document.pdf"
        try:
            # Chromium exposes an HTML viewer shell in Response.body(). Read the
            # resource through the same isolated browser session, including its cookies.
            session = page.context.new_cdp_session(page)
            try:
                frame = session.send("Page.getFrameTree", timeout=6000)["frameTree"]["frame"]["id"]
                result = session.send("Network.loadNetworkResource", {
                    "frameId": frame, "url": url,
                    "options": {"disableCache": False, "includeCredentials": True},
                }, timeout=25000)["resource"]
                handle = result.get("stream")
                if not result["success"] or not handle:
                    raise ValueError(f"PDF retrieval failed: {result.get('httpStatusCode') or result.get('netErrorName')}.")
                try:
                    with file.open("wb") as output:
                        while True:
                            remaining = deadline - monotonic()
                            if remaining <= 0:
                                raise ValueError("The PDF transfer timed out.")
                            chunk = session.send("IO.read", {"handle": handle, "size": 256 * 1024},
                                                 timeout=min(remaining, 10) * 1000)
                            data = chunk["data"]
                            output.write(base64.b64decode(data) if chunk.get("base64Encoded") else data.encode())
                            if output.tell() > 64 * 1024 * 1024:
                                raise ValueError("PDF exceeds the 64 MiB browser document limit.")
                            if chunk["eof"]:
                                break
                finally:
                    session.send("IO.close", {"handle": handle}, timeout=6000)
            finally:
                session.detach()
            with file.open("rb") as source:
                if source.read(5) != b"%PDF-":
                    raise ValueError("The document response did not contain a PDF header. Inspect the source or choose another link.")
            if self.pdf_url != url:
                raise ValueError("The page navigated while reading the PDF. Read the current page again.")
        except BaseException:
            cache.cleanup()
            raise
        self.pdf_cache = cache
        return file

    @browser_operation
    def save_pdf(self, destination):
        if destination.suffix.lower() != ".pdf":
            raise ValueError("Choose a new workspace filename ending in .pdf.")
        source = self.pdf_file()
        with NamedTemporaryFile(dir=destination.parent) as staged:
            with source.open("rb") as opened:
                shutil.copyfileobj(opened, staged)
            staged.flush()
            os.link(staged.name, destination)
        return f"Saved {source.stat().st_size} PDF bytes to {destination} from {self.pdf_url}."

    @browser_operation
    def browser_read(self, offset=0, query="", page_number=None):
        if type(offset) is not int or offset < 0:
            raise ValueError("Use a nonnegative character offset.")
        page = self.current()
        if self.pdf_url:
            number = 1 if page_number is None else page_number
            if type(number) is not int or number < 1:
                raise ValueError("Use a positive PDF page number.")
            file = self.pdf_file()
            snapshot = self.read_pdf_pages(file, number, 1)
            title = f"{self.pdf_url} | PDF page {number}"
        else:
            if page_number is not None:
                raise ValueError("Page numbers apply to PDFs. Use offset for this web page.")
            snapshot = page.aria_snapshot(mode="ai")
            title = f"{page.url} | {page.title()}"
        if query:
            snapshot = "\n".join(line for line in snapshot.splitlines() if query.casefold() in line.casefold())
        portion = snapshot[offset:offset + 4800]
        more = f"\nContinue at offset {offset + len(portion)}." if offset + len(portion) < len(snapshot) else ""
        if self.pdf_url and not portion:
            return f"{title}\nNo matching text on this PDF page at offset {offset}. Choose another page_number or read without a query."
        return f"{title}\n{portion or 'No matching page content.'}{more}"

    def visible_page(self):
        page = self.current()
        if self.pdf_url and urldefrag(page.url).url != urldefrag(self.pdf_url).url:
            raise ValueError("This PDF is an attachment. Use browser_read or browser_save_pdf, or open another page.")
        return page

    @browser_operation
    def browser_action(self, action, ref="", value=""):
        page = self.visible_page()
        if action == "scroll":
            if value not in {"up", "down"}:
                raise ValueError("Use up or down.")
            page.mouse.wheel(0, 650 if value == "down" else -650)
        else:
            if not ref:
                raise ValueError("Use a ref from browser_read.")
            target = page.get_by_ref(ref)
            if action == "click":
                # Keep ordinary target=_blank links on the controlled page.
                link = target.evaluate("""el => {
                    const a = el.closest('a[href]');
                    return a && a.target === '_blank' ? a.href : null;
                }""")
                if link:
                    return self.browser_open(link)
                target.click()
            elif action == "fill":
                target.fill(value)
            elif action == "press":
                target.press(value)
            elif action == "select":
                target.select_option(label=value)
            else:
                raise ValueError("Use click, fill, press, select or scroll.")
        return f"Action sent. Use browser_read to inspect {self.pdf_url or page.url}."

    @browser_operation
    def browser_click_at(self, x, y):
        page = self.visible_page()
        size = page.viewport_size
        if type(x) is not int or type(y) is not int or not (0 <= x < size["width"] and 0 <= y < size["height"]):
            raise ValueError("Use coordinates inside the browser screenshot.")
        page.mouse.click(x, y)
        return f"Clicked ({x},{y}) inside {page.url}. Verify the result."

    @browser_operation
    def browser_screen(self):
        page = self.visible_page()
        image = page.screenshot(type="jpeg", quality=85, timeout=10000)
        return ScreenImage(f"Browser viewport 1152x800, CSS pixels, {page.url}", image)
