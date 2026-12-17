"""Windows 便携版启动入口。"""

import argparse
import getpass
import os
import socket
import threading
import time
import webbrowser
from pathlib import Path


def _open_when_ready(server, url: str) -> None:
    for _ in range(200):
        if server.started:
            webbrowser.open(url)
            return
        time.sleep(0.1)


def main() -> int:
    import uvicorn

    from study_route.db import default_data_dir

    parser = argparse.ArgumentParser(description="启动 StudyRoute 本机工作台")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--configure-model", action="store_true")
    args = parser.parse_args()
    if args.configure_model:
        print("请填写你选用的兼容 Chat Completions 模型服务。配置仅在本次启动生效。")
        os.environ["STUDYROUTE_MODEL_BASE_URL"] = input("服务地址（包括 /v1）: ").strip()
        os.environ["STUDYROUTE_MODEL"] = input("模型名称: ").strip()
        os.environ["STUDYROUTE_MODEL_API_KEY"] = getpass.getpass("密钥（本地免密服务可留空）: ").strip()
    if args.data_dir:
        os.environ["STUDYROUTE_DATA_DIR"] = str(args.data_dir.resolve())
    os.environ["STUDYROUTE_DATA_DIR"] = str(default_data_dir())
    os.environ["STUDYROUTE_WEB_DIR"] = str(Path(__file__).resolve().parent / "web" / "dist")

    if not 0 <= args.port <= 65535:
        parser.error("端口需在 0 至 65535 之间")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError:
            print("端口不可用。请先关闭先前运行的 StudyRoute，或使用 --port 指定其他端口。")
            return 2
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config("study_route.app:create_app", factory=True, access_log=False, log_config=None)
        )
        url = f"http://127.0.0.1:{port}/"
        print(
            f"StudyRoute 地址 {url}\n数据目录 {os.environ['STUDYROUTE_DATA_DIR']}\n按 Ctrl+C 退出。", flush=True
        )
        if not args.no_browser:
            threading.Thread(target=_open_when_ready, args=(server, url), daemon=True).start()
        server.run(sockets=[listener])
        return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
