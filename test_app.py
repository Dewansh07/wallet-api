import io
import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from app import MAX_BODY_BYTES, create_app
from wallet import MAX_BALANCE_PAISE, Wallet


class ApiClient:
    """Calls the WSGI app directly, no real server needed."""

    def __init__(self, app):
        self.app = app
        self.response_headers = {}

    def request(self, method, path, body=None, headers=None, raw_body=None, content_length=None):
        if raw_body is not None:
            data = raw_body
        elif body is not None:
            data = json.dumps(body).encode()
        else:
            data = b""

        if content_length is None:
            content_length = len(data)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "CONTENT_LENGTH": str(content_length),
            "wsgi.input": io.BytesIO(data),
        }
        for name, value in (headers or {}).items():
            environ["HTTP_" + name.upper().replace("-", "_")] = value

        result = {}

        def start_response(status, response_headers):
            result["status"] = status
            self.response_headers = dict(response_headers)

        body_chunks = self.app(environ, start_response)
        status_code = int(result["status"].split()[0])
        return status_code, json.loads(b"".join(body_chunks))


class WalletApiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "test.sqlite3"
        self.client = ApiClient(create_app(Wallet(self.db_path)))

    def reopen(self, **wallet_options):
        self.client = ApiClient(create_app(Wallet(self.db_path, **wallet_options)))

    def create_account(self):
        status, body = self.client.request("POST", "/accounts")
        self.assertEqual(status, 201)
        return body["account_id"]

    def deposit(self, account_id, amount, headers=None):
        body = {"amount_paise": amount}
        return self.client.request("POST", f"/accounts/{account_id}/deposits", body, headers)

    def transfer(self, source, destination, amount, headers=None):
        body = {
            "source_account_id": source,
            "destination_account_id": destination,
            "amount_paise": amount,
        }
        return self.client.request("POST", "/transfers", body, headers)

    def balance(self, account_id):
        status, body = self.client.request("GET", f"/accounts/{account_id}/balance")
        self.assertEqual(status, 200)
        return body["balance_paise"]

    def test_transfer_moves_money(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 2000)

        status, body = self.transfer(source, destination, 750)

        self.assertEqual(status, 200)
        self.assertEqual(body["source_balance_paise"], 1250)
        self.assertEqual(self.balance(destination), 750)

    def test_transfer_refuses_insufficient_funds_without_changing_balances(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 100)

        status, body = self.transfer(source, destination, 101)

        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "insufficient funds")
        self.assertEqual(self.balance(source), 100)
        self.assertEqual(self.balance(destination), 0)

    def test_same_account_and_unknown_accounts(self):
        account = self.create_account()

        self.assertEqual(self.transfer(account, account, 1)[0], 422)
        self.assertEqual(self.transfer(account, "missing", 1)[0], 404)
        self.assertEqual(self.deposit("missing", 1)[0], 404)
        self.assertEqual(self.client.request("GET", "/accounts/missing/balance")[0], 404)
        self.assertEqual(self.balance(account), 0)

    def test_retried_transfer_only_applies_once(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 1000)
        headers = {"Idempotency-Key": "payment-42"}

        first = self.transfer(source, destination, 300, headers)
        second = self.transfer(source, destination, 300, headers)

        self.assertEqual(first, second)
        self.assertEqual(self.balance(source), 700)
        self.assertEqual(self.balance(destination), 300)

    def test_reusing_transfer_key_with_different_amount_conflicts(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 1000)
        headers = {"Idempotency-Key": "transfer-conflict"}

        self.assertEqual(self.transfer(source, destination, 300, headers)[0], 200)
        status, body = self.transfer(source, destination, 301, headers)

        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "idempotency key was already used for another transfer")
        self.assertEqual(self.balance(source), 700)
        self.assertEqual(self.balance(destination), 300)

    def test_refused_transfer_can_be_retried_after_deposit(self):
        source = self.create_account()
        destination = self.create_account()
        headers = {"Idempotency-Key": "retry-after-deposit"}

        self.assertEqual(self.transfer(source, destination, 100, headers)[0], 409)

        self.deposit(source, 150)
        first_success = self.transfer(source, destination, 100, headers)
        self.assertEqual(first_success[0], 200)
        self.assertEqual(self.transfer(source, destination, 100, headers), first_success)

        self.assertEqual(self.balance(source), 50)
        self.assertEqual(self.balance(destination), 100)

    def test_deposit_key_survives_restart(self):
        account = self.create_account()
        other = self.create_account()
        headers = {"Idempotency-Key": "persistent-deposit"}

        first = self.deposit(account, 250, headers)
        self.assertEqual(first, (200, {"account_id": account, "balance_paise": 250}))
        self.deposit(account, 500)

        self.reopen()
        self.assertEqual(self.deposit(account, 250, headers), first)
        self.assertEqual(self.deposit(account, 251, headers)[0], 409)
        # keys are per account for deposits
        self.assertEqual(self.deposit(other, 251, headers)[0], 200)

        self.assertEqual(self.balance(account), 750)
        self.assertEqual(self.balance(other), 251)

    def test_balances_and_transfer_key_survive_restart(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 1000)
        headers = {"Idempotency-Key": "persistent-payment"}

        first = self.transfer(source, destination, 300, headers)
        self.assertEqual(first[0], 200)

        self.reopen()
        self.assertEqual(self.balance(source), 700)
        self.assertEqual(self.balance(destination), 300)

        self.assertEqual(self.transfer(source, destination, 300, headers), first)
        self.assertEqual(self.balance(source), 700)
        self.assertEqual(self.balance(destination), 300)

        self.assertNotIn(self.create_account(), (source, destination))

    def test_blank_idempotency_key_is_rejected(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 100)

        status, body = self.transfer(source, destination, 1, {"Idempotency-Key": "  "})

        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "Idempotency-Key must not be blank")
        self.assertEqual(self.balance(source), 100)

    def test_amount_above_max_is_rejected(self):
        account = self.create_account()

        status, _ = self.deposit(account, MAX_BALANCE_PAISE + 1)

        self.assertEqual(status, 400)
        self.assertEqual(self.balance(account), 0)

    def test_balance_cannot_overflow(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 100)
        self.assertEqual(self.deposit(destination, MAX_BALANCE_PAISE)[0], 200)

        self.assertEqual(
            self.deposit(destination, 1),
            (422, {"error": "account balance would be too large"}),
        )
        self.assertEqual(
            self.transfer(source, destination, 1),
            (422, {"error": "destination balance would be too large"}),
        )
        self.assertEqual(self.balance(source), 100)
        self.assertEqual(self.balance(destination), MAX_BALANCE_PAISE)

    def test_bad_json_and_non_integer_amounts(self):
        source = self.create_account()
        destination = self.create_account()

        status, _ = self.client.request(
            "POST", f"/accounts/{source}/deposits", raw_body=b'{"amount_paise":'
        )
        self.assertEqual(status, 400)

        for amount in (True, 100.0):
            with self.subTest(amount=amount):
                self.assertEqual(self.deposit(source, amount)[0], 400)
                self.assertEqual(self.transfer(source, destination, amount)[0], 400)

        self.assertEqual(self.balance(source), 0)
        self.assertEqual(self.balance(destination), 0)

    def test_bad_content_length(self):
        account = self.create_account()
        path = f"/accounts/{account}/deposits"
        cases = [
            (-1, 413),
            (MAX_BODY_BYTES + 1, 413),
            ("oops", 400),
            (128, 400),  # says 128 but the body is shorter
        ]

        for declared, expected in cases:
            with self.subTest(content_length=declared):
                status, _ = self.client.request(
                    "POST", path, {"amount_paise": 100}, content_length=declared
                )
                self.assertEqual(status, expected)

        self.assertEqual(self.balance(account), 0)

    def test_root_lists_endpoints(self):
        status, body = self.client.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("POST /transfers", body["endpoints"])

    def test_wrong_method_returns_405_with_allow_header(self):
        cases = [
            ("GET", "/accounts", "POST"),
            ("GET", "/accounts/1/deposits", "POST"),
            ("POST", "/accounts/1/balance", "GET"),
            ("GET", "/transfers", "POST"),
            ("POST", "/", "GET"),
        ]

        for method, path, allowed in cases:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.client.request(method, path)[0], 405)
                self.assertEqual(self.client.response_headers["Allow"], allowed)

        self.assertEqual(self.client.request("GET", "/missing")[0], 404)

    def test_locked_database_returns_503_and_retry_works(self):
        self.reopen(busy_timeout=0.05)
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 100)
        headers = {"Idempotency-Key": "locked-database"}

        def assert_busy(response):
            self.assertEqual(response[0], 503)
            self.assertEqual(self.client.response_headers["Retry-After"], "1")

        with closing(sqlite3.connect(self.db_path)) as other:
            other.execute("BEGIN IMMEDIATE")
            assert_busy(self.transfer(source, destination, 40, headers))
            assert_busy(self.deposit(source, 1))
            assert_busy(self.client.request("POST", "/accounts"))
            other.rollback()

        self.assertEqual(self.balance(source), 100)
        self.assertEqual(self.balance(destination), 0)

        self.assertEqual(self.transfer(source, destination, 40, headers)[0], 200)
        self.assertEqual(self.balance(source), 60)
        self.assertEqual(self.balance(destination), 40)

    def test_concurrent_transfers_dont_lose_money(self):
        wallet = Wallet(self.db_path)
        source, _ = wallet.create_account()
        destination, _ = wallet.create_account()
        wallet.deposit(source, 800)

        workers = 16
        barrier = Barrier(workers, timeout=5)

        def send_100():
            barrier.wait()
            outcome, _ = wallet.transfer(source, destination, 100)
            return outcome

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(send_100) for _ in range(workers)]
            outcomes = [f.result() for f in futures]

        self.assertEqual(outcomes.count("ok"), 8)
        self.assertEqual(outcomes.count("insufficient_funds"), 8)
        self.assertEqual(wallet.balance(source), 0)
        self.assertEqual(wallet.balance(destination), 800)


if __name__ == "__main__":
    unittest.main(verbosity=2)
