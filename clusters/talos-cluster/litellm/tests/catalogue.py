"""The checks on the deployed models: every catalogue name, its price, and the old names."""

import json
import urllib.error
import urllib.request

import yaml

import fake_isis
import fake_provider
import harness
from isis_auth import MODEL_SCOPES

CHAT_BODY = {"messages": [{"role": "user", "content": "hi"}]}
QUESTIONS = {"q": {"type": "choice", "criteria": {"a": "x", "b": "y"}}}
CALLS = {
    "embedding": ("/v1/embeddings", {"input": "hi"}),
    "rerank": ("/v1/rerank", {"query": "q", "documents": ["d"]}),
    "decision": ("/v1/systemone", {"state": "s", "questions": QUESTIONS}),
}


def call(name: str, bearer: str) -> tuple[int, float | None, str]:
    """Call ``name`` on the API its family uses; return the status, the priced cost and the body."""
    family = name.removeprefix("osiris/").removesuffix("-pro")
    path, body = CALLS.get(family, (harness.CHAT, CHAT_BODY))
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"}
    request = urllib.request.Request(harness.PROXY + path, json.dumps({"model": name, **body}).encode(), headers)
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


def granted(subject: str, scopes: str) -> str:
    """Mint an access token for an app holding ``scopes``."""
    return harness.token(harness.Identity(subject, scopes))


def catalogue(models: dict) -> None:
    for scope, name in MODEL_SCOPES.items():
        if scope == "ai:openrouter":
            continue
        got = call(name, granted(f"cat-{name}", f"{scope} ai:budget:1000"))
        expected = expected_cost(name, models[name])
        harness.check(f"{scope} calls {name} at {expected:.10f}", priced(name, got, expected), got)
    got = call("openrouter/some/model", granted("cat-wild", "ai:openrouter ai:budget:1000"))
    passed = priced("", got, fake_provider.WILDCARD_COST)
    harness.check("openrouter/* takes the cost OpenRouter reports", passed, got)
    for name in ("foundation-opus", "foundation-glimmer"):
        got = call(name, granted(f"five-{name}", f"ai:{name}"))
        harness.check(f"the default $5 budget admits {name} without max_tokens", got[0] == 200, got)
    unmarked = "isis/foundation-a-ultra"
    got = call(unmarked, granted("unmarked", f"ai:{unmarked}"))
    harness.check("a model not marked isis_grantable cannot be granted", got[0] in (401, 403), got)


def old_names(models: dict, aliases: dict) -> None:
    for old, new in aliases.items():
        got = call(old, harness.MASTER)
        harness.check(f"old name {old} still serves {new}", priced(new, got, expected_cost(new, models[new])), got)
    for allowed, name in (("osiris/foundation", "osiris/foundation"), ("osiris/*", "osiris/embedding")):
        _, text = harness.request("/key/generate", {"models": [allowed]}, harness.bearer(harness.MASTER))
        got = call(name, json.loads(text)["key"])
        harness.check(f"a key limited to {allowed} calls {name}", got[0] == 200, got)
    got = call("osiris/foundation-a-pro", granted("old-name", "ai:foundation"))
    harness.check("an isis grant does not reach another model by its old name", got[0] in (401, 403), got)
    removed_names = (
        "osiris/agentic", "osiris/foundation-max", "osiris/foundation-lite", "osiris/embedding-v3",
        "osiris/rerank-qwen", "osiris/speech-clone",
    )
    for removed in removed_names:
        got = call(removed, harness.MASTER)
        harness.check(f"removed name {removed} is gone", got[0] != 200, got)


def main() -> None:
    harness.wait_for_proxy()
    fake_isis.serve()
    fake_provider.serve()
    config = yaml.safe_load(open("/t/conf/priced.yaml"))
    models = {model["model_name"]: model.get("model_info", {}) for model in config["model_list"]}
    catalogue(models)
    old_names(models, config["router_settings"]["model_group_alias"])
    harness.finish("catalogue")


if __name__ == "__main__":
    main()
