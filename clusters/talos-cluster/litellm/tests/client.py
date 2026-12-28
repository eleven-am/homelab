"""The checks: ``client.py behaviour`` or ``client.py boot``. Exits non-zero when a check fails."""

import base64
import json
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar

from isis_sdk import Caller, Credential, SubjectKind

import fake_isis

PROXY = "http://proxy:4000"
APP = "https://ai.maix.ovh"
CHAT = "/v1/chat/completions"
MASTER = "sk-test-master"
DOORS = ("bearer", "gate")
results: list[bool] = []


def check(name: str, passed: bool, got: object = "") -> None:
    results.append(passed)
    print(f"{'PASS' if passed else 'FAIL'} {name}" + ("" if passed else f"  got: {str(got)[:300]}"), flush=True)


def caller(app: str, scopes: str) -> Caller:
    return Caller(subject=app, kind=SubjectKind.SERVICE, credential=Credential.OAUTH, scopes=tuple(scopes.split()))


def token(app: str, scopes: str, audience: str = APP) -> str:
    return fake_isis.ISSUER.access_token(audience, caller(app, scopes))


def assertion(app: str, scopes: str, method: str, path: str, audience: str = APP, origin: str = APP) -> str:
    return fake_isis.ISSUER.assertion_bound_to(audience, caller(app, scopes), method, origin + path.split("?")[0])


def request(path: str, body: dict | None = None, bearer: str | None = None, gate: str | None = None) -> tuple[int, str]:
    headers = {"Content-Type": "application/json"}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    if gate is not None:
        headers["X-Isis-Assertion"] = gate
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(PROXY + path, data=data, headers=headers), timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def chat(model: str = "foundation", **credentials: str) -> tuple[int, str]:
    return request(CHAT, {"model": model, "messages": [{"role": "user", "content": "hi"}]}, **credentials)


def through(door: str, app: str, scopes: str, model: str = "foundation") -> tuple[int, str]:
    if door == "bearer":
        return chat(model, bearer=token(app, scopes))
    return chat(model, gate=assertion(app, scopes, "POST", CHAT))


def stored_budget(app: str) -> dict:
    status, text = request(f"/customer/info?end_user_id={app}", bearer=token("admin-app", "ai:admin"))
    return json.loads(text)["litellm_budget_table"] if status == 200 else {"status": status, "text": text}


def wait_for_proxy() -> None:
    for _ in range(100):
        try:
            urllib.request.urlopen(PROXY + "/health/readiness", timeout=3)
            return
        except OSError:
            time.sleep(3)
    sys.exit("FAIL the proxy did not become ready")


def old_keys() -> None:
    status, text = request("/key/generate", {"models": ["foundation"]}, bearer=MASTER)
    key = json.loads(text).get("key", "")
    check("old keys: master key creates a virtual key", status == 200 and key.startswith("sk-"), (status, text))
    check("old keys: sk- key calls its model", chat(bearer=key)[0] == 200, chat(bearer=key))
    check("old keys: sk- key stays limited to its models", chat("foundation-haiku", bearer=key)[0] in (401, 403))
    check("old keys: master key still works", chat(bearer=MASTER)[0] == 200)
    check("old keys: unknown sk- key refused", chat(bearer="sk-not-a-key")[0] == 401)


def outage() -> None:
    status, text = chat(bearer=token("early-app", "ai:foundation"))
    check("isis unreachable: isis credential answers 503", status == 503, (status, text))
    old_keys()


def scopes_and_doors() -> None:
    for door in DOORS:
        app = f"models-{door}"
        scopes = "ai:foundation ai:budget:1000"
        status, text = through(door, app, scopes)
        check(f"{door}: granted model allowed", status == 200, (status, text))
        for model in ("foundation-haiku", "openrouter/x/y"):
            status, text = through(door, app, scopes, model)
            check(f"{door}: ungranted {model} refused", status in (401, 403), (status, text))
        status, text = through(door, f"wild-{door}", "ai:openrouter ai:budget:1000", "openrouter/x/y")
        check(f"{door}: ai:openrouter grants openrouter/*", status == 200, (status, text))
        status, text = through(door, f"wild-{door}", "ai:openrouter ai:budget:1000")
        check(f"{door}: ai:openrouter grants nothing else", status in (401, 403), (status, text))
        for scopes, label in (("", "no scope"), ("ai:unknown other:read", "unknown scopes")):
            status, text = through(door, f"none-{door}", scopes)
            check(f"{door}: {label} grants no model", status in (401, 403), (status, text))


def budgets() -> None:
    for door in DOORS:
        for label, scopes, expected in (
            ("default budget is 5", "ai:foundation", 5.0),
            ("budget scope is applied", "ai:foundation ai:budget:20", 20.0),
            ("highest of two budgets wins", "ai:foundation ai:budget:10 ai:budget:50", 50.0),
            ("highest wins in the other order", "ai:foundation ai:budget:50 ai:budget:10", 50.0),
        ):
            app = f"budget-{door}-{uuid.uuid4().hex[:6]}"
            status, text = through(door, app, scopes)
            stored = stored_budget(app)
            passed = status == 200 and stored.get("max_budget") == expected and stored.get("budget_duration") == "1mo"
            check(f"{door}: {label}", passed, (status, text, stored))
        status, text = through(door, f"bad-{door}", "ai:foundation ai:budget:lots")
        check(f"{door}: malformed budget refused", status == 401, (status, text))
        exceeded(door)


