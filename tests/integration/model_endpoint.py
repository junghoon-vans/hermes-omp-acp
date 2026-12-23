"""Local OpenAI-compatible peer that makes real OMP read a test file."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading


class ModelEndpoint:
    def __init__(self, probe):
        self.requests = []
        self.errors = []
        self.tool_name = "read"
        self.failing_models = set()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(request)
                if request["model"] in owner.failing_models:
                    self.send_error(503, "fixture model is unavailable")
                    return
                tools = [message for message in request["messages"] if message["role"] == "tool"]
                if tools:
                    match = re.search(r"NATIVE_READ_[a-f0-9]{16}", json.dumps(tools))
                    if match is None:
                        owner.errors.append("The model did not receive the native read tool's file contents")
                        self.send_error(400, owner.errors[-1])
                        return
                    delta = {"content": match.group()}
                    finish = "stop"
                else:
                    delta = {"tool_calls": [{
                        "index": 0, "id": "read-probe", "type": "function",
                        "function": {
                            "name": owner.tool_name,
                            "arguments": json.dumps({"path": str(probe)} if owner.tool_name == "read" else {}),
                        },
                    }]}
                    finish = "tool_calls"
                chunks = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                     "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}},
                ]
                payload = "".join("data: " + json.dumps({
                    "id": "fixture-completion", "object": "chat.completion.chunk", "created": 0,
                    "model": request["model"], **chunk,
                }) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
                encoded = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
