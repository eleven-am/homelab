"""The checks that the unchanged deployed config boots and authenticates."""

import fake_isis
from harness import MASTER, Binding, Identity, assertion, bearer, check, finish, gate, request, token, wait_for_proxy


def main() -> None:
    wait_for_proxy()
    fake_isis.serve()
    app = Identity("boot-app", "ai:foundation")
    status, text = request("/v1/models", headers=bearer(MASTER))
    check("deployed config: master key lists models", status == 200, (status, text))
    status, text = request("/v1/models", headers=bearer(token(app)))
    check("deployed config: isis token accepted", status == 200, (status, text))
    status, text = request("/v1/models", headers=gate(assertion(app, Binding("GET", "/v1/models"))))
    check("deployed config: gate assertion accepted", status == 200, (status, text))
    finish("boot")


if __name__ == "__main__":
    main()
