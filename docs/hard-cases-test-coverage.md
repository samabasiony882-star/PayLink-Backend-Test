# PayLink Hard Cases – Test Coverage

This document summarizes the automated test coverage reviewed against the eight hard cases in the PayLink Student Brief.

## 1. Hard Cases Coverage

| Hard Case | Coverage | Relevant Test Coverage |
|---|---|---|
| HC1 – Duplicate Payment / Idempotency | Covered | Idempotent retry, changed-payload conflict, and PostgreSQL concurrent requests using the same idempotency key. |
| HC2 – ElectroCo Timeout | Covered | 10-second timeout handling, Unknown state, held funds, customer processing notification, and status-inquiry retry schedule. |
| HC3 – AquaCo Rejection | Covered | AquaCo rejection-code mapping, Failed payment state, release of held funds, and rejection reason in notification payload. |
| HC4 – Concurrent Payments | Covered | PostgreSQL concurrent holds, insufficient-balance handling, and ledger consistency. |
| HC5 – Notification Provider Failure | Covered | SMS provider failure, independent Push notification, three retries, Undelivered status, and payment/ledger integrity. |
| HC6 – Duplicate TopUpNet Callback | Covered | Duplicate callback ignored, no second settlement, and duplicate event logging. |
| HC7 – Settlement Mismatch | Covered | Failed-vs-success mismatch reported, discrepancy audited, and payment state and wallet balances preserved. |
| HC8 – Adding a New Biller | Partially covered | Adapter registry extensibility and per-biller payment/status routing are tested. Full configuration-to-integration extension without modifying existing modules is not independently demonstrated by this test alone. |

## 2. Additional Tests Added

### 2.1 Idempotency Payload Conflict

`test_reusing_idempotency_key_with_changed_payload_is_rejected`

- Reuses a customer's idempotency key with a changed payment amount.
- Expects `IdempotencyConflictError`.
- Verifies that only one payment remains.
- Verifies that ledger entries and wallet balances do not change.

### 2.2 AquaCo Rejection Lifecycle

`test_aquaco_rejection_fails_payment_and_releases_all_held_funds`

- Simulates AquaCo's `AMOUNT_EXCEEDS_BILL` rejection.
- Verifies the payment transitions to Failed.
- Verifies all held funds are released.
- Verifies that no final charge is recorded.

### 2.3 New Biller Adapter Registration

`test_registry_accepts_a_new_biller_adapter_without_changing_payment_service`

- Registers a new adapter under a new biller code.
- Verifies payment routing and status inquiry.
- Verifies case-insensitive biller-code routing.
- Demonstrates adapter registry extensibility without changing PaymentService in the test scenario.

### 2.4 Concurrent Idempotency

`test_postgresql_concurrent_same_idempotency_key_creates_one_payment`

- Sends concurrent payment requests using the same idempotency key.
- Verifies that both requests resolve to the same payment.
- Verifies that the biller adapter is called only once.
- Verifies that only one payment and its corresponding ledger operations are created.
- Verifies the final wallet balances.

## 3. Important Test Scope Notes

- The ElectroCo timeout test uses a deterministic delayed adapter to simulate a response exceeding the 10-second timeout. It does not perform a real 12-second network call.
- Payment notification integration tests verify notification creation and template selection. The current test providers are mocks; they do not prove successful delivery through a live Twilio account.
- The AquaCo lifecycle test uses a deterministic adapter stub to verify PayLink's wallet and ledger behavior after rejection. The existing AquaCo adapter tests separately verify SOAP rejection-code mapping. This is not a live AquaCo network test.
- PostgreSQL concurrency tests require a dedicated test database.
- HC8 demonstrates registry extensibility and routing, but a complete end-to-end configuration-only onboarding test remains a possible improvement.

## 4. Test Execution

Run the full test suite from the project root:

```bash
python -m pytest -q
```

### Latest Full Suite Verification

- **523 passed**
- **0 failed**
- **4 warnings**
- Execution time: **11.18 seconds**

The warnings are deprecation and SQLAlchemy warnings; they did not cause test failures.

## 5. Database Configuration

Set `DATABASE_URL` for the application database and `TEST_DATABASE_URL` for the dedicated PostgreSQL test database.

Never point `TEST_DATABASE_URL` at the development database.

Example:

```bash
export DATABASE_URL="postgresql+psycopg://USER:PASSWORD@localhost:5433/paylink_db"
export TEST_DATABASE_URL="postgresql+psycopg://USER:PASSWORD@localhost:5433/paylink_test"
```

Use the actual credentials configured in the local environment.

---

**Review Status:** All 523 tests passed in the latest full-suite run. HC8 still has a documented coverage limitation.