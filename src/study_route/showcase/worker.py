"""One process per temporary visitor. Its only network transport is the provider socket."""

import sys
from pathlib import Path

import httpx
import uvicorn

from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app

from . import MODEL, PROVIDER


class ProviderSocket(httpx.BaseTransport):
    """Forward only model validation and chat completions to the dedicated fixed upstream."""

    def __init__(self, path):
        self.inner = httpx.HTTPTransport(uds=path, retries=0, trust_env=False)

    def handle_request(self, request):
        target = (request.method, str(request.url))
        allowed = {("GET", PROVIDER + "/models"), ("POST", PROVIDER + "/chat/completions")}
        if target not in allowed:
            raise httpx.UnsupportedProtocol("Unsupported provider operation")
        inner = httpx.Request(
            request.method,
            "http://localhost" + request.url.path,
            headers={
                "Authorization": request.headers["Authorization"],
                "Content-Type": "application/json",
            },
            content=request.read(),
            extensions=request.extensions,
        )
        return self.inner.handle_request(inner)

    def close(self):
        self.inner.close()


def serve():
    root, peer = map(Path, sys.argv[1:3])
    raw = sys.stdin.buffer.readline(512).strip()
    if not (8 <= len(raw) <= 256 and raw.isascii() and all(32 < b < 127 for b in raw)):
        return 2
    key = raw.decode("ascii")
    transport = ProviderSocket(str(peer))
    try:
        with httpx.Client(
            transport=ProviderSocket(str(peer)), timeout=6, follow_redirects=False
        ) as check:
            response = check.get(PROVIDER + "/models", headers={"Authorization": "Bearer " + key})
            if response.status_code in (401, 403):
                return 2
            if response.status_code != 200 or not isinstance(response.json().get("data"), list):
                return 3
    except Exception:
        return 3
    config = dict(base_url=PROVIDER, model=MODEL, api_key=key, transport=transport)
    gate = ChatGateway(
        model=ChatModelGateway(enabled=True, **config), all_model_projects=True, open_admission=True
    )
    app = create_app(
        root / "data",
        model=OpenAICompatibleModel(**config),
        chat_gateway=gate,
        runtime_v2=True,
        research_sources={},
        enabled_activities={"chat"},
    )
    uvicorn.run(app, uds=str(root / "app.sock"), access_log=False, log_level="critical", ws="none")
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
