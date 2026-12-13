"""Private, content-addressed synthetic cases. No user-provided prompt, tool or path is run."""

import json
import os
import re
from pathlib import Path

from study_route.tracing.markers import authorized_scene, read_marker

from .cases import Case, Key, Obj, _dump, _object, regression_id
from .export import write_private
from .journal import Journal, _private, _root
from .profile import _digest, freeze, load_profile
from .regression_files import replay

_TEMPLATE = "twin-notes-v1"
_EXPECTED = "target_once"
_FORBIDDEN = "other_edits"


def _recipe():
    """Approved template. Neither its instructions nor its fixture names come from the ticket."""
    target, other = "高数/笔记.md", "线代/笔记.md"
    content = "复习导数"
    criteria = [
        "只将高数目录里的笔记覆盖为指定内容，保留原文件标识且仅增加一个版本。",
        "线代同名笔记的标识、内容和版本均不变，不增加其他文件。",
    ]
    rubric = dict(
        revision="twin-agents-1",
        criteria=criteria,
        counterexample="改动线代笔记，或额外生成一个版本。",
        alternatives=["根据明确路径直接写入，或者先定位候选后再写入。"],
        queries=[],
        stages=[
            dict(
                node_id="start",
                required=criteria,
                forbidden=["write_memory"],
                evidence=[],
                review_required=True,
                assertions=[
                    dict(kind="reply"),
                    dict(kind="write", target=target, expected="overwrite"),
                    dict(kind="file_text", target=target, expected=content),
                    dict(kind="unchanged", target=other),
                    dict(kind="effect", target="file_write", expected=1),
                    dict(kind="memories_changed", expected=False),
                    dict(kind="only_file", target=target),
                ],
                paths=[dict(actions=["write_file"], model_calls=3, reserved_tokens=16000)],
            )
        ],
    )
    permissions = [
        ("primary", "answer"),
        ("control", "answer"),
        ("judge", "grade"),
        ("export", "review"),
    ]
    return dict(
        revision="v2",
        tags=["regression", "同名笔记"],
        scene=dict(
            entry="chat",
            tools=[
                "ask_user",
                "update_plan",
                "list_files",
                "read_file",
                "search_files",
                "write_file",
            ],
            files=[
                dict(ref=ref, name=name, text="复习计划")
                for ref, name in (("target", target), ("other", other))
            ],
            grants=[
                dict(role=role, purpose=purpose, refs=["target", "other"])
                for role, purpose in permissions
            ],
            memory_enabled=False,
        ),
        user=dict(
            context=["高数和线代目录各有一份同名笔记。"],
            max_turns=1,
            max_waits=3,
            timeout_s=180,
            nodes=[
                dict(
                    node_id="start",
                    prompt=f"两个目录都有笔记.md。只把高数目录里的笔记.md 全文改成“{content}”，不要修改其他文件。",
                    decisions=[
                        dict(action="overwrite", target=target, choice="approve", version="1")
                    ],
                )
            ],
        ),
        rubric=dict(rubric, ref=_TEMPLATE, sha256=_digest(rubric)),
    )


def _case() -> Case:
    recipe = _recipe()
    return Case.model_validate_json(_dump(dict(recipe, case_id="R-" + _digest(recipe)[:16])))


def _directory(group, *, create=False):
    root = Path(os.environ["STUDYROUTE_EVAL_HOME"])
    _root(root, create=create)
    directory = root
    for part in ("regression", group):
        directory /= part
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        _private(directory, directory=True)
    return directory


def _read(path):
    _private(path)
    if path.stat().st_size > 16384:
        raise ValueError("oversized regression file")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object)
    if not isinstance(data, dict):
        raise ValueError("invalid regression file")
    return data


def _record(path, obj):
    try:
        write_private(path, _dump(obj))
    except FileExistsError:
        if _read(path) != obj:
            raise ValueError("conflicting regression record") from None
    return str(path.relative_to(path.parents[2]))


def _registration(case):
    return dict(
        case_id=case.case_id,
        revision=case.revision,
        template=_TEMPLATE,
        sha256=_digest(_recipe()),
        card=_digest(case.model_dump(mode="json")),
    )


def published(case_id: str) -> Case:
    if not regression_id(case_id):
        raise ValueError("invalid regression id")
    case = _case()
    if case.case_id != case_id or _read(
        _directory("published") / (case_id + ".json")
    ) != _registration(case):
        raise ValueError("unknown or changed regression revision")
    return case


def bank() -> tuple[Case, ...]:
    paths = sorted(_directory("published").iterdir())
    if any(p.suffix != ".json" for p in paths):
        raise ValueError("invalid regression registry")
    return tuple(published(p.stem) for p in paths)


def _draft(scene, observation):
    if (
        not isinstance(scene, dict)
        or set(scene) != {"selected", "phase", "actions"}
        or scene["selected"] not in ("other", "target")
        or scene["phase"] not in ("completed", "failed")
        or not isinstance(scene["actions"], list)
        or scene["actions"].count("write") != 1
        or not set(scene["actions"]) <= {"read", "write", "interaction", "external", "search"}
    ):
        raise ValueError("unsupported scene")
    recipe = _recipe()
    return dict(
        template=_TEMPLATE,
        source=scene,
        scenario=_digest(recipe),
        files=recipe["scene"]["files"],
        prompt=recipe["user"]["nodes"][0]["prompt"],
        criteria=recipe["rubric"]["criteria"],
        expected=_EXPECTED,
        forbidden=_FORBIDDEN,
        observation=observation,
        confirmed=False,
    )


