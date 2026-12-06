"""Starter HTTP service for the wallet API."""

from wsgiref.simple_server import make_server


def app(environ, start_response):
    if environ["REQUEST_METHOD"] == "GET" and environ["PATH_INFO"] == "/health":
        status, body = "200 OK", b'{"status":"ok"}'
    else:
        status, body = "404 Not Found", b'{"error":"route not found"}'

    start_response(status, [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ])
    return [body]


if __name__ == "__main__":
    with make_server("127.0.0.1", 8000, app) as server:
        print("Wallet API listening on http://127.0.0.1:8000")
        server.serve_forever()
