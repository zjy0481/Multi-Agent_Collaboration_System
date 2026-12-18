"""Drive a synthetic form inside the isolated validation container."""

import functools
import http.server
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading

PAGE = """<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">
<form><input required aria-label="Room"><button>Book</button></form><output></output>
<script>
const bookings = new Set()
document.querySelector("form").onsubmit = event => {
    event.preventDefault()
    const room = document.querySelector("input").value
    document.querySelector("output").textContent = bookings.has(room) ? "conflict" : "reserved " + room
    bookings.add(room)
}
</script>"""


def exercise_form(url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path="/usr/bin/chromium", headless=True,
            args=["--no-sandbox", "--single-process", "--no-zygote", "--disable-gpu",
                  "--disable-dev-shm-usage", "--disable-background-networking", "--disable-extensions",
                  "--disable-breakpad", "--renderer-process-limit=1", "--js-flags=--single-threaded"],
        )
        try:
            page = browser.new_page()
            page.set_default_timeout(10_000)
            page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            page.get_by_label("Room").fill("A101")
            button = page.get_by_role("button", name="Book")
            button.click()
            output = page.locator("output")
            booked = output.inner_text() == "reserved A101"
            button.click()
            conflict = output.inner_text() == "conflict"
            return [{"id": "booking", "passed": booked}, {"id": "conflict", "passed": conflict}]
        finally:
            browser.close()


def main():
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    os.environ.update(HOME="/scratch", TMPDIR="/scratch", UV_THREADPOOL_SIZE="1",
                      NODE_OPTIONS="--v8-pool-size=1")
    with tempfile.TemporaryDirectory(dir="/scratch", prefix="browser-smoke-") as directory:
        # Standalone smoke uses the fixture. QA must exercise the supplied file.
        page = Path(sys.argv[1]).read_text(encoding="utf-8") if len(sys.argv) > 1 else PAGE
        Path(directory, "index.html").write_text(page, encoding="utf-8")
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
        with socketserver.TCPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                checks = exercise_form(f"http://127.0.0.1:{server.server_address[1]}/")
            finally:
                server.shutdown()
                thread.join()
    passed = sum(check["passed"] for check in checks)
    print("HARNESS_ASSERTIONS", json.dumps({"total": len(checks), "passed": passed,
                                          "failed": len(checks) - passed, "assertions": checks}))


if __name__ == "__main__":
    main()
