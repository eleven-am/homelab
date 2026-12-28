"""The checks on the deployed models: every catalogue name, its price, and the old names."""

import json
import sys
import urllib.error
import urllib.request

import yaml

import client
import fake_isis
import fake_provider

CHAT_BODY = {"messages": [{"role": "user", "content": "hi"}]}
CALLS = {
    "embedding": ("/v1/embeddings", {"input": "hi"}),
    "rerank": ("/v1/rerank", {"query": "q", "documents": ["d"]}),
    "decision": ("/v1/systemone", {"state": "s", "questions": {"q": {"type": "choice", "criteria": {"a": "x", "b": "y"}}}}),
}


def call(name: str, bearer: str) -> tuple[int, float | None, str]:
    """Call ``name`` on the API its family uses; return the status, the priced cost and the body."""
    family = name.removeprefix("osiris/").removesuffix("-pro")
    path, body = CALLS.get(family, (client.CHAT, CHAT_BODY))
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"}
    request = urllib.request.Request(client.PROXY + path, json.dumps({"model": name, **body}).encode(), headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            cost = response.headers.get("x-litellm-response-cost")
            return response.status, None if cost is None else float(cost), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, None, error.read().decode()


def expected_cost(name: str, info: dict) -> float:
    if name == "rerank":
        return info["input_cost_per_query"]
    cost = fake_provider.INPUT_TOKENS * info["input_cost_per_token"]
    if name.startswith(("foundation", "vision")):
        cost += fake_provider.OUTPUT_TOKENS * info["output_cost_per_token"]
    return cost


def priced(name: str, got: tuple[int, float | None, str], expected: float) -> bool:
    status, cost, _ = got
    return status == 200 and cost is not None and abs(cost - expected) <= expected * 1e-6


def catalogue(models: dict) -> None:
    names = [scope.removeprefix("ai:") for scope in _scopes() if scope != "ai:openrouter"]
    client.check("every catalogue name is a configured model", all(name in models for name in names), names)
    for name in names:
        got = call(name, client.token(f"cat-{name}", f"ai:{name} ai:budget:1000"))
        expected = expected_cost(name, models[name])
        client.check(f"ai:{name} calls {name} at {expected:.10f}", priced(name, got, expected), got)
    wildcard = call("openrouter/some/model", client.token("cat-wild", "ai:openrouter ai:budget:1000"))
    client.check("openrouter/* takes the cost OpenRouter reports", priced("", wildcard, fake_provider.WILDCARD_COST), wildcard)
    for name in ("foundation-opus", "foundation-glimmer"):
        got = call(name, client.token(f"five-{name}", f"ai:{name}"))
        client.check(f"the default $5 budget admits {name} without max_tokens", got[0] == 200, got)


def _scopes() -> list[str]:
    source = open("/src/isis_auth.py").read()
    block = source[source.index("CATALOGUE = (") : source.index("MODEL_SCOPES =")]
    namespace: dict = {}
    exec(block, namespace)
    return [f"ai:{name}" for name in namespace["CATALOGUE"]] + ["ai:openrouter"]


def old_names(models: dict, aliases: dict) -> None:
    for old, new in aliases.items():
        got = call(old, client.MASTER)
        client.check(f"old name {old} still serves {new}", priced(new, got, expected_cost(new, models[new])), got)
    for allowed, name in (("osiris/foundation", "osiris/foundation"), ("osiris/*", "osiris/embedding")):
        _, text = client.request("/key/generate", {"models": [allowed]}, bearer=client.MASTER)
        got = call(name, json.loads(text)["key"])
        client.check(f"a key limited to {allowed} calls {name}", got[0] == 200, got)
    got = call("osiris/foundation-a-pro", client.token("old-name", "ai:foundation"))
    client.check("an isis grant does not reach another model by its old name", got[0] in (401, 403), got)
    for removed in ("osiris/agentic", "osiris/foundation-max", "osiris/rerank-qwen", "osiris/speech-clone"):
        got = call(removed, client.MASTER)
        client.check(f"removed name {removed} is gone", got[0] != 200, got)


def main() -> None:
    client.wait_for_proxy()
    fake_isis.serve()
    fake_provider.serve()
    config = yaml.safe_load(open("/t/conf/priced.yaml"))
    models = {model["model_name"]: model.get("model_info", {}) for model in config["model_list"]}
    catalogue(models)
    old_names(models, config["router_settings"]["model_group_alias"])
    passed = sum(client.results)
    print(f"== catalogue: {passed} passed, {len(client.results) - passed} failed")
    sys.exit(0 if all(client.results) else 1)


if __name__ == "__main__":
    main()
