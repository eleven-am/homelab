#!/bin/bash
# Builds the LiteLLM image and tests it with a fake isis and fake models.
# Usage, on a Docker host: bash run.sh <litellm manifests directory> <name prefix>
# Creates an image, containers, a network and a temp directory under the prefix and removes them
# on exit. Pulled base images are left in place. Exit status is non-zero when any check fails.
set -eu
SRC=$(cd "$1" && pwd)
NAME=$2
WORK=$(mktemp -d "/tmp/$NAME-run-XXXXXX")
IMAGE="$NAME-image:test"
BASE=$(sed -n 's/^FROM //p' "$SRC/image/Dockerfile")
POSTGRES=postgres:17@sha256:bac8128cd62a35471a1e97966861aa2ac88c8d2f408767a425ae70695a607c99

cleanup() {
  docker rm -f -v "$NAME-proxy" "$NAME-db" "$NAME-client" "$NAME-step" >/dev/null 2>&1 || true
  docker network rm "$NAME-net" >/dev/null 2>&1 || true
  docker run --rm --name "$NAME-step" --network none -v "$WORK:/t" --entrypoint sh "$IMAGE" \
    -c 'rm -rf /t/conf' >/dev/null 2>&1 || true
  docker image rm "$IMAGE" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

step() {
  docker run --rm --name "$NAME-step" -v "$SRC:/src:ro" -v "$WORK:/t" --entrypoint /app/.venv/bin/python \
    "$IMAGE" "$@"
}

versions() {
  docker run --rm --name "$NAME-step" --network none --entrypoint /app/.venv/bin/python "$1" -c \
    'import importlib.metadata as m; print(m.version("cryptography"), m.version("pyjwt"))'
}

requirement_complaints() {
  docker run --rm --name "$NAME-step" --network none --entrypoint sh "$1" -c \
    '/app/.venv/bin/python -m venv /tmp/v &&
     /tmp/v/bin/pip --disable-pip-version-check --python /app/.venv/bin/python check || true'
}

failed=0
report() {
  if [ "$1" = 0 ]; then echo "PASS $2"; else echo "FAIL $2"; failed=1; fi
}

echo "== build the image"
bash "$SRC/image/build.sh" "$IMAGE" "$WORK/build.json" >/dev/null 2>&1
grep -o '"containerimage.digest": *"[^"]*"' "$WORK/build.json"
kept=0; [ "$(versions "$IMAGE")" = "$(versions "$BASE")" ] || kept=1
report "$kept" "the image keeps LiteLLM's own cryptography and PyJWT ($(versions "$IMAGE"))"
complaints=$(requirement_complaints "$IMAGE")
added=0; [ "$complaints" = "$(requirement_complaints "$BASE")" ] || added=1
report "$added" "pip check says nothing the base image does not already say: $complaints"

chmod 755 "$WORK"
mkdir "$WORK/conf"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=isis.test -addext subjectAltName=DNS:isis.test \
  -keyout "$WORK/key.pem" -out "$WORK/cert.pem" 2>/dev/null
chmod 644 "$WORK"/*.pem
step /src/tests/prepare.py /src /t/conf

docker network create --internal "$NAME-net" >/dev/null
docker run -d --name "$NAME-db" --network "$NAME-net" --network-alias db --cpus 2 --memory 1g \
  -e POSTGRES_PASSWORD=test -e POSTGRES_DB=litellm "$POSTGRES" >/dev/null
for _ in $(seq 30); do
  docker exec "$NAME-db" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 && break
  sleep 2
done

proxy() {
  docker rm -f -v "$NAME-proxy" >/dev/null 2>&1 || true
  docker run -d --name "$NAME-proxy" --network "$NAME-net" --network-alias proxy --cpus 3 --memory 4g \
    -v "$WORK/conf/$1:/app/config.yaml:ro" -v "$SRC/isis_auth.py:/app/isis_auth.py:ro" \
    -v "$WORK/cert.pem:/t/cert.pem:ro" --env-file "$WORK/conf/$2" \
    -e DATABASE_URL=postgresql://postgres:test@db:5432/litellm -e LITELLM_MASTER_KEY=sk-test-master \
    -e LITELLM_SALT_KEY=sk-test-salt -e SSL_CERT_FILE=/t/cert.pem -e LITELLM_LOCAL_MODEL_COST_MAP=True \
    "$IMAGE" --config /app/config.yaml --port 4000 >/dev/null
}

suite() {
  docker run --rm --name "$NAME-client" --network "$NAME-net" --network-alias isis.test --memory 1g \
    -v "$SRC/tests:/tests:ro" -v "$SRC/isis_auth.py:/src/isis_auth.py:ro" -v "$SRC/config.yaml:/src/config.yaml:ro" \
    -v "$WORK:/t:ro" --env-file "$WORK/conf/proxy.env" -e PYTHONPATH=/src -e PYTHONDONTWRITEBYTECODE=1 \
    -e LITELLM_LOCAL_MODEL_COST_MAP=True \
    --entrypoint /app/.venv/bin/python "$IMAGE" -u "/tests/$1"
}

refuses_to_start() {
  proxy "$1" "$2"
  stopped=1
  if timeout 240 docker wait "$NAME-proxy" >/dev/null && docker logs "$NAME-proxy" 2>&1 | grep -q "$3"; then
    stopped=0
  fi
  report "$stopped" "$4 stops the start"
}

echo "== the proxy refuses to start when something required is missing"
refuses_to_start config.yaml incomplete.env "KeyError: 'ISIS_ISSUER'" "a missing ISIS_ISSUER"
refuses_to_start ungrantable.yaml proxy.env "is marked isis_grantable" "a config with no grantable model"

echo "== behaviour, with the real general and LiteLLM settings"
proxy config.yaml proxy.env
suite behaviour.py || { failed=1; docker logs --tail 60 "$NAME-proxy" 2>&1; }

echo "== the unchanged deployed config boots and authenticates"
proxy real-config.yaml proxy.env
suite boot.py || { failed=1; docker logs --tail 60 "$NAME-proxy" 2>&1; }

echo "== the deployed models and prices, against a fake provider"
proxy priced.yaml proxy.env
suite catalogue.py || { failed=1; docker logs --tail 80 "$NAME-proxy" 2>&1; }
exit "$failed"
