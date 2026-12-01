"""An ephemeral Chromium context with one addressable page per CLI conversation."""
from functools import wraps
from pathlib import Path
import shutil
from urllib.parse import urlsplit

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
    def __init__(self):
        self.driver = None
        self.browser = None
        self.page = None

    def close(self):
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
                self.page.on("popup", lambda popup: popup.close())
            except Exception:
                self.close()
                raise
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=25000)
        status = f"HTTP {response.status}" if response else "Navigation"
        return f"{status} | {self.page.url}\n{self.page.title()}"

    @browser_operation
    def browser_read(self, offset=0, query=""):
        if type(offset) is not int or offset < 0:
            raise ValueError("Use a nonnegative character offset.")
        page = self.current()
        snapshot = page.aria_snapshot(mode="ai")
        if query:
            snapshot = "\n".join(line for line in snapshot.splitlines() if query.casefold() in line.casefold())
        portion = snapshot[offset:offset + 4800]
        more = f"\nContinue at offset {offset + len(portion)}." if offset + len(portion) < len(snapshot) else ""
        return f"{page.url} | {page.title()}\n{portion or 'No matching page content.'}{more}"

    @browser_operation
    def browser_action(self, action, ref="", value=""):
        page = self.current()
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
        return f"Action sent to {page.url}. Use browser_read to verify."

    @browser_operation
    def browser_click_at(self, x, y):
        page = self.current()
        size = page.viewport_size
        if type(x) is not int or type(y) is not int or not (0 <= x < size["width"] and 0 <= y < size["height"]):
            raise ValueError("Use coordinates inside the browser screenshot.")
        page.mouse.click(x, y)
        return f"Clicked ({x},{y}) inside {page.url}. Verify the result."

    @browser_operation
    def browser_screen(self):
        page = self.current()
        image = page.screenshot(type="jpeg", quality=85, timeout=10000)
        return ScreenImage(f"Browser viewport 1152x800, CSS pixels, {page.url}", image)
