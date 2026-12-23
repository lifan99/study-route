"""Check frozen inputs and quote upper bounds. Never resolve a secret or probe a route."""

import os
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from study_route.activities.durable import Inputs
from study_route.agent.model import endpoint_identity
from study_route.legacy_names import LEGACY_ENV_PREFIX
from study_route.runtime.tool_budget import ANSWER_OUTPUT_TOKENS, CHAT_LIMITS, NATIVE_TOOL_PROTOCOL

from .capabilities import native_issues
from .cases import RESILIENCE, Case, Key, Obj, load_bank, regression_id
from .cost import differential_rates, dispatch_quote
from .journal import _money
from .policy import allowed
from .profile import ENGINE_VERSION, Profile, Route, SourceArchive, freeze
from .sandbox import _references
from .stages import judge_bound, turn_bound

_PURPOSE = dict(
    primary="answer", simulator="simulate", judge="grade", probe="verify", control="answer"
)


def _price(route: Route) -> int | None:
    if route.price and route.bounds:
        try:
            amount = dispatch_quote(route.price, route.bounds)
            _money(amount)
            return amount
        except (ValueError, ArithmeticError):
            pass
    return None


def issues(item: Case, profile: Profile, role: str, *, fixed: bool) -> list[str]:
    """Require the actual receiver, purpose, and union of source dependencies."""
    out = []
    route = profile.route(role)
    if not route.endpoint or not route.model:
        out.append("route")
    if not allowed(item, profile, role, _PURPOSE[role], _references(item)):
        out.append("authorization")
    if role in ("primary", "control", "probe") and item.scene.entry == "chat":
        out.extend(native_issues(route, fixed=fixed))
    if fixed:
        return out
    workflow = item.scene.entry != "chat" and role in ("primary", "control")
    if (
        not workflow
        and role in ("primary", "control", "probe")
        and route.endpoint
        and endpoint_identity(route.endpoint) is None
    ):
        out.append("chat_endpoint")
    capability = "json_schema" if workflow else "json_object"
    if capability not in route.capabilities:
        out.append(capability)
    if workflow and route.reasoning_effort:
        out.append("unsupported_workflow_effort")
    name = route.key_env
    if (
        not name
        or name.startswith((LEGACY_ENV_PREFIX, "PYTHON", "LD_", "STUDYROUTE_"))
        or name in {"HOME", "PATH", "LANG", "TMPDIR"}
        or name not in frozenset(os.environ)
    ):
        out.append("credential")
    required = Inputs.limits.stage_output_tokens if workflow else ANSWER_OUTPUT_TOKENS
    if not route.bounds or (role not in ("simulator", "judge") and route.bounds.output < required):
        out.append("bounds")
    if route.price and differential_rates(route.price):
        out.append("unsupported_peak_price")
    elif not route.price or (route.bounds and _price(route) is None):
        out.append("price")
    return out


def min_start(profile: Profile, case: Case) -> int:
    # Admission only. Journal.reserve independently prices each physical dispatch.
    primary = _price(profile.primary)
    judge = _price(profile.judge) if judge_bound(case, 1) else 0
    if primary is None or judge is None:
        raise ValueError("missing metered price")
    return primary + judge


