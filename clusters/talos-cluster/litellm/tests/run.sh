#!/bin/bash
# Runs the isis auth tests against the deployed LiteLLM image, with a fake isis and fake models.
# Usage, on a Docker host: bash run.sh <litellm manifests directory> <name prefix>
# Creates containers, a network and a temp directory under the prefix and removes them on exit.
# Images are left in place. Exit status is non-zero when any check fails.
set -eu
SRC=$(cd "$1" && pwd)
NAME=$2
WORK=$(mktemp -d "/tmp/$NAME-run-XXXXXX")
IMAGE=$(grep -m1 -o 'ghcr.io/berriai/litellm-database:[^ ]*' "$SRC/deployment.yaml")
POSTGRES=postgres:17@sha256:bac8128cd62a35471a1e97966861aa2ac88c8d2f408767a425ae70695a607c99

cleanup() {
  docker rm -f -v "$NAME-proxy" "$NAME-db" "$NAME-client" "$NAME-step" >/dev/null 2>&1 || true
  docker network rm "$NAME-net" >/dev/null 2>&1 || true
  docker run --rm --name "$NAME-step" --network none -v "$WORK:/t" --entrypoint sh "$IMAGE" \
    -c 'rm -rf /t/sdk /t/conf' >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

step() {
  docker run --rm --name "$NAME-step" -v "$SRC:/src:ro" -v "$WORK:/t" --entrypoint /app/.venv/bin/python \
    "$IMAGE" "$@"
}

chmod 755 "$WORK"
mkdir "$WORK/sdk" "$WORK/conf"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=isis.test -addext subjectAltName=DNS:isis.test \
  -keyout "$WORK/key.pem" -out "$WORK/cert.pem" 2>/dev/null
chmod 644 "$WORK"/*.pem
step /src/tests/prepare.py /src /t/conf

echo "== install the SDK with the deployment's init container command"
docker run --rm --name "$NAME-step" -v "$SRC/isis-requirements.txt:/requirements/isis-requirements.txt:ro" \
  -v "$WORK/sdk:/isis-sdk" --entrypoint sh "$IMAGE" -c "$(cat "$WORK/conf/install.sh")"

docker network create --internal "$NAME-net" >/dev/null
docker run -d --name "$NAME-db" --network "$NAME-net" --network-alias db --cpus 2 --memory 1g \
  -e POSTGRES_PASSWORD=test -e POSTGRES_DB=litellm "$POSTGRES" >/dev/null
for _ in $(seq 30); do docker exec "$NAME-db" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 && break; sleep 2; done

proxy() {
  docker rm -f -v "$NAME-proxy" >/dev/null 2>&1 || true
  docker run -d --name "$NAME-proxy" --network "$NAME-net" --network-alias proxy --cpus 3 --memory 4g \
    -v "$WORK/conf/$1:/app/config.yaml:ro" -v "$SRC/isis_auth.py:/app/isis_auth.py:ro" \
    -v "$WORK/sdk:/isis-sdk:ro" -v "$WORK/cert.pem:/t/cert.pem:ro" --env-file "$WORK/conf/$2" \
    -e DATABASE_URL=postgresql://postgres:test@db:5432/litellm -e LITELLM_MASTER_KEY=sk-test-master \
    -e LITELLM_SALT_KEY=sk-test-salt -e SSL_CERT_FILE=/t/cert.pem -e LITELLM_LOCAL_MODEL_COST_MAP=True \
    "$IMAGE" --config /app/config.yaml --port 4000 >/dev/null
}

client() {
  docker run --rm --name "$NAME-client" --network "$NAME-net" --network-alias isis.test --memory 1g \
    -v "$SRC/tests:/tests:ro" -v "$SRC/isis_auth.py:/src/isis_auth.py:ro" -v "$WORK:/t:ro" -v "$WORK/sdk:/isis-sdk:ro" -e PYTHONPATH=/isis-sdk \
    -e PYTHONDONTWRITEBYTECODE=1 --entrypoint /app/.venv/bin/python "$IMAGE" -u "/tests/$1" "$2"
}

failed=0

echo "== the proxy refuses to start without an isis setting"
proxy config.yaml incomplete.env
if timeout 240 docker wait "$NAME-proxy" >/dev/null && docker logs "$NAME-proxy" 2>&1 | grep -q "KeyError: 'ISIS_ISSUER'"; then
  echo "PASS missing ISIS_ISSUER stops the start"
else
  echo "FAIL missing ISIS_ISSUER did not stop the start"
  failed=1
fi

echo "== behaviour, with the real general and LiteLLM settings"
proxy config.yaml proxy.env
client client.py behaviour || failed=1
[ "$failed" = 0 ] || docker logs --tail 60 "$NAME-proxy" 2>&1

echo "== the unchanged deployed config boots and authenticates"
proxy real-config.yaml proxy.env
client client.py boot || { failed=1; docker logs --tail 60 "$NAME-proxy" 2>&1; }
echo "== the deployed models and prices, against a fake provider"
proxy priced.yaml proxy.env
client catalogue.py "" || { failed=1; docker logs --tail 80 "$NAME-proxy" 2>&1; }
exit "$failed"
