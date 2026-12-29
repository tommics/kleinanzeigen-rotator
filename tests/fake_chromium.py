#!/usr/bin/env python3
import os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
if os.environ.get("FAKE_CRASH"):
    print("kaputt"); sys.exit(7)
time.sleep(float(os.environ.get("FAKE_DELAY", 0)))
port = int(next(a for a in sys.argv if "debugging-port" in a).split("=")[1])
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
HTTPServer.allow_reuse_address = True
HTTPServer(("127.0.0.1", port), H).serve_forever()
