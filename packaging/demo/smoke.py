"""Verify a local, disposable StudyRoute demo without sending model requests."""

import argparse
import json
import re
from http.client import HTTPConnection


def check(port: int) -> None:
    host = "127.0.0.1"
    origin = f"http://{host}:{port}"

    def request(path, *, method="GET", expected=200, as_host=None):
        connection = HTTPConnection(host, port, timeout=5)
        headers = {"Origin": origin}
        if as_host:
            headers["Host"] = as_host
        body = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            body = b"{}"
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            if response.status != expected:
                raise SystemExit(f"{method} {path} returned {response.status}, expected {expected}")
            return response.read()
        finally:
            connection.close()

    status = json.loads(request("/api/status"))
    if status["shared_demo"] is not True or any(
        status[key] is not False
        for key in ("local_folders_enabled", "model_configured", "chat_model_configured")
    ):
        raise SystemExit("Expected a read-only demo without local folders or models")

    # Check the public port and actual JS bundle, not just the container health endpoint.
    assets = re.findall(rb'src="(/assets/[a-zA-Z0-9_.-]+\.js)"', request("/"))
    if not assets or not all(request(item.decode("ascii")) for item in assets):
        raise SystemExit("Missing browser application")
    home = json.loads(request("/api/workspace-default"))["project_id"]
    projects = json.loads(request("/api/projects"))
    if (
        len(projects) != 1
        or projects[0]["id"] != home
        or projects[0]["title"] != "共享样例（只读）"
    ):
        raise SystemExit("The workspace is not the isolated sample")
    # This payload cannot create a valid project even if demo enforcement regresses.
    blocked = json.loads(request("/api/projects", method="POST", expected=403))
    if blocked.get("detail") != "共享样例只读":
        raise SystemExit("Write rejected for an unexpected reason")
    request("/api/status", as_host="external.invalid", expected=403)
    print(f"OK {origin}/  demo, assets, isolated workspace, write and Host restrictions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18787)
    check(parser.parse_args().port)
