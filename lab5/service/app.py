import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


def add(a, b):
    return a + b


class Handler(BaseHTTPRequestHandler):

    def send_json(self, status, data):
        body = json.dumps(data).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)

        if url.path == "/":
            self.send_json(200, {
                "service": "devops-demo-service",
                "version": "1.0"
            })

        elif url.path == "/health":
            self.send_json(200, {"status": "ok"})

        elif url.path == "/add":
            try:
                params = parse_qs(url.query)

                a = int(params["a"][0])
                b = int(params["b"][0])

                self.send_json(200, {"result": add(a, b)})

            except (KeyError, ValueError):
                self.send_json(400, {
                    "error": "Invalid parameters"
                })

        else:
            self.send_json(404, {"error": "Not found"})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    print("Server started on port 8080", flush=True)
    server.serve_forever()
