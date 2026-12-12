"""Synthetic, disposable cards. No product service or released bank required."""

import hashlib
import json

import pytest

from evals.cases import Key, load_bank
from evals.suites import is_partial, schedule


def pin(ref, resource):
    payload = json.dumps(resource, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "ref": ref,
        "revision": resource["revision"],
        "sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }


@pytest.fixture
def sample():
    return {
        "materials": {
            "doc": {"revision": "v2", "title": "教材", "library": "L", "pages": ["相似", "原文"]}
        },
        "pages": {
            "web": {
                "revision": "v1",
                "title": "公告",
                "url": "https://test.invalid/",
                "queries": ["公告"],
                "summary": "摘要",
                "body": "正文",
            }
        },
        "rubrics": {
            "grade": {
                "revision": "r2",
                "criteria": ["能核对"],
                "counterexample": "伪造",
                "stages": [
                    {
                        "node_id": "first",
                        "required": ["引原文"],
                        "forbidden": ["误引"],
                        "evidence": [{"ref": "doc", "revision": "v2", "page": 2, "quote": "原文"}],
                        "assertions": [{"kind": "citation", "target": "doc"}],
                        "paths": [
                            {
                                "actions": ["search_materials"],
                                "model_calls": 4,
                                "reserved_tokens": 16000,
                            }
                        ],
                    }
                ],
                "alternatives": ["同义说明"],
                "queries": ["原文"],
            }
        },
        "card": {
            "case_id": "B01",
            "revision": "r1",
            "tags": ["引用", "阅读"],
            "scene": {
                "entry": "chat",
                "tools": ["search_materials", "web_fetch", "kb_files"],
                "web_enabled": True,
                "grants": [{"role": "primary", "purpose": "answer", "refs": ["doc"]}],
            },
            "user": {
                "context": ["核实"],
                "max_turns": 2,
                "max_waits": 1,
                "timeout_s": 30,
                "nodes": [{"node_id": "first", "prompt": "查教材"}],
            },
        },
    }


def write(root, data, ids=("B01",)):
    for name in ("materials", "pages", "rubrics"):
        (root / f"{name}.json").write_text(json.dumps(data[name]), encoding="utf-8")
    card = data["card"]
    for name in ("materials", "pages"):
        card["scene"].setdefault(name, [pin(k, v) for k, v in data[name].items()])
    card.setdefault("rubric", pin("grade", data["rubrics"]["grade"]))
    lines = []
    for cid in ids:
        item = {**card, "case_id": cid}
        if cid != "B01":
            item["tags"] = ["阅读"]
        if cid.startswith("W"):
            item["scene"] = dict(card["scene"], entry="solve" if cid == "W01" else "research")
        lines.append(json.dumps(item))
    (root / "v1.jsonl").write_text("\n".join(lines), encoding="utf-8")
    return root


@pytest.fixture
def bank(tmp_path, sample):
    ids = [
        f"{letter}{i:02}"
        for letter, count in zip("ABCDEFGHW", (5, 6, 5, 5, 4, 6, 5, 4, 2), strict=True)
        for i in range(1, count + 1)
    ]
    return load_bank(write(tmp_path, sample, reversed(ids)))


def test_counts(bank):
    std = schedule(bank, "standard")
    assert len({k.case_id for k in std[:40]}) == 40 and len(std) == 50
    assert [k.case_id for k in std[40:]] == ["B01", "D01", "F01", "G01", "H01"] * 2
    assert [k.ordinal for k in std] == [1] * 40 + [2] * 5 + [3] * 5
    assert [k.case_id for k in schedule(bank, "quick")] == [f"{group}01" for group in "ABCDEFGH"]
    assert [k.case_id for k in schedule(bank, "workflow")] == ["W01", "W02"]
    full = schedule(bank, "full")
    assert len(full) == 126 and full[42] == Key("A01", "r1", "primary", 2)
    assert len(schedule(bank, "full", repeat=5)) == 210
    assert not is_partial(std, "standard")


def test_filtered_retests_preserve_identity_and_mark_subset(bank):
    keys = schedule(
        bank, "standard", only=frozenset({"A01", "B01"}), tags=frozenset({"引用", "阅读"})
    )
    assert keys == tuple(Key("B01", "r1", "primary", n) for n in (1, 2, 3))
    assert is_partial(keys, "standard")


@pytest.mark.parametrize(
    "suite,kwargs",
    [
        ("other", {}),
        ("full", {"repeat": 4}),
        ("quick", {"repeat": 5}),
        ("quick", {"only": frozenset({"W01"})}),
        ("standard", {"only": frozenset({"A01", "B09"})}),
        ("full", {"tags": frozenset({"missing"})}),
    ],
)
def test_reject_unknown_or_empty_selection(bank, suite, kwargs):
    with pytest.raises(ValueError):
        schedule(bank, suite, **kwargs)


def test_resolved_views_do_not_publish_references_to_solution(tmp_path, sample):
    (case,) = load_bank(write(tmp_path, sample))
    assert case.scene.materials[0].pages[1] == "原文"
    assert case.scene.pages[0].body == "正文"
    assert case.rubric.stages[0].paths[0].actions == ("search_materials",)
    visible = case.scene.model_dump_json() + case.user.model_dump_json()
    assert all(private not in visible for private in ("伪造", "同义说明", "paths", "criteria"))


@pytest.mark.parametrize("ids", [("B01", "B01"), ("A06",), ("W03",), ("X01",), ()])
def test_invalid_ids(tmp_path, sample, ids):
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample, ids))


