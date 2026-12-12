"""Explicit opt-in command line for StudyRoute evaluation."""

import argparse
import os
import re
import sys
from pathlib import Path

from .cases import CASE_IDS, Key, _dump, load_bank
from .journal import Journal
from .preflight import inspect
from .profile import freeze, load_profile
from .runner import execute, smoke
from .suites import is_partial, schedule


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Argument strings, e.g. a private profile path, do not belong in logs.
        self.exit(2, "参数无效。使用 --help 查看选项。\n")


def _budget(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,6})?", value):
        raise ValueError("invalid currency amount")
    yuan, _, fraction = value.partition(".")
    amount = int(yuan) * 1_000_000 + int(fraction.ljust(6, "0"))
    if not 0 < amount < 2**63:
        raise ValueError("budget outside limits")
    return amount


def _parser():
    parser = _Parser(prog="python -m evals", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("preflight", "run"):
        p = commands.add_parser(command, allow_abbrev=False)
        p.add_argument(
            "--suite",
            choices=("quick", "standard", "full", "workflow", "smoke"),
            default="standard",
        )
        p.add_argument("--case", action="append", default=[])
        p.add_argument("--tag", action="append", default=[])
        p.add_argument("--repeat", type=int, choices=(3, 5))
        p.add_argument("--profile", type=Path)
        p.add_argument("--budget-cny", type=_budget)
        p.add_argument("--live", action="store_true", help="仅 run 可实际发送请求")
    return parser


def _selection(args):
    if args.repeat is not None and args.suite != "full":
        raise ValueError("repeat is only for full batches")
    if args.suite == "smoke":
        if args.case or args.tag:
            raise ValueError("the connection check has no filters")
        return (smoke(),), (Key("SMOKE", "v1", "primary", 1),), None
    bank = load_bank(Path(__file__).with_name("bank"))
    if {c.case_id for c in bank} != CASE_IDS:
        raise ValueError("incomplete published bank")
    keys = schedule(
        bank,
        args.suite,
        repeat=args.repeat or 3,
        only=frozenset(args.case),
        tags=frozenset(args.tag),
    )
    return bank, keys, is_partial(keys, args.suite)


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    try:
        bank, keys, partial = _selection(args)
        profile = load_profile(args.profile)
        info = inspect(bank, profile, keys, args.live, args.budget_cny)
        print(_dump(info | dict(suite=args.suite, partial=partial)), flush=True)
        if args.command == "preflight":
            return 0
        if not args.live or not info["live_ready"]:
            print("未启用实测或缺少必要权限、价格、能力、凭据或预算。", file=sys.stderr)
            return 2
        manifest = freeze(profile, bank, keys, True)
        if manifest.fingerprint != info["fingerprint"]:
            raise ValueError("changed inputs")
        journal = Journal.create(
            Path(os.environ["STUDYROUTE_EVAL_HOME"]), manifest, args.budget_cny
        )
    except (KeyError, ValueError, OSError):
        print("请核对题包、筛选条件、私有配置与独立测评目录。", file=sys.stderr)
        return 2
    try:
        result = execute(journal, profile, bank, live=True, suite=args.suite)
    except (Exception, KeyboardInterrupt):
        print(_dump(dict(batch=journal.batch, error="incomplete")), file=sys.stderr)
        return 1
    print(_dump(result))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
