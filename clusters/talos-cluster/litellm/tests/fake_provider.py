"""A fake model provider on :8080 answering every API the configured models use, with fixed usage."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

INPUT_TOKENS = 1000
OUTPUT_TOKENS = 500
WILDCARD_COST = 0.0123  # what OpenRouter reports for a model the config does not price


def serve() -> None:
    """Serve the fake provider in the background."""
    server = ThreadingHTTPServer(("0.0.0.0", 8080), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        body = json.dumps(_answer(self.path, request)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _answer(path: str, request: dict) -> dict:
    model = request.get("model", "fake")
    if path.endswith("/messages"):
        return {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
        }
    if path.endswith("/chat/completions"):
        usage = {"prompt_tokens": INPUT_TOKENS, "completion_tokens": OUTPUT_TOKENS,
                 "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS}
        if model == "some/model":
            usage["cost"] = WILDCARD_COST
        choice = {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        return {"id": "chat-1", "object": "chat.completion", "created": 1, "model": model,
                "choices": [choice], "usage": usage}
    if path.endswith("/responses"):
        message = {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": "ok", "annotations": []}]}
        return {"id": "resp_1", "object": "response", "created_at": 1, "status": "completed", "model": model,
                "output": [message], "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS,
                                               "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS}}
    if path.endswith("/embeddings"):
        return {"object": "list", "model": model, "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
                "usage": {"prompt_tokens": INPUT_TOKENS, "total_tokens": INPUT_TOKENS}}
    if path.endswith("/rerank"):
        ranking = [{"index": 0, "relevance_score": 0.9}]
        return {"id": "rerank-1", "object": "list", "model": model, "results": ranking, "data": ranking,
                "meta": {"billed_units": {"search_units": 1}}, "usage": {"total_tokens": INPUT_TOKENS}}
    answer = {"type": "choice", "choice": "a", "confidence": 1.0, "probabilities": {"a": 1.0}}
    return {"model": model, "answers": {"q": answer}, "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": 0}}