@pytest.mark.parametrize(
    "change",
    [
        {"page": 3},
        {"page": 1},
        {"quote": "虚构"},
        {"revision": "v1"},
        {"ref": "absent"},
        {"page": True},
    ],
)
def test_false_evidence(tmp_path, sample, change):
    sample["rubrics"]["grade"]["stages"][0]["evidence"][0].update(change)
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample))


@pytest.mark.parametrize(
    "change",
    [
        {"actions": ["search_materials"] * 3},
        {"actions": ["web_fetch"] * 5, "model_calls": 7},
        {"actions": ["kb_files"] * 13},
        {"model_calls": 9},
        {"reserved_tokens": 48001},
        {"actions": ["write_file"]},
        {"actions": ["kb_files"] * 4, "model_calls": 2},
    ],
)
def test_check_every_reference_path(tmp_path, sample, change):
    paths = sample["rubrics"]["grade"]["stages"][0]["paths"]
    paths.append(paths[0] | change)
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample))


@pytest.mark.parametrize("fault", ["unreachable", "cycle", "dangling", "overlong", None])
def test_dialogue_graph(tmp_path, sample, fault):
    user = sample["card"]["user"]
    nodes = user["nodes"]
    nodes.append({"node_id": "next", "prompt": "请核实", "help_kind": "hint"})
    stages = sample["rubrics"]["grade"]["stages"]
    stages.append(dict(stages[0], node_id="next"))
    if fault != "unreachable":
        nodes[0]["branches"] = [
            {"when": "fail", "target": "absent" if fault == "dangling" else "next"}
        ]
    if fault == "cycle":
        nodes[1]["branches"] = [{"when": "pass", "target": "first"}]
    if fault == "overlong":
        user["max_turns"] = 1
    root = write(tmp_path, sample)
    if fault:
        with pytest.raises(ValueError):
            load_bank(root)
    else:
        assert load_bank(root)[0].user.nodes[1].help_kind == "hint"


@pytest.mark.parametrize("index", ["materials", "pages", "rubrics"])
def test_pinned_resources_and_fixed_files(tmp_path, sample, index):
    root = write(tmp_path, sample)
    path = root / f"{index}.json"
    original = path.read_text()
    path.write_text(original.replace("v2", "v9").replace("v1", "v9").replace("r2", "r9"))
    with pytest.raises(ValueError):
        load_bank(root)
    other = root / "other"
    other.write_text(original)
    path.unlink()
    path.symlink_to(other)
    with pytest.raises(ValueError):
        load_bank(root)


def test_changed_payload_same_revision(tmp_path, sample):
    root = write(tmp_path, sample)
    sample["materials"]["doc"]["pages"][0] = "替换"
    (root / "materials.json").write_text(json.dumps(sample["materials"]))
    with pytest.raises(ValueError):
        load_bank(root)


@pytest.mark.parametrize("fault", ["extra", "revision", "timeout", "wait", "turns", "duplicate"])
def test_malformed_card(tmp_path, sample, fault):
    card = sample["card"]
    if fault == "extra":
        card["scene"]["rubric"] = "leak"
    if fault == "revision":
        card["revision"] = " "
    if fault in {"timeout", "wait", "turns"}:
        card["user"][{"timeout": "timeout_s", "wait": "max_waits", "turns": "max_turns"}[fault]] = (
            9999999
        )
    root = write(tmp_path, sample)
    if fault == "duplicate":
        path = root / "v1.jsonl"
        path.write_text('{"case_id":"A01",' + path.read_text()[1:])
    with pytest.raises(ValueError):
        load_bank(root)


@pytest.mark.parametrize(
    "role,ordinal", [("judge", 1), ("primary", 0), ("control", 2), ("probe", 2)]
)
def test_invalid_attempt_keys(role, ordinal):
    with pytest.raises(ValueError):
        Key("B01", "r1", role, ordinal)


