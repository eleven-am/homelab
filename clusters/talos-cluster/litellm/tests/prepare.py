"""Derive the test inputs from the deployed manifests: proxy configs, env files and install script.

Usage: prepare.py <litellm manifests directory> <output directory>. Model upstreams are replaced by
priced fakes; every other setting and every literal env value is the deployed one, except the
addresses of isis and of the proxy itself, which point at the test network.
"""

import pathlib
import sys

import yaml

FAKE_MODELS = ("foundation", "haiku", "openrouter/*")
REDIRECTED = {"https://isis.maix.ovh": "https://isis.test", "https://litellm.horus.maix.ovh": "http://proxy:4000"}


def main(source: pathlib.Path, output: pathlib.Path) -> None:
    deployment = yaml.safe_load((source / "deployment.yaml").read_text())
    pod = deployment["spec"]["template"]["spec"]
    install = next(c for c in pod["initContainers"] if c["name"] == "install-isis-sdk")
    (output / "install.sh").write_text(install["command"][-1])

    env = _literal_env(next(c for c in pod["containers"] if c["name"] == "litellm"))
    env |= {"GENERIC_CLIENT_ID": "litellm-test", "GENERIC_CLIENT_SECRET": "test-secret"}
    _write_env(output / "proxy.env", env)
    _write_env(output / "incomplete.env", {k: v for k, v in env.items() if k != "ISIS_ISSUER"})

    real = (source / "config.yaml").read_text()
    (output / "real-config.yaml").write_text(real)
    config = yaml.safe_load(real)
    config["model_list"] = [_fake_model(name) for name in FAKE_MODELS]
    config.pop("router_settings")
    config["general_settings"].pop("pass_through_endpoints")
    config["general_settings"]["proxy_batch_write_at"] = 3
    (output / "config.yaml").write_text(yaml.safe_dump(config))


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
        "model_info": {"max_output_tokens": 20},
    }


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]))
