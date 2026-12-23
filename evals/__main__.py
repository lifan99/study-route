"""Explicit opt-in command line for StudyRoute evaluation."""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from .cases import CASE_IDS, Key, Obj, _dump, _object, load_bank
from .export import matching_cards, review_pack
from .journal import Journal
from .policy import grant_for
from .preflight import inspect
from .profile import GitUnavailable, freeze, load_profile
from .report import render
from .review import record, save_reassessment
from .revisions import revised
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
            choices=("quick", "standard", "full", "workflow", "resilience", "regression", "smoke"),
            default="standard",
        )
        p.add_argument("--case", action="append", default=[])
        p.add_argument("--tag", action="append", default=[])
        p.add_argument("--repeat", type=int, choices=(3, 5))
        p.add_argument("--profile", type=Path)
        p.add_argument("--budget-cny", type=_budget)
        p.add_argument("--live", action="store_true", help="仅 run 可实际发送请求")
    for command in ("draft", "confirm", "reproduce", "promote", "check-program"):
        p = commands.add_parser(command, allow_abbrev=False)
        if command == "check-program":
            p.add_argument("--case", required=True)
            continue
        p.add_argument("file", type=Path)
        if command == "confirm":
            p.add_argument("--expected", required=True, choices=("target_once",))
            p.add_argument("--forbid", required=True, choices=("other_edits",))
        if command == "promote":
            p.add_argument("--evidence", required=True)
            p.add_argument("--confirm", action="store_true", required=True)
    p = commands.add_parser("resume", allow_abbrev=False)
    p.add_argument("batch")
    p.add_argument("--live", action="store_true", required=True)
    p.add_argument("--profile", type=Path)
    for command in ("report", "export-review", "review", "replay"):
        p = commands.add_parser(command, allow_abbrev=False)
        p.add_argument("batch")
        if command == "report":
            p.add_argument("--compare")
        elif command in ("export-review", "replay"):
            p.add_argument("--case", required=True)
            p.add_argument("--ordinal", type=int, choices=range(1, 6), default=1)
        else:
            source = p.add_mutually_exclusive_group(required=True)
            source.add_argument("--input", type=Path)
            source.add_argument("--rubric", type=Path)
    return parser


class _ReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    key: Key
    decision: Obj


def _local(args):
    root = Path(os.environ["STUDYROUTE_EVAL_HOME"])
    j = Journal.open(root, args.batch)
    if args.command == "review":
        path = args.input or args.rubric
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid local input")
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object)
        if args.input:
            row = _ReviewInput.model_validate_json(_dump(raw))
            record(j, row.key, row.decision)
            revision = row.decision["revision"]
        else:
            revision = save_reassessment(j, raw)["rubric"]["revision"]
        return dict(batch=j.batch, revision=revision)
    suffix = uuid4().hex[:12]
    if args.command == "report":
        snapshot = j.snapshot()
        old = Journal.open(root, args.compare).snapshot() if args.compare else None
        path = render(snapshot, old, j.directory / f"report-{suffix}.html")
    elif args.command == "replay":
        from .replay import replay

        (key,) = [
            k for k in j.manifest.keys if k.case_id == args.case and k.ordinal == args.ordinal
        ]
        path = replay(j.batch, key, j.directory / f"replay-{suffix}.html")
    else:
        snapshot = j.snapshot()
        item = matching_cards(snapshot)[args.case]
        key = Key(item.case_id, item.revision, "primary", args.ordinal)
        grant = grant_for(item, j.manifest.profile, "export", "review")
        out = j.directory / f"review-{item.case_id}-{args.ordinal}-{suffix}.txt"
        path = review_pack(snapshot, key, grant, out)
    return dict(batch=j.batch, file=path.name)


def _selection(args):
    if args.repeat is not None and args.suite != "full":
        raise ValueError("repeat is only for full batches")
    if args.suite == "smoke":
        if args.case or args.tag:
            raise ValueError("the connection check has no filters")
        return (smoke(),), (Key("SMOKE", "v1", "primary", 1),), None
    if args.suite == "regression":
        from .regression import bank as regressions

        bank = regressions()
    else:
        bank = revised(load_bank(Path(__file__).with_name("bank")))
        if {c.case_id for c in bank} != CASE_IDS:
            raise ValueError("incomplete published bank")
        if args.suite == "resilience":
            from .variants import variants

            bank = variants(bank)
    keys = schedule(
        bank,
        args.suite,
        repeat=args.repeat or 3,
        only=frozenset(args.case),
        tags=frozenset(args.tag),
    )
    return bank, keys, is_partial(keys, args.suite, (c.case_id for c in bank))


def main(argv: list[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    if args.command in ("draft", "confirm", "reproduce", "promote", "check-program"):
        from .regression import command

        try:
            print(_dump(command(args)))
        except Exception:
            print("请核对本机追踪权限、私有目录、合成草稿和复现批次。", file=sys.stderr)
            return 2
        return 0
    if args.command == "replay":
        try:
            print(_dump(_local(args)))
        except Exception:
            print("本机回放不可用。请核对演练批次、授权和 Lite 环境。", file=sys.stderr)
            return 2
        return 0
    if args.command in ("report", "export-review", "review"):
        try:
            print(_dump(_local(args)))
        except (ValueError, KeyError, OSError, TypeError):
            print("请核对批次、题号、证据权限和本地复核文件。", file=sys.stderr)
            return 2
        return 0
    if args.command == "resume":
        from .recovery import published, resume

        journal = None
        try:
            journal = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), args.batch)
            profile = load_profile(args.profile) if args.profile else journal.manifest.profile
            result = resume(journal, profile, published(journal.manifest), live=args.live)
        except (KeyError, ValueError, OSError, TypeError):
            print("请核对原批次、授权、价格、代码和题包。禁止变更配置续测。", file=sys.stderr)
            return 2
        except (Exception, KeyboardInterrupt):
            print(
                _dump(dict(batch=journal.batch if journal else None, error="incomplete")),
                file=sys.stderr,
            )
            return 1
        print(_dump(result))
        return 0 if result["complete"] else 1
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
    except GitUnavailable:
        print(
            "无法核对 Git 版本。请使用 git clone 获取项目，并检查 Git 和工作区状态。",
            file=sys.stderr,
        )
        return 2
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