def exceeded(door: str) -> None:
    app, accepted = f"spender-{door}", 0
    for _ in range(30):
        status, text = through(door, app, "ai:foundation")
        if status != 200:
            break
        accepted += 1
        time.sleep(1)
    passed = accepted >= 1 and status in (400, 422, 429) and "budget" in text.lower()
    check(f"{door}: budget exceeded is refused (after {accepted} calls)", passed, (status, text))
    status, text = through(door, app, "ai:foundation ai:budget:1000")
    check(f"{door}: a higher budget scope applies at once", status == 200, (status, text))


def admin() -> None:
    routes = (
        ("/model/info", None),
        ("/budget/new", "budget"),
        ("/customer/list", None),
        ("/key/generate", "key"),
    )
    for door in DOORS:
        for who, scopes, is_admin in (("admin-app", "ai:admin", True), ("plain-app", "ai:foundation ai:budget:1000", False)):
            for path, kind in routes:
                body = {"budget": {"budget_id": f"b-{door}-{who}", "max_budget": 1}, "key": {}}.get(kind)
                method = "GET" if body is None else "POST"
                if door == "bearer":
                    credentials = {"bearer": token(who, scopes)}
                else:
                    credentials = {"gate": assertion(who, scopes, method, path)}
                status, text = request(path, body, **credentials)
                # LiteLLM lets every authenticated caller read the model list.
                allowed = is_admin or path == "/model/info"
                passed = status == 200 if allowed else status in (401, 403)
                check(f"{door}: {'admin' if is_admin else 'non-admin'} on {path} {'allowed' if allowed else 'refused'}", passed, (status, text))


def refusals() -> None:
    app, scopes = "refused-app", "ai:foundation ai:budget:1000"
    used = assertion(app, scopes, "POST", CHAT)
    check("assertion accepted once", chat(gate=used)[0] == 200)
    cases = (
        ("replayed assertion", {"gate": used}, "replayed"),
        ("wrong htm", {"gate": assertion(app, scopes, "GET", CHAT)}, "wrong_htm"),
        ("wrong htu path", {"gate": assertion(app, scopes, "POST", "/v1/completions")}, "wrong_htu"),
        ("wrong htu origin", {"gate": assertion(app, scopes, "POST", CHAT, origin="https://evil.test")}, "wrong_htu"),
        ("assertion for another audience", {"gate": assertion(app, scopes, "POST", CHAT, audience="https://other.test")}, "wrong_aud"),
        ("token for another audience", {"bearer": token(app, scopes, "https://other.test")}, "wrong_aud"),
        ("assertion sent as bearer", {"bearer": assertion(app, scopes, "POST", CHAT)}, "wrong_typ"),
        ("bad assertion does not fall back to a good token", {"gate": used, "bearer": token(app, scopes)}, "replayed"),
        ("bad assertion does not fall back to the master key", {"gate": "junk", "bearer": MASTER}, "isis auth"),
        ("tampered token", {"bearer": token(app, scopes)[:-6] + "AAAAAA"}, "isis auth"),
    )
    for name, credentials, reason in cases:
        status, text = chat(**credentials)
        check(f"refused: {name}", status == 401 and reason in text, (status, text))
    for name, credentials in (("neither credential", {}), ("empty bearer", {"bearer": ""})):
        status, text = chat(**credentials)
        check(f"refused: {name}", status == 401, (status, text))
    spoof = {"model": "foundation", "user": "someone-else", "messages": [{"role": "user", "content": "hi"}]}
    request(CHAT, spoof, bearer=token("spoof-app", scopes))
    status, text = request("/customer/info?end_user_id=someone-else", bearer=MASTER)
    check("a body user cannot move spend to another app", status != 200, (status, text))


def concurrent_first_requests() -> None:
    with ThreadPoolExecutor(8) as pool:
        statuses = list(pool.map(lambda _: through("bearer", "burst-app", "ai:foundation ai:budget:1000"), range(8)))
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
    for name, groups, role in (("roy", ["litellm-admins"], "proxy_admin"), ("guest", ["other"], "internal_user_viewer")):
        claims = ui_sign_in({"sub": f"person-{name}", "preferred_username": name, "email": f"{name}@example.com", "groups": groups})
        passed = claims.get("user_role") == role and claims.get("user_id") == f"person-{name}"
        check(f"admin UI sign-in: groups {groups} give {role}", passed, claims)


def boot() -> None:
    status, text = request("/v1/models", bearer=MASTER)
    check("deployed config: master key lists models", status == 200, (status, text))
    status, text = request("/v1/models", bearer=token("boot-app", "ai:foundation"))
    check("deployed config: isis token accepted", status == 200, (status, text))
    status, text = request("/v1/models", gate=assertion("boot-app", "ai:foundation", "GET", "/v1/models"))
    check("deployed config: gate assertion accepted", status == 200, (status, text))


def main(suite: str) -> None:
    wait_for_proxy()
    if suite == "behaviour":
        outage()
        fake_isis.serve()
        for group in (scopes_and_doors, budgets, admin, refusals, concurrent_first_requests, admin_ui):
            group()
    else:
        fake_isis.serve()
        boot()
    print(f"== {suite}: {sum(results)} passed, {len(results) - sum(results)} failed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main(sys.argv[1])
