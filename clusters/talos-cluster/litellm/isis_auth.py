"""LiteLLM ``custom_auth`` hook: isis identity to model access, monthly budget and admin role.

Two doors, one mapping: the isis gate's assertion in ``X-Isis-Assertion``, or an isis access
token in ``Authorization: Bearer``. A bearer that is not a JWT is handed back to LiteLLM, so its
own keys keep working.

Scopes: ``ai:<model>`` grants a model of the catalogue, ``ai:openrouter`` grants
``openrouter/*``, ``ai:budget:<usd>`` sets the monthly budget (the highest wins, otherwise
``DEFAULT_BUDGET_USD``) and ``ai:admin`` makes a proxy admin.

The environment is read at import and the proxy does not start without ``ISIS_ISSUER``,
``ISIS_API_AUDIENCE`` (audience of access tokens) and ``ISIS_PUBLIC_ORIGIN`` (origin the gate
serves).

Limits: the replay memory is per process, so this needs one replica with one worker. The budget
follows the credential presented, so an older, still valid token restores an older budget. The
budget rows are written through LiteLLM's internal database client: retest on every upgrade.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

from fastapi import Request
from isis_sdk import Caller, IncomingRequest, IsisError, status_for
from isis_sdk.aio import AsyncGate, AsyncIssuer, AsyncResource
from isis_sdk.errors import HTTP_SERVICE_UNAVAILABLE
from litellm.proxy._types import LitellmUserRoles, ProxyException, UserAPIKeyAuth
from litellm.proxy.auth.auth_checks import end_user_cache_key
from litellm.proxy.common_utils.timezone_utils import get_budget_reset_time

ISSUER_URL = os.environ["ISIS_ISSUER"]
API_AUDIENCE = os.environ["ISIS_API_AUDIENCE"]
PUBLIC_ORIGIN = os.environ["ISIS_PUBLIC_ORIGIN"]

ASSERTION_HEADER = "x-isis-assertion"
CATALOGUE = (
    "foundation", "foundation-haiku", "foundation-luna", "foundation-sonnet", "foundation-terra",
    "foundation-sol", "foundation-opus", "foundation-nano", "foundation-glimmer",
    "embedding", "embedding-pro", "decision", "decision-pro", "rerank", "rerank-pro",
    "vision", "vision-pro",
)
MODEL_SCOPES = {f"ai:{model}": model for model in CATALOGUE} | {"ai:openrouter": "openrouter/*"}
NO_MODELS = "no-default-models"  # LiteLLM reads an empty model list as "every model"
ADMIN_SCOPE = "ai:admin"
BUDGET_SCOPE_PREFIX = "ai:budget:"
BUDGET_AMOUNT = re.compile(r"\d{1,9}(\.\d{1,6})?")
DEFAULT_BUDGET_USD = 5.0
BUDGET_PERIOD = "1mo"
BUDGET_WRITER = "isis-auth"

_discovery: asyncio.Future[tuple[AsyncGate, AsyncResource]] | None = None
_budget_writes = asyncio.Lock()


async def user_api_key_auth(request: Request, api_key: str) -> UserAPIKeyAuth | str:
    """Authenticate one LiteLLM request.

    ``api_key`` is the key LiteLLM read from the request. Returns the caller's
    ``UserAPIKeyAuth`` for an isis credential, or ``api_key`` itself for LiteLLM's own key check
    when there is no assertion and the key is not a JWT. A present assertion decides alone and
    never falls back. Stores the caller's budget as a side effect.

    Raises ``ProxyException`` with 401 for a refused credential or a malformed budget scope, and
    503 when isis cannot be reached.
    """
    token = (api_key or "").removeprefix("Bearer ").strip()
    has_assertion = ASSERTION_HEADER in request.headers
    if not has_assertion and token.count(".") != 2:
        return api_key
    try:
        gate, resource = await _verifiers()
        if has_assertion:
            caller = await gate.verify(_incoming_request(request))
        else:
            caller = await resource.verify_authorization(f"Bearer {token}")
    except IsisError as error:
        raise _refusal(f"isis auth: {error.reason}", status_for(error)) from error
    return await _litellm_identity(caller)


async def _verifiers() -> tuple[AsyncGate, AsyncResource]:
    """Return the gate and resource verifiers, discovering isis on first use.

    Concurrent requests share one attempt. A failed attempt raises ``ProxyException`` (503) and
    the next request tries again.
    """
    global _discovery
    if _discovery is None or (_discovery.done() and _discovery.exception() is not None):
        _discovery = asyncio.ensure_future(_discover_verifiers())
    return await asyncio.shield(_discovery)


async def _discover_verifiers() -> tuple[AsyncGate, AsyncResource]:
    try:
        issuer = await AsyncIssuer.discover(ISSUER_URL)
        return issuer.gate(PUBLIC_ORIGIN), issuer.resource(PUBLIC_ORIGIN, audience=API_AUDIENCE)
    except IsisError as error:
        raise _refusal(f"isis is unavailable: {error.reason}", HTTP_SERVICE_UNAVAILABLE) from error


def _incoming_request(request: Request) -> IncomingRequest:
    raw_path = request.scope.get("raw_path") or request.url.path.encode()
    return IncomingRequest(
        method=request.method, target=raw_path.decode("latin-1"), headers=request.headers.items()
    )


async def _litellm_identity(caller: Caller) -> UserAPIKeyAuth:
    """Return LiteLLM's view of ``caller``, after storing its budget."""
    app = caller.subject
    budget = _monthly_budget(caller.scopes)
    await _store_budget(app, budget)
    admin = ADMIN_SCOPE in caller.scopes
    models = [MODEL_SCOPES[scope] for scope in caller.scopes if scope in MODEL_SCOPES]
    return UserAPIKeyAuth(
        api_key=f"isis:{app}",
        user_id=app if admin else None,
        user_role=LitellmUserRoles.PROXY_ADMIN if admin else LitellmUserRoles.INTERNAL_USER,
        models=models or [NO_MODELS],
        end_user_id=app,
        end_user_max_budget=budget,
    )


