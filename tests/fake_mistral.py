"""Stand-in for Mistral's /ocr and /models endpoints for the smoke test (tests/smoke.sh).

Every page image is answered with one text block over the middle of the
page, as if it held a handwritten line that Tesseract can't read. While
/tmp/fake-mistral-refuse exists it refuses like an exhausted account (401).
Each request adds a line to /tmp/fake-mistral-calls.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

TEXT = "Handgeschriebene Notiz Zimtschnecken"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # The key check at start lists the models.
        refused = os.path.exists("/tmp/fake-mistral-refuse")
        models = [{"id": "mistral-ocr-2512", "aliases": ["mistral-ocr-latest"]}, {"id": "mistral-large-4-0", "aliases": []}]
        data = json.dumps({"detail": "Unauthorized"} if refused else {"object": "list", "data": models}).encode()
        self.send_response(401 if refused else 200 if self.path == "/models" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open("/tmp/fake-mistral-calls", "a") as calls:
            calls.write(self.path + "\n")
        if os.path.exists("/tmp/fake-mistral-refuse"):
            data = b'{"detail": "Unauthorized"}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        ok = self.path == "/ocr" and body.get("include_blocks") and body["document"]["type"] == "image_url"
        page = {
            "index": 0,
            "markdown": TEXT,
            "blocks": [
                {"type": "text", "top_left_x": 0.1, "top_left_y": 0.4, "bottom_right_x": 0.9,
                 "bottom_right_y": 0.5, "content": TEXT}
            ],
        }
        data = json.dumps({"pages": [page]} if ok else {"detail": "unexpected request"}).encode()
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", 8999), Handler).serve_forever()
