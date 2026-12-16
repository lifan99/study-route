"""A loopback-only counting model for the formal study HTTP and browser tests."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from study_route.agent.runtime import OpenAICompatibleModel


@contextmanager
def provider(respond):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name = data["response_format"]["json_schema"]["name"]
            requests.append(name)
            status, body = respond(name, data)
            packet = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(packet)))
            self.end_headers()
            self.wfile.write(packet)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                OpenAICompatibleModel(
                    base_url=f"http://127.0.0.1:{server.server_port}/v1", model="fixed"
                ),
                requests,
            )
        finally:
            server.shutdown()
            thread.join()
