"""The checks on authentication, budgets, admin and refusals, against mocked models."""

import base64
import json
import ssl
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar

import fake_isis
from harness import (
    ADMIN, APP, CHAT, DOORS, MASTER, PROXY, Binding, Identity, assertion, bearer, chat, check,
    customer, finish, gate, request, token, via_bearer, wait_for_proxy,
)

RICH = "ai:foundation ai:budget:1000"


def old_keys() -> None:
    status, text = request("/key/generate", {"models": ["foundation"]}, bearer(MASTER))
    key = json.loads(text).get("key", "")
    check("old keys: master key creates a virtual key", status == 200 and key.startswith("sk-"), (status, text))
    check("old keys: sk- key calls its model", chat(bearer(key))[0] == 200, chat(bearer(key)))
    check("old keys: sk- key stays limited to its models", chat(bearer(key), "foundation-haiku")[0] in (401, 403))
    check("old keys: master key still works", chat(bearer(MASTER))[0] == 200)
    check("old keys: unknown sk- key refused", chat(bearer("sk-not-a-key"))[0] == 401)


def outage() -> None:
    status, text = via_bearer(Identity("early-app", "ai:foundation"))
    check("isis unreachable: isis credential answers 503", status == 503, (status, text))
    old_keys()


def scopes_and_doors() -> None:
    for door, call in DOORS.items():
        app = Identity(f"models-{door}", RICH)
        status, text = call(app)
        check(f"{door}: granted model allowed", status == 200, (status, text))
        for model in ("foundation-haiku", "openrouter/x/y"):
            status, text = call(app, model)
            check(f"{door}: ungranted {model} refused", status in (401, 403), (status, text))
        wild = Identity(f"wild-{door}", "ai:openrouter ai:budget:1000")
        status, text = call(wild, "openrouter/x/y")
        check(f"{door}: ai:openrouter grants openrouter/*", status == 200, (status, text))
        status, text = call(wild)
        check(f"{door}: ai:openrouter grants nothing else", status in (401, 403), (status, text))
        for scopes, label in (("", "no scope"), ("ai:unknown other:read", "unknown scopes")):
            status, text = call(Identity(f"none-{door}", scopes))
            check(f"{door}: {label} grants no model", status in (401, 403), (status, text))


def budgets() -> None:
    cases = (
        ("default budget is 5", "ai:foundation", 5.0),
        ("budget scope is applied", "ai:foundation ai:budget:20", 20.0),
        ("highest of two budgets wins", "ai:foundation ai:budget:10 ai:budget:50", 50.0),
        ("highest wins in the other order", "ai:foundation ai:budget:50 ai:budget:10", 50.0),
    )
    for door, call in DOORS.items():
        for label, scopes, expected in cases:
            app = Identity(f"budget-{door}-{uuid.uuid4().hex[:6]}", scopes)
            status, text = call(app)
            stored = customer(f"isis:{app.subject}")[1].get("litellm_budget_table") or {}
            passed = status == 200 and stored.get("max_budget") == expected and stored.get("budget_duration") == "1mo"
            check(f"{door}: {label}", passed, (status, text, stored))
        for value in ("lots", "0", "0.000000"):
            status, text = call(Identity(f"bad-{door}", f"ai:foundation ai:budget:{value}"))
            check(f"{door}: budget scope value {value} refused", status == 401 and "budget" in text, (status, text))
        exceeded(door)


def exceeded(door: str) -> None:
    accepted = 0
    for _ in range(30):
        status, text = DOORS[door](Identity(f"spender-{door}", "ai:foundation"))
        if status != 200:
            break
        accepted += 1
        time.sleep(1)
    passed = accepted >= 1 and status in (400, 422, 429) and "budget" in text.lower()
    check(f"{door}: budget exceeded is refused (after {accepted} calls)", passed, (status, text))
    status, text = DOORS[door](Identity(f"spender-{door}", RICH))
    check(f"{door}: a higher budget scope applies at once", status == 200, (status, text))


def admin() -> None:
    routes = (("/model/info", None), ("/budget/new", "budget"), ("/customer/list", None), ("/key/generate", "key"))
    callers = (
        (ADMIN, True),
        (Identity("group-only-app", RICH, ("litellm-admins",)), False),
        (Identity("plain-app", f"ai:administrator {RICH}"), False),
    )
    for door in DOORS:
        for identity, is_admin in callers:
            for path, kind in routes:
                name = f"b-{door}-{identity.subject}"
                body = {"budget": {"budget_id": name, "max_budget": 1}, "key": {}}.get(kind)
                if door == "bearer":
                    headers = bearer(token(identity))
                else:
                    headers = gate(assertion(identity, Binding("GET" if body is None else "POST", path)))
                status, text = request(path, body, headers)
                # LiteLLM lets every authenticated caller read the model list.
                allowed = is_admin or path == "/model/info"
                passed = status == 200 if allowed else status in (401, 403)
                verdict = "allowed" if allowed else "refused"
                check(f"{door}: {identity.subject} on {path} {verdict}", passed, (status, text))


