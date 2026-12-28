"""Derive the test inputs from the deployed manifests: proxy configs and env files.

Usage: prepare.py <litellm manifests directory> <output directory>. ``config.yaml`` gets mocked,
expensive models so budgets run out; ``priced.yaml`` keeps the deployed models and prices and only
points them at the fake provider. Every other setting and every literal env value is the deployed one, except the
addresses of isis and of the proxy itself, which point at the test network.
"""

import pathlib
import sys

import yaml

FAKE_MODELS = ("foundation", "foundation-haiku", "openrouter/*")
FAKE_PROVIDER = "http://isis.test:8080"
PROVIDER_PATHS = {
    "anthropic": "", "typesafe": "", "openai": "/v1", "voyage": "/v1", "openrouter": "/api/v1", "cohere": "/v1/rerank",
}
REDIRECTED = {"https://isis.maix.ovh": "https://isis.test", "https://litellm.horus.maix.ovh": "http://proxy:4000"}


def main(source: pathlib.Path, output: pathlib.Path) -> None:
    deployment = yaml.safe_load((source / "deployment.yaml").read_text())
    containers = deployment["spec"]["template"]["spec"]["containers"]
    env = _literal_env(next(c for c in containers if c["name"] == "litellm"))
    env |= {"GENERIC_CLIENT_ID": "litellm-test", "GENERIC_CLIENT_SECRET": "test-secret"}
    _write_env(output / "proxy.env", env)
    _write_env(output / "incomplete.env", {k: v for k, v in env.items() if k != "ISIS_ISSUER"})

    real = (source / "config.yaml").read_text()
    (output / "real-config.yaml").write_text(real)
    priced = yaml.safe_load(real)
    for model in priced["model_list"]:
        _use_fake_provider(model["litellm_params"])
    priced["general_settings"].pop("pass_through_endpoints")
    (output / "priced.yaml").write_text(yaml.safe_dump(priced))
    config = yaml.safe_load(real)
    config["model_list"] = [_fake_model(name) for name in FAKE_MODELS]
    config.pop("router_settings")
    config["general_settings"].pop("pass_through_endpoints")
    config["general_settings"]["proxy_batch_write_at"] = 3
    config["general_settings"]["user_header_name"] = "X-Named-User"
    config["general_settings"]["user_header_mappings"] = [
        {"header_name": "X-Mapped-Customer", "litellm_user_role": "customer"}
    ]
    (output / "config.yaml").write_text(yaml.safe_dump(config))
    for model in config["model_list"]:
        del model["model_info"]["isis_grantable"]
    (output / "ungrantable.yaml").write_text(yaml.safe_dump(config))


def _use_fake_provider(params: dict) -> None:
    provider = params["model"].split("/")[0]
    if provider in PROVIDER_PATHS:
        params["api_base"] = FAKE_PROVIDER + PROVIDER_PATHS[provider]
        params["api_key"] = "fake"


def _literal_env(container: dict) -> dict[str, str]:
    env = {}
    for variable in container["env"]:
        name, value = variable["name"], variable.get("value")
        if value is None or name.lower().endswith("_proxy"):
            continue
        for deployed, test in REDIRECTED.items():
            value = value.replace(deployed, test)
        env[name] = value
    return env


def _write_env(path: pathlib.Path, env: dict[str, str]) -> None:
    path.write_text("".join(f"{name}={value}\n" for name, value in env.items()))


def _fake_model(name: str) -> dict:
    return {
        "model_name": name,
        "litellm_params": {
            "model": "openai/*" if name.endswith("*") else f"openai/fake-{name}",
            "api_key": "fake",
            "api_base": "http://127.0.0.1:1",
            "mock_response": "ok",
            "input_cost_per_token": 0.1,
            "output_cost_per_token": 0.1,
        },
        "model_info": {"max_output_tokens": 20, "isis_grantable": True},
    }


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
