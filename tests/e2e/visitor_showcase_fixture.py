"""Local TLS browser fixture. The only provider is the synthetic Unix-socket fixture."""

import sys
from pathlib import Path

import uvicorn
from test_visitor_entry import fake_supplier, sample_server, serve

from study_route.showcase.broker import make_app

if __name__ == "__main__":
    root = Path(sys.argv[1])
    port = int(sys.argv[2])
    sample, peer = root / "s.sock", root / "p.sock"
    with serve(sample_server, sample), serve(fake_supplier, peer):
        app = make_app(
            origin=f"https://localhost:{port}",
            sample=sample,
            peer=peer,
            web=Path.cwd() / "web/dist",
            temp=root,
        )
        uvicorn.run(
            app,
            host="127.0.0.1",
            port=port,
            ssl_keyfile=root / "key",
            ssl_certfile=root / "cert",
            access_log=False,
            log_level="critical",
        )
