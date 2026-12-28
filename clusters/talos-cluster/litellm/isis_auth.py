"""LiteLLM ``custom_auth`` hook: isis identity to model access, monthly budget and admin role.

Two doors, one mapping: the isis gate's assertion in ``X-Isis-Assertion``, or an isis access
token in ``Authorization: Bearer``. A bearer that is not a JWT is handed back to LiteLLM, so its
own keys keep working. That hand-back relies on the ``litellm_enterprise`` package shipped in the
LiteLLM image: its wrapper is what accepts a ``str`` from a custom auth hook. Without it, or if a
release changes it, ``sk-`` keys stop working.

Scopes: ``ai:<model>`` grants a model that ``config.yaml`` marks ``isis_grantable`` (a wildcard
``name/*`` is granted by ``ai:name``), ``ai:budget:<usd>`` sets the monthly budget (the highest
wins, otherwise ``DEFAULT_BUDGET_USD``) and ``ai:admin`` makes a proxy admin of the API. Models
added only in the database are never grantable.

Admin is stated twice and both must name the same people, Roy only. On the API it is the
``ai:admin`` scope, because permissions are isis scopes and an access token need not carry
groups. In the admin UI it is the group ``GENERIC_ROLE_MAPPINGS_ROLES`` maps to ``proxy_admin``
(``litellm-admins``), because LiteLLM's sign-in can only map a role from a claim of the person.

Budgets are held by the LiteLLM customer ``isis:<subject>``. No request may name a customer with
that prefix, so only an isis credential can spend from such a budget.

The environment and ``config.yaml`` (beside this module) are read at import, and the proxy does
not start when ``ISIS_ISSUER``, ``ISIS_API_AUDIENCE`` (audience of access tokens),
``ISIS_PUBLIC_ORIGIN`` (origin the gate serves) or the grantable models are missing.

Limits: the replay memory is per process, so this needs one replica with one worker. The budget
follows the credential presented, so an older, still valid token restores an older budget. The
budget rows are written through LiteLLM's internal database client and the request body is read
with its internal parser: retest on every upgrade.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from fastapi import Request
from isis_sdk import Caller, IncomingRequest, IsisError, status_for
from isis_sdk.aio import AsyncGate, AsyncIssuer, AsyncResource
from isis_sdk.errors import HTTP_SERVICE_UNAVAILABLE
from litellm.constants import STANDARD_CUSTOMER_ID_HEADERS
from litellm.litellm_core_utils.safe_json_loads import safe_json_loads
from litellm.proxy._types import LitellmUserRoles, ProxyException, UserAPIKeyAuth
from litellm.proxy.auth.auth_checks import end_user_cache_key
from litellm.proxy.auth.auth_utils import get_customer_user_header_from_mapping
from litellm.proxy.common_utils.http_parsing_utils import _read_request_body
from litellm.proxy.common_utils.timezone_utils import get_budget_reset_time

ASSERTION_HEADER = "x-isis-assertion"
SCOPE_PREFIX = "ai:"
ADMIN_SCOPE = "ai:admin"
BUDGET_SCOPE_PREFIX = "ai:budget:"
BUDGET_AMOUNT = re.compile(r"\d{1,9}(\.\d{1,6})?")
DEFAULT_BUDGET_USD = 5.0
BUDGET_PERIOD = "1mo"
BUDGET_WRITER = "isis-auth"
CUSTOMER_PREFIX = "isis:"
NO_MODELS = "no-default-models"  # LiteLLM reads an empty model list as "every model"
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403


def _grantable_models(config: Path) -> dict[str, str]:
    """Return the scope that grants each model ``config`` marks ``isis_grantable``.

    Raises ``OSError`` or a YAML error when the file cannot be read, and ``ValueError`` when it
    marks no model.
    """
    models = yaml.safe_load(config.read_text())["model_list"]
    names = [m["model_name"] for m in models if m.get("model_info", {}).get("isis_grantable")]
    if not names:
        raise ValueError(f"no model in {config} is marked isis_grantable")
    return {SCOPE_PREFIX + name.removesuffix("/*"): name for name in names}


ISSUER_URL = os.environ["ISIS_ISSUER"]
API_AUDIENCE = os.environ["ISIS_API_AUDIENCE"]
PUBLIC_ORIGIN = os.environ["ISIS_PUBLIC_ORIGIN"]
MODEL_SCOPES = _grantable_models(Path(__file__).with_name("config.yaml"))

_discovery: asyncio.Future[tuple[AsyncGate, AsyncResource]] | None = None
_budget_writes: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


async def user_api_key_auth(request: Request, api_key: str) -> UserAPIKeyAuth | str:
    """Authenticate one LiteLLM request.

    ``api_key`` is the key LiteLLM read from the request. Returns the caller's
    ``UserAPIKeyAuth`` for an isis credential, or ``api_key`` itself for LiteLLM's own key check
    when there is no assertion and the key is not a JWT. A present assertion decides alone and
    never falls back. Stores the caller's budget as a side effect.

    Raises ``ProxyException`` with 403 for a request naming an isis customer, 401 for a refused
    credential or a malformed budget scope, and 503 when isis cannot be reached.
    """
    await _refuse_claimed_isis_customer(request)
    token = (api_key or "").removeprefix("Bearer ").strip()
    has_assertion = ASSERTION_HEADER in request.headers
    if not has_assertion and not _is_jwt(token):
        return api_key
    try:
        gate, resource = await _verifiers()
        if has_assertion:
            caller = await gate.verify(_incoming_request(request))
        else:
            caller = await resource.verify_authorization(f"Bearer {token}")
    except IsisError as error:
        raise _unauthorized(error.reason, status_for(error)) from error
    budget = _monthly_budget(caller.scopes)
    await _store_budget(caller.subject, budget)
    return _litellm_identity(caller, budget)


async def _refuse_claimed_isis_customer(request: Request) -> None:
    """Refuse a request that names an isis customer in any place LiteLLM reads an end user from.

    Those places are the end-user headers, the body's ``user`` and ``safety_identifier``, and
    every value of ``metadata`` and ``litellm_metadata``. Raises ``ProxyException`` (403).
    """
    body = await _read_request_body(request)
    names = _end_user_headers()
    claims = [value for name, value in request.headers.items() if name.lower() in names]
    claims += [body.get("user"), body.get("safety_identifier")]
    for field in ("metadata", "litellm_metadata"):
        claims.extend(_metadata_values(body.get(field)))
    if any(str(claim).strip().startswith(CUSTOMER_PREFIX) for claim in claims):
        raise _unauthorized(f"a request cannot name an {CUSTOMER_PREFIX} customer", HTTP_FORBIDDEN)


def _end_user_headers() -> set[str]:
    """Return the lower-case names of the headers LiteLLM reads an end-user id from.

    They are its two standard customer headers and the ones ``general_settings`` names in
    ``user_header_name`` or maps to a customer in ``user_header_mappings``.
    """
    from litellm.proxy.proxy_server import general_settings

    mapped = get_customer_user_header_from_mapping(general_settings.get("user_header_mappings"))
    configured = [general_settings.get("user_header_name"), *(mapped or [])]
    return {name.lower() for name in [*STANDARD_CUSTOMER_ID_HEADERS, *configured] if name}


def _metadata_values(metadata: Any) -> list[Any]:
    """Return the values of a metadata field, which forms send as a JSON string."""
    if isinstance(metadata, str):
        metadata = safe_json_loads(metadata)
    return list(metadata.values()) if isinstance(metadata, dict) else []


def _is_jwt(token: str) -> bool:
    """Report whether ``token`` has the three parts of a signed JWT."""
    return token.count(".") == 2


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
    """Fetch isis's discovery document and build both verifiers; ``ProxyException`` (503) if not."""
    try:
        issuer = await AsyncIssuer.discover(ISSUER_URL)
        return issuer.gate(PUBLIC_ORIGIN), issuer.resource(PUBLIC_ORIGIN, audience=API_AUDIENCE)
    except IsisError as error:
        raise _unauthorized(f"isis is unavailable: {error.reason}", HTTP_SERVICE_UNAVAILABLE) from error