def inspect(
    bank: tuple[Case, ...], profile: Profile, keys: tuple[Key, ...], live: bool, cap: int | None
) -> Obj:
    if cap is not None:
        _money(cap)
    if profile.mode == "live" and any(c.case_id != "SMOKE" for c in bank):
        # Re-read pinned recipes before live use, including when called without the CLI.
        if all(regression_id(c.case_id) for c in bank):
            from .regression import published as registered

            published = {c.case_id: registered(c.case_id) for c in bank}
        else:
            from .revisions import revised

            base = load_bank(Path(__file__).with_name("bank"))
            published = {
                c.case_id: c
                for c in (revised(base) if all(c.revision == "v2" for c in bank) else base)
            }
            if any(c.case_id in RESILIENCE for c in bank):
                from .variants import variants

                published = {c.case_id: c for c in variants(base)}
        if any(published.get(c.case_id) != c for c in bank):
            raise ValueError("unpublished or changed live card")
    try:
        manifest = freeze(profile, bank, keys, profile.mode == "live")
    except SourceArchive:
        if live or profile.mode != "offline":
            raise
        # Allow a schedule preview only. Never invent a commit or a runnable manifest.
        manifest = None
    if any(k.role != "primary" for k in keys) or (
        manifest is not None
        and (manifest.protocol != NATIVE_TOOL_PROTOCOL or manifest.engine != ENGINE_VERSION)
    ):
        raise ValueError("unsupported protocol or schedule")
    counts = Counter(k.case_id for k in keys)
    roles = {
        role: dict(
            recipient=profile.recipient(role),
            configured_timeout_s=profile.route(role).timeout_s,
            effective_timeout_s=profile.route(role).timeout_s
            if role in ("judge", "simulator")
            else 60,
            blocked={},
            cases=[],
            per_request_micro_cny=_price(profile.route(role)),
        )
        for role in _PURPOSE
    }
    turns = 0
    requests = Counter()
    required = {"primary", "simulator"}
    for c in bank:
        n = counts[c.case_id]
        if not n:
            continue
        limit = turn_bound(c)
        turns += n * limit
        maximum = limit * CHAT_LIMITS.max_model_calls
        smoke = c.case_id == "SMOKE"
        uses = {"primary": n * maximum}
        if not smoke:
            uses["control"] = maximum
            if c.scene.entry == "chat" and any(m.access == "selected" for m in c.scene.materials):
                uses["probe"] = 1
            if any(
                "=" in fact and not fact.partition("=")[2].startswith(">") for fact in c.user.facts
            ):
                uses["simulator"] = 2 * (n + 1)
            if checks := judge_bound(c, n):
                uses["judge"] = checks
                if c.revision == "v2":
                    required.add("judge")
        requests.update(uses)
        for role in uses:
            roles[role]["cases"].append(c.case_id)
            if failures := issues(c, profile, role, fixed=False):
                roles[role]["blocked"][c.case_id] = failures

    missing = [r for r in requests if roles[r]["blocked"]]
    if profile.mode != "live":
        missing.append("live_profile")
    if not cap or (roles["primary"]["per_request_micro_cny"] or 0) > cap:
        missing.append("budget")
    upper = tokens = 0
    for role, total in requests.items():
        bounds = profile.route(role).bounds
        amount = roles[role]["per_request_micro_cny"]
        tokens = (
            tokens + total * (bounds.input + bounds.output)
            if bounds and tokens is not None
            else None
        )
        upper = upper + total * amount if amount is not None and upper is not None else None
    if profile.metered:
        # A short run is useful only with full receiver/price checks.
        required.update(requests)
        selected = [c for c in bank if counts[c.case_id]]
        if not selected or any(c.revision != "v2" or c.scene.entry != "chat" for c in selected):
            raise ValueError("metered requires published chat v2")
        if "budget" not in missing and (
            upper is None or not cap or cap < min(min_start(profile, c) for c in selected)
        ):
            missing.append("budget")
    elif (
        any(c.revision == "v2" for c in bank)
        and (upper is None or cap is None or cap < upper)
        and "budget" not in missing
    ):
        missing.append("budget")
    return dict(
        cases=len(counts),
        attempts=len(keys),
        turns=turns,
        sends=0,
        live_requested=live,
        model_connection=(
            "offline"
            if profile.mode == "offline"
            else "local_proxy"
            if profile.model_proxy
            else "direct"
        ),
        metered=profile.metered,
        live_ready=not required.union({"budget", "live_profile"}).intersection(missing),
        missing=missing,
        roles=roles,
        requests=dict(requests),
        request_range=[0, sum(requests.values())],
        token_range=[0, tokens],
        cost_micro_cny=[0, upper],
        cap_micro_cny=cap,
        covers_worst_case=cap >= upper if cap is not None and upper is not None else None,
        assumptions="暂无实测样本。下限按未发请求，上限按每题最长对话、每轮最多 8 次主模型调用，含必要模拟与盲评、每题至多一次对照与一次补证。按各渠道输入输出上限和最高适用价估算，缺项为未知。专项另受测评 8 次调用上限约束，先触及按跳过处理。金额单位为微元。聊天、专项及补证沿用产品单次请求 60 秒时限，只有评委与模拟用户使用配置的 timeout_s。",
        limits=asdict(CHAT_LIMITS),
        workflow_limits=asdict(Inputs.limits),
        engine=ENGINE_VERSION,
        protocol=NATIVE_TOOL_PROTOCOL,
        fingerprint=manifest.fingerprint if manifest else None,
    )
