"""Only one engine, and only ours.

Midify refuses to start a second engine, because a second one runs start-up cleaning and
removes working files the first one's song may still need. The question it asked to decide
was whether anything at all was listening on its port. An unrelated program of Neil's on
8765 was enough: Midify started no engine, pointed its window at that program, and opened
showing a page titled "WiFi Lab".
"""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import desktop  # noqa: E402


def serve(reply, code=200):
    """A throwaway server that answers /api/status with whatever is given."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):                                   # noqa: N802
            body = json.dumps(reply).encode() if reply is not None else b"<html>nope</html>"
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


MIDIFY_SAYS = {"models_ready": True, "models_state": "ready", "models_error": None,
               "busy": False, "queued": 0, "disk_free": 1, "ytdlp": "x",
               "modes": {"piano": "Piano"}, "melody_programs": {}, "library": "/x",
               "version": "1.11.0"}


class ItIsOnlyOursThatCounts(unittest.TestCase):
    def test_our_own_engine_is_recognised(self):
        httpd, url = serve(MIDIFY_SAYS)
        try:
            self.assertTrue(desktop.already_running(url))
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_someone_elses_web_app_on_the_port_is_not_mistaken_for_ours(self):
        # What actually happened: a project of Neil's called WiFi Lab, on 8765.
        httpd, url = serve({"error": "not found"})
        try:
            self.assertFalse(desktop.already_running(url),
                             "another program's reply was treated as Midify's engine")
            self.assertTrue(desktop.port_in_use(url),
                            "the port is busy, which is why this case exists at all")
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_a_plain_web_page_on_the_port_is_not_mistaken_for_ours(self):
        httpd, url = serve(None)
        try:
            self.assertFalse(desktop.already_running(url))
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_something_half_like_ours_is_still_not_ours(self):
        httpd, url = serve({"version": "1.11.0", "busy": False})
        try:
            self.assertFalse(desktop.already_running(url),
                             "a version field alone is not enough to be our engine")
        finally:
            httpd.shutdown(); httpd.server_close()

    def test_nothing_on_the_port_at_all(self):
        httpd, url = serve(MIDIFY_SAYS)
        httpd.shutdown()
        httpd.server_close()
        self.assertFalse(desktop.already_running(url))
        self.assertFalse(desktop.port_in_use(url))

    def test_the_busy_port_case_is_handled_rather_than_ignored(self):
        source = Path(ROOT / "app" / "desktop.py").read_text()
        start = source[source.index("def start_engine"):]
        self.assertIn("show_problem", start,
                      "a port held by something else should be explained, not opened onto")


class TheExplanationActuallyAppears(unittest.TestCase):
    """The message has to replace the page, not depend on the page already being there.

    It used to poke JavaScript into the loading screen. That screen loads asynchronously, so
    the script could run before it existed, change nothing, and say nothing about it: the
    window then sat on "Starting up..." for ever with the real reason never shown.
    """

    def test_it_loads_a_page_rather_than_editing_one(self):
        src = (ROOT / "app" / "desktop.py").read_text()
        body = src[src.index("def show_problem"):]
        body = body[:body.index("\n\n\ndef ")]
        self.assertIn("loadHTMLString", body)
        self.assertNotIn("evaluateJavaScript", body,
                         "editing the old page can silently do nothing")

    def test_the_page_it_builds_carries_the_words(self):
        loaded = {}

        class PretendWeb:
            def loadHTMLString_baseURL_(self, page, _base):
                loaded["page"] = page

        desktop.show_problem(PretendWeb(), "Another program is using port 8765.")
        self.assertIn("Another program is using port 8765.", loaded["page"])
        self.assertIn("<main", loaded["page"], "it should be a whole page")
        self.assertNotIn("Starting up", loaded["page"], "the old words have to go")

    def test_awkward_characters_cannot_break_the_page(self):
        loaded = {}

        class PretendWeb:
            def loadHTMLString_baseURL_(self, page, _base):
                loaded["page"] = page

        desktop.show_problem(PretendWeb(), 'quote " and <script>alert(1)</script> & more')
        self.assertNotIn("<script>", loaded["page"])
        self.assertIn("&lt;script&gt;", loaded["page"])


class ItFindsADoor(unittest.TestCase):
    """A port is not ours to assume. One was held for hours and Midify would not open at all."""

    def test_the_usual_port_is_still_the_first_choice(self):
        desktop.os.environ.pop("CLAVINOVA_PORT", None)
        real_busy, real_ours = desktop.port_in_use, desktop.already_running
        desktop.port_in_use = lambda url: False
        desktop.already_running = lambda url: False
        try:
            self.assertEqual(desktop.pick_a_port(), desktop.PORTS[0])
        finally:
            desktop.port_in_use, desktop.already_running = real_busy, real_ours

    def test_our_own_engine_is_found_wherever_it_is(self):
        desktop.os.environ.pop("CLAVINOVA_PORT", None)
        real_busy, real_ours = desktop.port_in_use, desktop.already_running
        desktop.port_in_use = lambda url: True
        desktop.already_running = lambda url: url.endswith(str(desktop.PORTS[2]))
        try:
            self.assertEqual(desktop.pick_a_port(), desktop.PORTS[2],
                             "a second window should join the engine already running")
        finally:
            desktop.port_in_use, desktop.already_running = real_busy, real_ours

    def test_a_squatter_on_the_usual_port_moves_it_along_rather_than_stopping_it(self):
        desktop.os.environ.pop("CLAVINOVA_PORT", None)
        real_busy, real_ours = desktop.port_in_use, desktop.already_running
        desktop.already_running = lambda url: False
        desktop.port_in_use = lambda url: url.endswith(str(desktop.PORTS[0]))
        try:
            self.assertEqual(desktop.pick_a_port(), desktop.PORTS[1])
        finally:
            desktop.port_in_use, desktop.already_running = real_busy, real_ours

    def test_convertifys_port_is_left_alone(self):
        self.assertNotIn(8766, desktop.PORTS, "that one belongs to the other app")

    def test_a_port_asked_for_on_purpose_is_obeyed(self):
        desktop.os.environ["CLAVINOVA_PORT"] = "9123"
        try:
            self.assertEqual(desktop.pick_a_port(), 9123)
        finally:
            desktop.os.environ.pop("CLAVINOVA_PORT", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
