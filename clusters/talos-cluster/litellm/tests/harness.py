"""What the suites share: isis identities and credentials, calls to the proxy and the tally."""

import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from isis_sdk import Caller, Credential, SubjectKind

import fake_isis

PROXY = "http://proxy:4000"
APP = "https://ai.maix.ovh"
CHAT = "/v1/chat/completions"
MASTER = "sk-test-master"
results: list[bool] = []


@dataclass(frozen=True)
class Identity:
    """An isis application: its subject, its space-separated scopes and its groups."""

    subject: str
    scopes: str = ""
    groups: tuple[str, ...] = ()

    def caller(self) -> Caller:
        """Return the identity as the SDK's fake issuer mints it."""
        return Caller(
            subject=self.subject, kind=SubjectKind.SERVICE, credential=Credential.OAUTH,
            scopes=tuple(self.scopes.split()), groups=self.groups,
        )


@dataclass(frozen=True)
class Binding:
    """The request an assertion is bound to and the app it is issued for."""

    method: str = "POST"
    path: str = CHAT
    audience: str = APP
    origin: str = APP


ADMIN = Identity("admin-app", groups=("litellm-admins",))


def check(name: str, passed: bool, got: object = "") -> None:
    """Record and print one check."""
    results.append(passed)
    print(f"{'PASS' if passed else 'FAIL'} {name}" + ("" if passed else f"  got: {str(got)[:300]}"), flush=True)


def finish(suite: str) -> None:
    """Print the tally and exit, non-zero when a check failed."""
    print(f"== {suite}: {sum(results)} passed, {len(results) - sum(results)} failed")
    sys.exit(0 if all(results) else 1)


def token(identity: Identity, audience: str = APP) -> str:
    """Mint an access token for ``identity``."""
    return fake_isis.ISSUER.access_token(audience, identity.caller())


def assertion(identity: Identity, binding: Binding = Binding()) -> str:
    """Mint a gate assertion for ``identity`` bound as ``binding`` says."""
    target = binding.origin + binding.path.split("?")[0]
    return fake_isis.ISSUER.assertion_bound_to(binding.audience, identity.caller(), binding.method, target)


def request(path: str, body: dict | None = None, headers: dict[str, str] | None = None) -> tuple[int, str]:
    """Send one request to the proxy; a body makes it a POST."""
    data = None if body is None else json.dumps(body).encode()
    sent = urllib.request.Request(PROXY + path, data, {"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(sent, timeout=60) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def bearer(key: str) -> dict[str, str]:
    """Return the headers that present ``key`` or an access token."""
    return {"Authorization": f"Bearer {key}"}


def gate(signed: str) -> dict[str, str]:
    """Return the headers the gate adds for the assertion ``signed``."""
    return {"X-Isis-Assertion": signed}


def chat(headers: dict[str, str], model: str = "foundation", extra: dict | None = None) -> tuple[int, str]:
    """Ask ``model`` for a completion; ``extra`` adds body fields."""
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], **(extra or {})}
    return request(CHAT, body, headers)


def via_bearer(identity: Identity, model: str = "foundation") -> tuple[int, str]:
    """Chat through the access-token door."""
    return chat(bearer(token(identity)), model)


def via_gate(identity: Identity, model: str = "foundation") -> tuple[int, str]:
    """Chat through the gate-assertion door."""
    return chat(gate(assertion(identity)), model)


DOORS = {"bearer": via_bearer, "gate": via_gate}


def customer(end_user: str) -> tuple[int, dict]:
    """Return the status and body of LiteLLM's record of one customer, read as an admin."""
    status, text = request(f"/customer/info?end_user_id={end_user}", headers=bearer(token(ADMIN)))
    return status, json.loads(text) if status == 200 else {"text": text}


def wait_for_proxy() -> None:
    """Block until the proxy answers its readiness probe."""
    for _ in range(100):
        try:
            urllib.request.urlopen(PROXY + "/health/readiness", timeout=3)
            return
        except OSError:
            time.sleep(3)
    sys.exit("FAIL the proxy did not become ready")