def _incoming_request(request: Request) -> IncomingRequest:
    """Return ``request`` as the SDK reads it, with the path still percent-encoded."""
    raw_path = request.scope.get("raw_path") or request.url.path.encode()
    return IncomingRequest(
        method=request.method, target=raw_path.decode("latin-1"), headers=request.headers.items()
    )


def _monthly_budget(scopes: tuple[str, ...]) -> float:
    """Return the monthly budget in USD that ``scopes`` grant.

    The highest ``ai:budget:<usd>`` wins; without one it is ``DEFAULT_BUDGET_USD``. Raises
    ``ProxyException`` (401) when a budget scope is not a decimal amount above zero.
    """
    amounts = [s.removeprefix(BUDGET_SCOPE_PREFIX) for s in scopes if s.startswith(BUDGET_SCOPE_PREFIX)]
    for amount in amounts:
        if not BUDGET_AMOUNT.fullmatch(amount) or float(amount) <= 0:
            raise _unauthorized(f"malformed budget scope value {amount!r}")
    return max(map(float, amounts), default=DEFAULT_BUDGET_USD)


async def _store_budget(subject: str, amount: float) -> None:
    """Make the LiteLLM customer of ``subject`` hold a budget of ``amount`` USD per month.

    Every call reads the stored budget; only a difference takes the subject's write lock, which
    keeps concurrent first requests from inserting the same rows twice.
    """
    customer = CUSTOMER_PREFIX + subject
    if await _stored_budget(customer) == amount:
        return
    async with _budget_writes[customer]:
        if await _stored_budget(customer) != amount:
            await _write_budget(customer, amount)


