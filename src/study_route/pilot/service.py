"""Serve one group. The operator owns the registry lock for the entire lifetime."""

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.routing import Mount

from ..activities.chat_turn import ChatGateway
from ..agent.chat_model import ChatModelGateway
from ..private_spaces import SummarySearch, create_private_app
from ..runtime.task_budget import Quote
from . import offline
from .auth import Sessions
from .registry import Trial, blocked, inspect_space, retire, spaces


def _model(mode, key, price):
    if mode == "offline":
        if key or price is not None:
            raise ValueError("本机演练不能接入外部服务")
        model = ChatModelGateway(
            enabled=True,
            base_url="http://127.0.0.1/v1",
            model="fixed-chat",
            transport=httpx.MockTransport(offline.respond),
        )
        price = Quote(65536, 1, 2)
    else:
        if (
            mode != "deepseek-flash"
            or not key
            or not key.isascii()
            or not key.isprintable()
            or not price
            or not price.input_microunits
            or not price.output_microunits
        ):
            raise ValueError("缺少单独配置的模型及其计费上界")
        model = ChatModelGateway(
            enabled=True,
            base_url="https://api.deepseek.com/v1",
            model=mode,
            api_key=key,
        )
    gate = ChatGateway(
        model=model, all_model_projects=True, open_admission=True, require_confirmation=True
    )
    if not gate.native_tools:
        raise ValueError("未注册的试用模型")
    return gate, price


def application(
    root: Path,
    trial: Trial,
    *,
    key="",
    price: Quote | None = None,
    duration=8 * 3600,
    search_for: Callable[[str], SummarySearch | None] | None = None,
):
    """Optional search is bound per subject by the operator's separately metered proxy."""
    if search_for is not None and trial.mode != "deepseek-flash":
        raise ValueError("本机演练不能接入外部服务")
    gate, quote = _model(trial.mode, key, price)
    assigned = []
    members = {}
    for space in spaces(root, trial):
        enabled, _ = inspect_space(trial, space)
        name = space.subject
        if enabled and blocked(root, name):
            retire(space)
            enabled = False
        member = trial.member(name)
        if enabled:
            members[member.login] = name
        assigned.append(
            replace(
                space,
                chat_gateway=gate,
                chat_quote=quote,
                pilot_mode=trial.mode,
                summary_search=search_for(name) if enabled and search_for is not None else None,
            )
        )
    # An earlier backup cannot certify permissions or costs after we reopen.
    if any(m.checkpoint for m in trial.students.values()):
        for m in trial.students.values():
            m.checkpoint = None
        trial.write(root)
    sessions = Sessions(members, partial(blocked, root), duration=duration)
    private = create_private_app(assigned, sessions)

    async def monitor(stop):
        remaining = set(members.values())
        while remaining:
            for name in tuple(remaining):
                if blocked(root, name):
                    sessions.forget(name)
                    await private.disable(name)
                    remaining.remove(name)
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.2)
                return
            except TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(_):
        async with private.router.lifespan_context(private):
            stop = asyncio.Event()
            task = asyncio.create_task(monitor(stop))
            try:
                yield
            finally:
                stop.set()
                await task

    return Starlette(routes=[Mount("/", app=sessions.gate(private))], lifespan=lifespan)
