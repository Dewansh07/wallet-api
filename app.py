"""Wallet HTTP API, standard library only."""

import json
import re
from http import HTTPStatus
from socket import timeout as SocketTimeout
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from wallet import MAX_BALANCE_PAISE, Wallet, WalletBusy

HOST = "127.0.0.1"
PORT = 8000
MAX_BODY_BYTES = 4096

ACCOUNT_ROUTE = re.compile(r"/accounts/([^/]+)/(deposits|balance)")

STATUS_FOR_OUTCOME = {
    "ok": HTTPStatus.OK,
    "not_found": HTTPStatus.NOT_FOUND,
    "insufficient_funds": HTTPStatus.CONFLICT,
    "key_conflict": HTTPStatus.CONFLICT,
    "same_account": HTTPStatus.UNPROCESSABLE_ENTITY,
    "balance_too_large": HTTPStatus.UNPROCESSABLE_ENTITY,
}

DEPOSIT_ERRORS = {
    "not_found": "account not found",
    "key_conflict": "idempotency key was already used for another deposit to this account",
    "balance_too_large": "account balance would be too large",
}

# shown at GET / so the live link isn't just a 404
INDEX = {
    "service": "wallet api",
    "endpoints": {
        "POST /accounts": "create an account",
        "POST /accounts/{id}/deposits": {"amount_paise": 1000},
        "GET /accounts/{id}/balance": "read a balance",
        "POST /transfers": {
            "source_account_id": "1",
            "destination_account_id": "2",
            "amount_paise": 250,
        },
    },
}


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    request_queue_size = 32


class WalletRequestHandler(WSGIRequestHandler):
    timeout = 5


class HttpError(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or []


def send_json(start_response, status, payload, extra_headers=None):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(f"{status.value} {status.phrase}", headers)
    return [body]


def get_content_length(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        raise HttpError(HTTPStatus.BAD_REQUEST, "invalid Content-Length")

    if length < 0 or length > MAX_BODY_BYTES:
        raise HttpError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            f"Content-Length must be between 0 and {MAX_BODY_BYTES} bytes",
        )
    return length


def read_json(environ, length):
    try:
        raw = environ["wsgi.input"].read(length)
    except SocketTimeout:
        raise HttpError(HTTPStatus.REQUEST_TIMEOUT, "request body timed out")

    if len(raw) != length:
        raise HttpError(HTTPStatus.BAD_REQUEST, "incomplete request body")

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HttpError(HTTPStatus.BAD_REQUEST, "request body must be valid JSON")

    if not isinstance(payload, dict):
        raise HttpError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
    return payload


def get_idempotency_key(environ):
    key = environ.get("HTTP_IDEMPOTENCY_KEY")
    if key is not None and not key.strip():
        raise HttpError(HTTPStatus.BAD_REQUEST, "Idempotency-Key must not be blank")
    return key


def parse_amount(payload):
    amount = payload.get("amount_paise")
    # bool is a subclass of int
    if isinstance(amount, bool) or not isinstance(amount, int):
        return None
    if amount <= 0 or amount > MAX_BALANCE_PAISE:
        return None
    return amount


def handle_create_account(wallet):
    account_id, balance = wallet.create_account()
    return HTTPStatus.CREATED, {"account_id": account_id, "balance_paise": balance}


def handle_balance(wallet, account_id):
    balance = wallet.balance(account_id)
    if balance is None:
        raise HttpError(HTTPStatus.NOT_FOUND, "account not found")
    return HTTPStatus.OK, {"account_id": account_id, "balance_paise": balance}


def handle_deposit(wallet, account_id, payload, key):
    amount = parse_amount(payload)
    if amount is None:
        raise HttpError(HTTPStatus.BAD_REQUEST, "amount_paise must be a positive integer")

    outcome, balance = wallet.deposit(account_id, amount, key)
    if outcome != "ok":
        raise HttpError(STATUS_FOR_OUTCOME[outcome], DEPOSIT_ERRORS[outcome])

    return HTTPStatus.OK, {"account_id": account_id, "balance_paise": balance}


def handle_transfer(wallet, payload, key):
    source = payload.get("source_account_id")
    destination = payload.get("destination_account_id")
    amount = parse_amount(payload)

    ids_valid = all(isinstance(x, str) and x for x in (source, destination))
    if not ids_valid or amount is None:
        raise HttpError(
            HTTPStatus.BAD_REQUEST,
            "source_account_id, destination_account_id, and positive integer amount_paise are required",
        )

    outcome, body = wallet.transfer(source, destination, amount, key)
    return STATUS_FOR_OUTCOME[outcome], body


def dispatch(wallet, environ):
    method = environ["REQUEST_METHOD"]
    path = environ.get("PATH_INFO", "")

    account_id = None
    match = ACCOUNT_ROUTE.fullmatch(path)
    if match:
        account_id, action = match.groups()
    elif path == "/accounts":
        action = "create"
    elif path == "/transfers":
        action = "transfer"
    elif path == "/":
        action = "index"
    else:
        raise HttpError(HTTPStatus.NOT_FOUND, "route not found")

    allowed = "GET" if action in ("index", "balance") else "POST"
    if method != allowed:
        raise HttpError(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed", [("Allow", allowed)])

    length = get_content_length(environ)

    if action == "index":
        return HTTPStatus.OK, INDEX
    if action == "create":
        return handle_create_account(wallet)
    if action == "balance":
        return handle_balance(wallet, account_id)

    payload = read_json(environ, length)
    key = get_idempotency_key(environ)

    if action == "deposits":
        return handle_deposit(wallet, account_id, payload, key)
    return handle_transfer(wallet, payload, key)


def create_app(wallet=None):
    if wallet is None:
        wallet = Wallet()

    def app(environ, start_response):
        headers = []
        try:
            status, payload = dispatch(wallet, environ)
        except HttpError as err:
            status, payload, headers = err.status, {"error": err.message}, err.headers
        except WalletBusy:
            # nothing was written, safe to retry
            status = HTTPStatus.SERVICE_UNAVAILABLE
            payload = {"error": "database is busy, retry shortly"}
            headers = [("Retry-After", "1")]

        return send_json(start_response, status, payload, headers)

    return app


if __name__ == "__main__":
    app = create_app()
    with make_server(HOST, PORT, app, ThreadingWSGIServer, WalletRequestHandler) as server:
        print(f"Wallet API running on http://{HOST}:{PORT}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down")
