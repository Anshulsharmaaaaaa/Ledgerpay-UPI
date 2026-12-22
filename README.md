# Ledgerpay-UPI
moneyledger

A UPI-style payments simulation: accounts with virtual payment addresses (VPAs), phone OTP login, a UPI PIN on every payment, Collect requests, QR codes, push notifications, a web app, and a double-entry ledger that is audited after every operation.

This is a documented simulation. There is no bank or NPCI integration.

Run it
pip install -r requirements.txt
uvicorn upi.api:app --reload        # web app at http://127.0.0.1:8000, API docs at /docs
python -m pytest                    # SQLite; the 4 Postgres concurrency tests are skipped

In development, login codes are printed to the console instead of being sent by SMS.

Configuration
Variable	Purpose
DATABASE_URL	Default sqlite:///upi.db. Use postgresql://... or postgres://... (as Render provides) for Postgres.
ADMIN_TOKEN	Required for GET /ledger/check, sent as the X-Admin-Token header. If unset, that endpoint refuses every request.
OTP_SECRET	Key used to hash login codes. Set it in production; if unset, codes stop working after a restart.
TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM	Send login codes by SMS. Numbers are treated as +91 mobile numbers.
FCM_PROJECT_ID, GOOGLE_APPLICATION_CREDENTIALS	Send push notifications through Firebase. The path points to a service-account JSON file.
Tests
python -m pytest                                              # SQLite
TEST_DATABASE_URL=postgresql://user:pass@host/db python -m pytest   # Postgres, including concurrency tests

Tests never read DATABASE_URL and they drop all tables, so point TEST_DATABASE_URL at a throwaway database.

The concurrency tests run real parallel threads against Postgres. They check that five simultaneous payments from one balance produce exactly one success, that opposite transfers do not deadlock, that a repeated idempotency key moves money once, and that a Collect request can be paid only once.

Endpoints
Auth: POST /auth/otp/request, POST /auth/otp/verify (returns a bearer token), POST /auth/logout
Account: POST /users (register), GET /accounts/{vpa} (public payee check), GET /me
Money: POST /topup, POST /pay, GET /history
Collect: POST /collect, GET /collect/pending, POST /collect/{id}/respond
QR: GET /qr?amount_paise= returns a upi://pay link and an SVG
Push: POST /devices registers a push token
Admin: GET /ledger/check with X-Admin-Token

Logged-in endpoints need Authorization: Bearer <token>. Payments and Collect responses also need the 4-digit UPI PIN, as real UPI does.

Design choices
Integer paise, never floats. Floating-point money loses cents.
Double-entry ledger. Every movement writes a debit and a credit that sum to zero. GET /ledger/check verifies that the balances sum to zero, that each balance matches its entries, and that each transaction balances.
Idempotent payments. A pay request carries an idempotency_key. A retry returns the original result without a second debit. The PIN is checked before the key is looked up, and a key used by another payer is refused.
Locks in a fixed order. Accounts are locked in id order, so two transfers in opposite directions queue behind each other instead of deadlocking.
Failures are recorded. An insufficient-balance payment is stored as FAILED with a reason.
Collect lifecycle. A request is PENDING, then SUCCESS, DECLINED, or EXPIRED. Expiry is checked when the payer responds.
Velocity limit. A payer can make 5 payments per minute.
Login codes. Six digits, stored only as an HMAC, valid for 5 minutes, locked after 5 wrong tries, and sent at most 3 times an hour. The response is the same whether or not the number is registered. Sessions are random tokens, stored only as hashes, valid for 7 days.
Limits and what is not verified live
Twilio SMS and FCM push are implemented, but they have not been run against live services, because no credentials are configured here.
QR scanning uses the browser's BarcodeDetector (Chrome on Android). Other browsers can paste the UPI link instead.
There is no Dockerfile or Render blueprint yet.
Login is OTP-based. The UPI PIN is still required for money movement, which is how real UPI works.