def _monthly_budget(scopes: tuple[str, ...]) -> float:
    """Return the monthly budget in USD that ``scopes`` grant.

    The highest ``ai:budget:<usd>`` wins; without one it is ``DEFAULT_BUDGET_USD``. Raises
    ``ProxyException`` (401) when a budget scope does not carry a plain decimal amount.
    """
    amounts = [s.removeprefix(BUDGET_SCOPE_PREFIX) for s in scopes if s.startswith(BUDGET_SCOPE_PREFIX)]
    for amount in amounts:
        if not BUDGET_AMOUNT.fullmatch(amount):
            raise _refusal(f"isis auth: malformed budget scope value {amount!r}", 401)
    return max(map(float, amounts), default=DEFAULT_BUDGET_USD)


async def _store_budget(app: str, amount: float) -> None:
    """Make ``app``'s LiteLLM customer hold a budget of ``amount`` USD per month.

    Writes only when the stored budget differs, one write at a time: concurrent first requests
    of one app would otherwise race to insert the same rows.
    """
    from litellm.proxy.proxy_server import prisma_client, user_api_key_cache

    budget_id = f"app-budget:{app}"
    async with _budget_writes:
        customer = await prisma_client.db.litellm_endusertable.find_unique(
            where={"user_id": app}, include={"litellm_budget_table": True}
        )
        stored = customer.litellm_budget_table if customer else None
        if stored and stored.budget_id == budget_id and stored.max_budget == amount:
            return
        await prisma_client.db.litellm_budgettable.upsert(
            where={"budget_id": budget_id},
            data={
                "create": {
                    "budget_id": budget_id,
                    "max_budget": amount,
                    "budget_duration": BUDGET_PERIOD,
                    "budget_reset_at": get_budget_reset_time(BUDGET_PERIOD),
                    "created_by": BUDGET_WRITER,
                    "updated_by": BUDGET_WRITER,
                },
                "update": {"max_budget": amount, "updated_by": BUDGET_WRITER},
            },
        )
        await prisma_client.db.litellm_endusertable.upsert(
            where={"user_id": app},
            data={"create": {"user_id": app, "budget_id": budget_id}, "update": {"budget_id": budget_id}},
        )
        await user_api_key_cache.async_delete_cache(key=end_user_cache_key(app))


def _refusal(message: str, status: int) -> ProxyException:
    return ProxyException(message=message, type="auth_error", param=None, code=status)