async def _stored_budget(customer: str) -> float | None:
    """Return the amount of the budget this hook linked to ``customer``, or None without one."""
    from litellm.proxy.proxy_server import prisma_client

    row = await prisma_client.db.litellm_endusertable.find_unique(
        where={"user_id": customer}, include={"litellm_budget_table": True}
    )
    budget = row.litellm_budget_table if row else None
    return budget.max_budget if budget and budget.budget_id == _budget_id(customer) else None


async def _write_budget(customer: str, amount: float) -> None:
    """Write ``customer``'s budget row and link, and drop LiteLLM's cached copy of the customer."""
    from litellm.proxy.proxy_server import prisma_client, user_api_key_cache

    budget_id = _budget_id(customer)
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
        where={"user_id": customer},
        data={"create": {"user_id": customer, "budget_id": budget_id}, "update": {"budget_id": budget_id}},
    )
    await user_api_key_cache.async_delete_cache(key=end_user_cache_key(customer))


def _budget_id(customer: str) -> str:
    """Return the id of the budget row that belongs to ``customer``."""
    return f"app-budget:{customer}"


def _litellm_identity(caller: Caller, budget: float) -> UserAPIKeyAuth:
    """Return LiteLLM's view of ``caller`` with a monthly ``budget`` in USD."""
    customer = CUSTOMER_PREFIX + caller.subject
    admin = caller.has_scope(ADMIN_SCOPE)
    models = [MODEL_SCOPES[scope] for scope in caller.scopes if scope in MODEL_SCOPES]
    return UserAPIKeyAuth(
        api_key=customer,
        user_id=caller.subject if admin else None,
        user_role=LitellmUserRoles.PROXY_ADMIN if admin else LitellmUserRoles.INTERNAL_USER,
        models=models or [NO_MODELS],
        end_user_id=customer,
        end_user_max_budget=budget,
    )


def _unauthorized(reason: str, status: int = HTTP_UNAUTHORIZED) -> ProxyException:
    """Return the error LiteLLM answers a refused request with."""
    return ProxyException(message=f"isis auth: {reason}", type="auth_error", param=None, code=status)
