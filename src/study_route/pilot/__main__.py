"""Operator console. Local commands only. No account administration over HTTP."""

import argparse
import getpass
import json
import os
import secrets
import sqlite3
import sys
import time
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from ..runtime.task_budget import Quote
from .auth import digest
from .recovery import backup, restore
from .registry import blocked, exclusive, provision_trial, report, request_stop
from .service import application


def _start(root, args):
    if not 1024 <= args.port <= 65535 or not 1 <= args.minutes <= 480:
        raise ValueError("请检查本机端口和会话时长（1 至 480 分钟）")
    web = Path(
        os.environ.get("STUDYROUTE_WEB_DIR", Path(__file__).resolve().parents[3] / "web/dist")
    )
    if not (web / "index.html").is_file():
        raise ValueError("请先构建受邀版网页")
    with exclusive(root) as trial:
        key = ""
        quote = None
        if trial.mode != "offline":
            if (
                not args.authorize
                or not args.rates
                or not sys.stdin.isatty()
                or min(args.rates) <= 0
                or max(args.rates) > 10**9
            ):
                raise ValueError("未单独授权真实服务或未确认每 token 最高单价，已拒绝启动")
            quote = Quote(1_048_576, *args.rates)
            key = getpass.getpass("本次专用 DeepSeek 凭据（不回显） ").strip()
        elif args.authorize or args.rates:
            raise ValueError("演练数据只能用于本机")
        app = application(root, trial, key=key, price=quote, duration=args.minutes * 60)
        print("study-route", trial.mode, f"http://127.0.0.1:{args.port}/", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="study-route-pilot")
    parser.add_argument("--root", type=Path, required=True, help="操作者独占的试用目录")
    commands = parser.add_subparsers(dest="op", required=True)
    init = commands.add_parser("init", help="新建两名学生，访问码只显示一次")
    init.add_argument("--mode", choices=["offline", "deepseek-flash"], default="offline")
    init.add_argument("--total", type=int, default=4_000_000)
    init.add_argument("--caps", nargs=2, type=int, metavar=("SUN", "MOON"), default=[2_000_000] * 2)
    serving = commands.add_parser("serve", help="单进程本机运行")
    serving.add_argument("--port", type=int, default=8765)
    serving.add_argument("--minutes", type=int, default=480)
    serving.add_argument("--authorize", action="store_true", help="仅限单独授权的外部服务")
    serving.add_argument(
        "--rates",
        type=int,
        nargs=2,
        metavar=("INPUT", "OUTPUT"),
        help="操作者核实过的最高输入、输出单价（微单位每 token）",
    )
    commands.add_parser("status", help="个人与整体记账，非实扣")
    for op in ["disable", "renew", "backup", "restore"]:
        sub = commands.add_parser(op)
        sub.add_argument("name", choices=["sun", "moon"])
        if op == "restore":
            sub.add_argument("snapshot")
    args = parser.parse_args()
    root = args.root.absolute()
    if root.resolve() != root or root.parent == root:
        raise ValueError("请指定独立目录，不可包含符号链接")
    if args.op == "init":
        result = provision_trial(
            root, dict(zip(("sun", "moon"), args.caps, strict=True)), args.total, mode=args.mode
        )
    elif args.op == "serve":
        _start(root, args)
        return
    elif args.op == "status":
        result = report(root)
    elif args.op == "disable":
        if not request_stop(root, args.name):
            for _ in range(50):
                if not report(root)["students"][args.name]["enabled"]:
                    break
                time.sleep(0.1)
            else:
                raise ValueError("已阻止登录。停用尚未确认，请核对状态并在正常停机后重试")
        result = report(root)["students"][args.name]
    elif args.op == "renew":
        with exclusive(root) as trial:
            if blocked(root, args.name) or not report(root)["students"][args.name]["enabled"]:
                raise ValueError("此人已停用")
            code = secrets.token_urlsafe(18)
            trial.member(args.name).login = digest(code)
            trial.write(root)
            result = {args.name: code}
    elif args.op == "backup":
        result = {"snapshot": backup(root, args.name)}
    else:
        result = restore(root, args.name, args.snapshot)
    print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except ValidationError:
        sys.exit("试用登记不合法，请核对身份、总额和个人额度")
    except ValueError as error:
        sys.exit(str(error))
    except (sqlite3.Error, OSError, KeyError):
        sys.exit("无法确认本地状态，请核对目录、空间归属、数据库与文件，不要覆盖原件")
