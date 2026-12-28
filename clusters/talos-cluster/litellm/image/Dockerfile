# LiteLLM with the isis SDK, built reproducibly. Push it to zot.horus.maix.ovh/litellm-isis and pin
# it as zot.maix.ovh/litellm-isis: one registry, reached by two names.
FROM ghcr.io/berriai/litellm-database:v1.108.10@sha256:ff0a4cb6aa43898d8ae5f3912b85bcb0b06340452bda1844a9ca1b1a4c393b5b
COPY requirements.txt /tmp/requirements.txt
# The image ships no pip, so a throwaway venv installs. --no-deps keeps LiteLLM's own
# cryptography and PyJWT, which the tests check.
RUN PYTHONDONTWRITEBYTECODE=1 /app/.venv/bin/python -m venv /tmp/installer \
    && PYTHONDONTWRITEBYTECODE=1 /tmp/installer/bin/pip install --no-cache-dir --no-deps --no-compile \
        --only-binary=:all: --require-hashes --target /app/.venv/lib/python3.13/site-packages \
        -r /tmp/requirements.txt \
    && rm -rf /tmp/installer /tmp/requirements.txt
