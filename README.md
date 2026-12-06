# Wallet API

A small wallet API using Python's standard library and SQLite. Balances and transfer amounts are in paise.

```sh
python3 app.py
```

The server listens on `http://127.0.0.1:8000` and saves data to `wallet.sqlite3`.

- `POST /accounts` creates an account.
- `POST /accounts/{id}/deposits` accepts `{"amount_paise":1000}`.
- `GET /accounts/{id}/balance` reads a balance.
- `POST /transfers` accepts `{"source_account_id":"1","destination_account_id":"2","amount_paise":250}`.

Deposits and transfers accept an `Idempotency-Key` header. Transfers are atomic and reject overdrafts.
