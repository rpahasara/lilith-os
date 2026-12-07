#!/usr/bin/env python3
"""A4 DEV acceptance: a loopback OpenAI-compatible provider that answers career classifications deterministically.

It requires the synthetic classifier key, counts requests (no prompt is stored) and records only the request shape
(model, message roles, n, stream, tools present) to prove what the isolated classifier sends."""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PORT, KEY_FILE, LOG = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
REPLY = {"company": "Synthetic Org B", "role": "TEST_ONLY Data Engineer", "stage": "screening",
         "recruiter_name": None, "confidence": 0.88}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        ok = self.headers.get("authorization") == "Bearer " + KEY_FILE.read_text().strip()
        shape = {"auth_ok": ok, "path": self.path, "model": body.get("model"),
                 "roles": [m.get("role") for m in body.get("messages", [])], "n": body.get("n"),
                 "stream": body.get("stream"), "tools": "tools" in body}
        with open(LOG, "a") as fh:
            fh.write(json.dumps(shape) + "\n")
        if not ok:
            self.send_response(401)
            self.end_headers()
            return
        out = json.dumps({"choices": [{"message": {"role": "assistant", "content": json.dumps(REPLY)}}]}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
