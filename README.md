# Wallet API

A small wallet service. Accounts hold a balance in paise, and you can deposit money and move it between accounts. It only uses the Python standard library plus SQLite, so there's nothing to install.

Live demo: https://dewansh07.pythonanywhere.com (open it to see the list of endpoints)

## Running it

```sh
python3 app.py           # starts the server on http://127.0.0.1:8000
python3 -m unittest -v   # runs the tests
```

Data is stored in `wallet.sqlite3` in the project folder, so balances are still there after a restart.

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/` | lists the endpoints and example request bodies |
| POST | `/accounts` | creates an account with a balance of 0 |
| POST | `/accounts/{id}/deposits` | body: `{"amount_paise": 1000}` |
| GET | `/accounts/{id}/balance` | |
| POST | `/transfers` | body: `{"source_account_id": "1", "destination_account_id": "2", "amount_paise": 250}` |

Trying it with curl (swap `BASE` for `http://127.0.0.1:8000` to hit a local server):

```sh
BASE=https://dewansh07.pythonanywhere.com

curl -X POST $BASE/accounts    # note the account_id it returns, e.g. 1
curl -X POST $BASE/accounts    # e.g. 2
curl -X POST $BASE/accounts/1/deposits -d '{"amount_paise":1000}'
curl -X POST $BASE/transfers \
  -d '{"source_account_id":"1","destination_account_id":"2","amount_paise":250}'
curl $BASE/accounts/2/balance
```

The live demo is shared, so the ids you get back might not be 1 and 2. Use whatever ids `/accounts` returns.

## Errors

- Amounts have to be positive whole numbers (no floats). The max is the signed 64-bit limit, and no balance can go above that either.
- Not enough money in the source account gives `409`, and nothing changes.
- Unknown account gives `404`. Transferring to the same account gives `422`.
- Bad JSON or missing fields give `400`. A body bigger than 4 KB gives `413`. Wrong method on a valid route gives `405`.
- If another writer keeps the database locked for more than 5 seconds you get `503` with a `Retry-After` header. Nothing was applied in that case, so it's safe to retry.

## How it works

Every deposit and transfer runs inside one SQLite transaction started with `BEGIN IMMEDIATE`. That takes the write lock before any balance is read, so two requests can't both read the same balance and both spend it. There's also a `CHECK` constraint on the table so a balance can never go below zero, even if the app code had a bug.

Deposits and transfers accept an optional `Idempotency-Key` header. If you send the same request again with the same key, you get the original response back and the money only moves once. Using the same key with different details gives `409`. Only successful requests are saved, so if a transfer is refused for low funds you can top up and retry it with the same key. Keys are stored in SQLite, so this still works after a restart.

## Tests

The two required cases are `test_transfer_moves_money` (a transfer that works) and `test_transfer_refuses_insufficient_funds_without_changing_balances` (one that gets refused).

There are also tests for idempotency (including after reopening the database), input validation and error codes, and overflow limits. One concurrency test has 16 threads each trying to move 100 out of a balance of 800 at the same time. Exactly 8 should succeed and no money should go missing.

## What I'd do next

Right now each account is just a balance column. I'd rather keep an append-only ledger of every deposit and transfer and work out balances from that. You'd get a full history and could double check any balance.

Other things that are missing: there's no auth, transfer idempotency keys are global instead of per user, and saved keys never expire.