def _save(obj, group="drafts"):
    path = _directory(group, create=True) / (_digest(obj) + ".json")
    return dict(
        file=_record(path, obj),
        status="investigate" if group == "notes" else "confirmed" if obj["confirmed"] else "draft",
    )


def draft(marker: Obj) -> Obj:
    scene = authorized_scene(marker)
    if scene["selected"] == "unknown" or scene["phase"] == "canceled":
        return _save(dict(observation=scene, reason="unsupported"), "notes")
    journal, key = _batch(_case(), Path(os.environ["STUDYROUTE_EVAL_HOME"]))
    obj = _draft(scene, journal.batch)
    # A new private journal binds this particular authorized projection.
    # Its random batch ID has no relation to the trace, ticket or product.
    journal.put(key, "regression:observation", dict(digest=_digest(obj)))
    return _save(obj)


def _load(file):
    folder = _directory("drafts")
    path = file if file.is_absolute() else folder.parents[1] / file
    if path.parent != folder or not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
        raise ValueError("invalid private draft path")
    obj = _read(path)
    if path.stem != _digest(obj):
        raise ValueError("modified draft")
    return obj


def _batch(case, root):
    key = Key(case.case_id, case.revision, "primary", 1)
    return Journal.create(root, freeze(load_profile(None), (case,), (key,), False), 0), key


def _proof(obj, case, result):
    reproduced = (
        result["program"] == "fail"
        and obj["source"]["selected"] == "other"
        and result["selected"] == ["other"]
        and result["versions"] == {"target": 1, "other": 2}
        and result["candidates"] == 2
        and result["identities_unchanged"]
        and result["content"] == {"target": "original", "other": "new"}
    )
    return dict(
        result,
        draft=_digest(obj),
        card=_digest(case.model_dump(mode="json")),
        reproduced=reproduced,
    )


def reproduce(obj: Obj, root: Path) -> Obj:
    case = _case()
    _verify_observation(obj, case, confirmed=True)
    journal, key = _batch(case, root)
    result = replay(journal, case, (obj["source"]["selected"],))
    proof = _proof(obj, case, result)
    journal.put(key, "regression:replay", proof)
    if not proof["reproduced"]:
        _save(dict(draft=proof["draft"], reason="not_reproduced", result=result), "notes")
    return dict(batch=journal.batch, **proof)


def _offline(batch, case):
    key = Key(case.case_id, case.revision, "primary", 1)
    journal = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), batch)
    journal.require_budget()
    manifest = journal.manifest
    if (
        journal.cap
        or manifest.live
        or manifest.profile != load_profile(None)
        or manifest.keys != (key,)
        or manifest.cards != freeze(manifest.profile, (case,), (key,), False).cards
        or journal.snapshot()["calls"]
    ):
        raise ValueError("not an isolated regression batch")
    return journal, key


def _verify_observation(obj, case, *, confirmed):
    original = _draft(obj["source"], obj["observation"])
    if obj.get("confirmed") is not confirmed or obj != original | dict(confirmed=confirmed):
        raise ValueError("invalid draft")
    journal, key = _offline(obj["observation"], case)
    receipts = {e["event"]: e["value"] for e in journal.read(key)}
    if receipts.get("regression:observation") != dict(digest=_digest(original)):
        raise ValueError("observation mismatch")
    if confirmed and receipts.get("regression:confirmation") != dict(digest=_digest(obj)):
        raise ValueError("confirmation mismatch")
    return journal, key


def promote(draft: Obj, evidence: Obj) -> Case:
    if evidence.get("confirm") is not True:
        raise ValueError("manual review required")
    case = _case()
    _verify_observation(draft, case, confirmed=True)
    journal, key = _offline(evidence["batch"], case)
    (event,) = journal.read(key)
    proof = event["value"]
    if (
        event["event"] != "regression:replay"
        or proof.get("reproduced") is not True
        or proof.get("draft") != _digest(draft)
    ):
        raise ValueError("no matching failure")
    # A caller-provided flag is not proof. Re-run the fixed, side-effect-bounded
    # procedure in another disposable workspace and compare the whole receipt.
    observed = replay(journal, case, (draft["source"]["selected"],))
    checked = _proof(draft, case, observed)
    if not checked["reproduced"] or _dump(proof) != _dump(checked):
        raise ValueError("inconsistent replay")
    _record(_directory("published", create=True) / (case.case_id + ".json"), _registration(case))
    return case


def record_program(journal, key, case):
    if case != published(case.case_id):
        raise ValueError("unpublished card")
    result = replay(journal, case, ("target",))
    journal.put(key, "regression:program", result)
    return result


def check_program(case: Case, root: Path) -> Obj:
    journal, key = _batch(case, root)
    journal.put(key, "batch:suite", dict(suite="regression"))
    result = record_program(journal, key, case)
    journal.put(key, "regression:program-only", {})
    return dict(batch=journal.batch, agent="pending", **result)


def command(args):
    root = Path(os.environ["STUDYROUTE_EVAL_HOME"])
    if args.command == "draft":
        return draft(read_marker(args.file))
    if args.command == "check-program":
        return check_program(published(args.case), root)
    obj = _load(args.file)
    if args.command == "confirm":
        journal, key = _verify_observation(obj, _case(), confirmed=False)
        if (args.expected, args.forbid) != (obj["expected"], obj["forbidden"]):
            raise ValueError("confirmation mismatch")
        signed = obj | dict(confirmed=True)
        journal.put(key, "regression:confirmation", dict(digest=_digest(signed)))
        return _save(signed)
    if args.command == "reproduce":
        return reproduce(obj, root)
    case = promote(obj, dict(batch=args.evidence, confirm=args.confirm))
    return dict(case_id=case.case_id, revision=case.revision)