def refusals() -> None:
    app = Identity("refused-app", RICH)
    used = assertion(app)
    check("assertion accepted once", chat(gate(used))[0] == 200)
    cases = (
        ("replayed assertion", gate(used), "replayed"),
        ("wrong htm", gate(assertion(app, Binding(method="GET"))), "wrong_htm"),
        ("wrong htu path", gate(assertion(app, Binding(path="/v1/completions"))), "wrong_htu"),
        ("wrong htu origin", gate(assertion(app, Binding(origin="https://evil.test"))), "wrong_htu"),
        ("assertion for another audience", gate(assertion(app, Binding(audience="https://other.test"))), "wrong_aud"),
        ("token for another audience", bearer(token(app, "https://other.test")), "wrong_aud"),
        ("assertion sent as bearer", bearer(assertion(app)), "wrong_typ"),
        ("bad assertion does not fall back to a good token", gate(used) | bearer(token(app)), "replayed"),
        ("bad assertion does not fall back to the master key", gate("junk") | bearer(MASTER), "isis auth"),
        ("tampered token", bearer(token(app)[:-6] + "AAAAAA"), "isis auth"),
    )
    for name, headers, reason in cases:
        status, text = chat(headers)
        check(f"refused: {name}", status == 401 and reason in text, (status, text))
    for name, headers in (("neither credential", {}), ("empty bearer", bearer(""))):
        status, text = chat(headers)
        check(f"refused: {name}", status == 401, (status, text))


def forged_customers() -> None:
    victim = Identity("victim-app", RICH)
    check("the victim's own call is served", via_bearer(victim)[0] == 200)
    time.sleep(8)
    before = customer("isis:victim-app")[1].get("spend")
    key = json.loads(request("/key/generate", {"models": ["foundation"]}, bearer(MASTER))[1])["key"]
    name = "isis:victim-app"
    forgeries = (
        ("body user", {"user": name}, {}),
        ("metadata.user_id", {"metadata": {"user_id": name}}, {}),
        ("litellm_metadata as a string", {"litellm_metadata": json.dumps({"user": name})}, {}),
        ("safety_identifier", {"safety_identifier": name}, {}),
        ("end-user header", {}, {"x-litellm-end-user-id": name}),
        ("customer header", {}, {"x-litellm-customer-id": name}),
        ("header named by user_header_name", {}, {"x-named-user": name}),
        ("header mapped to a customer", {}, {"x-mapped-customer": name}),
    )
    for label, extra, headers in forgeries:
        for who, credential in (("sk- key", key), ("master key", MASTER), ("isis app", token(Identity("thief", RICH)))):
            status, text = chat(bearer(credential) | headers, extra=extra)
            check(f"forged customer by {who} in {label} refused", status == 403, (status, text))
    time.sleep(8)
    after = customer("isis:victim-app")[1].get("spend")
    check("the victim's spend did not move", before is not None and before > 0 and after == before, (before, after))
    unrelated = {"x-envoy-added-by-the-gate": name}
    for door, headers in (("bearer", bearer(token(victim))), ("gate", gate(assertion(victim)))):
        status, text = chat(headers | unrelated)
        check(f"{door}: an unrelated header with an isis: value passes", status == 200, (status, text))
    status, text = chat(bearer(key), extra={"user": "ordinary-customer"})
    check("an sk- key may still name an ordinary customer", status == 200, (status, text))
    chat(bearer(token(Identity("spoof-app", RICH))), extra={"user": "someone-else"})
    status, record = customer("someone-else")
    check("a body user cannot move an isis app's spend elsewhere", status != 200, (status, record))


def discovery_identifies_itself() -> None:
    """The CDN in front of the real isis answers 403 to urllib's default User-Agent."""
    agents = fake_isis.discovery_agents
    passed = len(agents) >= 2 and not any(agent.startswith("Python-urllib") for agent in agents)
    check("discovery and key requests do not send Python-urllib's User-Agent", passed, agents)


def concurrent_first_requests() -> None:
    with ThreadPoolExecutor(8) as pool:
        statuses = list(pool.map(lambda _: via_bearer(Identity("burst-app", RICH)), range(8)))
    check("concurrent first requests of one app all succeed", all(s == 200 for s, _ in statuses), statuses)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def ui_sign_in(person: dict) -> dict:
    """Walk the admin UI's sign-in against the fake isis and return the session cookie's claims."""
    fake_isis.signed_in.clear()
    fake_isis.signed_in.update(person)
    jar = CookieJar()
    opener = urllib.request.build_opener(
        _NoRedirect(), urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile="/t/cert.pem")),
    )
    url = PROXY + "/sso/key/generate"
    for _ in range(3):
        try:
            with opener.open(url, timeout=60) as response:
                return {"stopped": response.status, "url": url, "body": response.read(200).decode()}
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location")
            if location is None:
                return {"stopped": error.code, "url": url, "body": error.read(300).decode()}
            url = location if "://" in location else PROXY + location
            if any(cookie.name == "token" for cookie in jar):
                break
    cookie = next((cookie.value for cookie in jar if cookie.name == "token"), None)
    if cookie is None:
        return {"stopped": "no session cookie", "url": url}
    payload = cookie.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def admin_ui() -> None:
    people = (("roy", ["litellm-admins"], "proxy_admin"), ("guest", ["other"], "internal_user_viewer"))
    for name, groups, role in people:
        person = {"sub": f"person-{name}", "preferred_username": name, "email": f"{name}@example.com", "groups": groups}
        claims = ui_sign_in(person)
        passed = claims.get("user_role") == role and claims.get("user_id") == f"person-{name}"
        check(f"admin UI sign-in: groups {groups} give {role}", passed, claims)


def main() -> None:
    wait_for_proxy()
    outage()
    fake_isis.serve()
    groups = (scopes_and_doors, discovery_identifies_itself, budgets, admin, refusals, forged_customers,
              concurrent_first_requests, admin_ui)
    for group in groups:
        group()
    finish("behaviour")


if __name__ == "__main__":
    main()