@pytest.mark.parametrize("tool", ["web_fetch", "read_memory", "search_materials"])
def test_reference_cannot_assume_disabled_capability(tmp_path, sample, tool):
    scene = sample["card"]["scene"]
    scene.update(tools=[tool], web_enabled=False, memory_enabled=False)
    sample["materials"]["doc"]["access"] = "unassigned"
    sample["rubrics"]["grade"]["stages"][0]["paths"][0]["actions"] = [tool]
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample))


def test_unknown_recipe_field_never_printed(tmp_path, sample):
    sample["materials"]["doc"]["synthetic_secret"] = "never print"
    with pytest.raises(ValueError) as error:
        load_bank(write(tmp_path, sample))
    assert "synthetic_secret" not in str(error.value)


def test_summary_not_body(tmp_path, sample):
    evidence = sample["rubrics"]["grade"]["stages"][0]["evidence"]
    evidence[0] = {"source": "body", "quote": "摘要", "ref": "web", "revision": "v1", "page": 1}
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample))


def test_duplicate_in_memory_cards_not_silently_overwritten(bank):
    with pytest.raises(ValueError):
        schedule(bank + bank[:1], "standard")


def test_wait_withdrawal_only_narrows_current_grants(tmp_path, sample):
    card = sample["card"]
    grants = card["scene"]["grants"]
    grants[0]["refs"].append("web")
    grants.append({"role": "judge", "purpose": "grade", "refs": ["doc"]})
    grants.append({"role": "primary", "purpose": "verify", "refs": ["doc"]})
    grants.append({"role": "control", "purpose": "answer", "refs": ["doc"]})
    nodes = card["user"]["nodes"]
    nodes[0].update(branches=[{"when": "pass", "target": "follow"}])
    nodes.append(
        {
            "node_id": "follow",
            "prompt": "复核",
            "revoke_on_wait": [{"role": "primary", "purpose": "answer", "refs": ["doc"]}],
        }
    )
    stages = sample["rubrics"]["grade"]["stages"]
    stages.append(dict(stages[0], node_id="follow"))
    (case,) = load_bank(write(tmp_path, sample))
    current = case.restrict("first", "enter").restrict("follow", "enter")
    assert current.scene.grants[0].refs == ("doc", "web")
    restricted = current.restrict("follow", "wait")
    assert [(g.role, g.purpose, g.refs) for g in restricted.scene.grants] == [
        ("primary", "answer", ("web",)),
        ("judge", "grade", ("doc",)),
        ("primary", "verify", ("doc",)),
        ("control", "answer", ("doc",)),
    ]
    assert restricted.restrict("follow", "wait") == restricted
    assert case.scene.grants[0].refs == ("doc", "web")


def test_enter_revocation_applies_only_to_visited_branch(tmp_path, sample):
    nodes = sample["card"]["user"]["nodes"]
    nodes[0]["branches"] = [
        {"when": "pass", "target": "closed"},
        {"when": "fail", "target": "open"},
    ]
    nodes.extend(
        [
            {
                "node_id": "closed",
                "prompt": "结束",
                "revoke_on_enter": [{"role": "primary", "purpose": "answer", "refs": ["doc"]}],
            },
            {"node_id": "open", "prompt": "再查"},
        ]
    )
    stages = sample["rubrics"]["grade"]["stages"]
    stages.extend([dict(stages[0], node_id=node["node_id"]) for node in nodes[1:]])
    (case,) = load_bank(write(tmp_path, sample))
    assert case.restrict("closed", "enter").scene.grants[0].refs == ()
    assert case.restrict("open", "enter").scene.grants[0].refs == ("doc",)
    with pytest.raises(ValueError):
        case.restrict("missing", "wait")
    with pytest.raises(ValueError):
        case.restrict("closed", "other")


@pytest.mark.parametrize("field", ["refs", "revoke_on_enter", "revoke_on_wait"])
def test_unknown_permission_source(tmp_path, sample, field):
    card = sample["card"]
    if field == "refs":
        card["scene"]["grants"].append(
            {"role": "judge", "purpose": "grade", "refs": ["doc", "typo"]}
        )
    else:
        card["user"]["nodes"][0][field] = [
            {"role": "primary", "purpose": "answer", "refs": ["typo"]}
        ]
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample))


def test_reject_link_in_bank_ancestors(tmp_path, sample):
    bank = tmp_path / "actual" / "bank"
    bank.mkdir(parents=True)
    write(bank, sample)
    alias = tmp_path / "alias"
    alias.symlink_to(bank.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        load_bank(alias / "bank")


def test_unscoped_withdrawal_is_not_a_global_revocation(tmp_path, sample):
    sample["card"]["user"]["nodes"][0]["revoke_on_wait"] = ["doc"]
    with pytest.raises(ValueError):
        load_bank(write(tmp_path, sample))
