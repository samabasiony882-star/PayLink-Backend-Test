# PayLink Implementation Decisions

This document records architectural and domain decisions confirmed during implementation. Original requirements and design diagrams remain unchanged.

---

## ID-01: Agent Payment Funding Source

**Status:** Resolved during implementation.

**Problem discovered:**
The original requirements describe customer wallet payments, agent cash top-ups, and agent commissions, but do not explicitly connect these flows to explain how an agent-assisted bill payment is funded.

**Confirmed decision:**
1. The customer gives cash to the Agent.
2. The Agent performs a Cash Top-up into the customer's PayLink wallet.
3. The Agent initiates the bill payment through the PayLink terminal.
4. The bill amount and service fee are held/deducted from the customer's wallet.
5. When the payment reaches `Completed`, the Agent receives a commission equal to 40% of the service fee in the Agent's wallet.
6. The Agent's wallet does not fund the bill payment.
7. The customer is not charged twice: the cash top-up credits the customer's wallet, and the bill payment is subsequently deducted from that wallet.

**Related requirements:** FR-4, FR-9, FR-17.

---

## ID-02: Payment Limit Calculation

**Status:** Resolved during implementation.

**Problem discovered:**
The requirements define single-payment and daily payment limits but do not explicitly clarify whether service fees are included when calculating these limits.

**Confirmed decision:**
1. Single-payment limits are calculated using `bill_amount` only.
2. Daily payment limits are calculated using the sum of eligible `bill_amount` values for the applicable day.
3. `service_fee` is excluded from both single-payment and daily limit calculations.
4. The customer must still have sufficient wallet balance to cover `total_amount = bill_amount + service_fee`.
5. The existing limit values and eligibility rules from FR-18 remain unchanged.

**Related requirement:** FR-18.

---

## ID-03: Idempotency Key Uniqueness Scope

**Status:** Resolved during implementation.

**Problem discovered:**
FR-10 requires unique idempotency keys to prevent duplicate payment execution, but does not explicitly define whether uniqueness is global or scoped to each customer.

**Confirmed decision:**
1. Idempotency keys are unique per customer, not globally.
2. The database must enforce a composite unique constraint on `(customer_id, idempotency_key)`.
3. The same key may be used by different customers.
4. Reusing the same key by the same customer must return the original payment result and must never execute a second payment.
5. If the same customer reuses a key with different payment data, the system must not execute another payment. Per `ID-09`, the API rejects the request with HTTP `409 Conflict` using deterministic request payload hash comparison in the service layer.

**Related requirements:** FR-10, A-09.

---

## ID-04: Payment States

**Status:** Resolved during implementation.

**Confirmed decision:**
The Payment Model must support exactly these eight states:

1. `Initiated`
2. `FundsHeld`
3. `Rejected`
4. `SentToBiller`
5. `Completed`
6. `Failed`
7. `Unknown`
8. `Refunded`

**Reason:**
`Rejected` is explicitly required by FR-11 and the Class Diagram, although it is missing from the original ERD state list.

**Related requirements:** FR-11, FR-14.

---

## ID-05: Positive Bill Amount

**Status:** Resolved during implementation.

**Confirmed decision:**
1. `bill_amount` must be strictly greater than zero (`bill_amount > 0`).
2. The database must enforce this using a CHECK constraint.
3. The minimum payment limit of 5 EGP remains a configurable business rule enforced by the application, not a database constraint.

**Reason:**
A zero-value bill does not represent an actual payment transaction. The database should reject zero or negative bill amounts, while the configurable minimum payment limit remains separate.

**Related requirement:** FR-18.

---

## ID-06: Payment Amount Invariants

**Status:** Resolved during implementation.

**Confirmed decision:**
1. `service_fee` must be greater than or equal to zero (`service_fee >= 0`).
2. Zero service fees are allowed to support promotional offers defined in FR-16.
3. `total_amount` must equal `bill_amount + service_fee`.
4. The database must enforce both rules using CHECK constraints.
5. All monetary values must use exact decimal arithmetic, never floating-point arithmetic.

**Reason:**
Service fees may be zero during promotions, but must never be negative. The total payment amount must always match the bill amount plus its service fee.

**Related requirement:** FR-16.

---

## ID-07: Retry Count Validation

**Status:** Resolved during implementation.

**Confirmed decision:**
1. `retry_count` defaults to `0`.
2. `retry_count` must never be negative (`retry_count >= 0`).
3. The database must enforce non-negative values using a CHECK constraint.
4. The maximum of three retry attempts defined in FR-13 must be enforced in application/business logic, not through a hardcoded database upper-bound constraint.
5. After three unsuccessful retries, the payment waits for reconciliation according to FR-13.

**Related requirement:** FR-13.

---

## ID-08: Payment Fields and Indexing Decisions

**Status:** Resolved during implementation.

### 1. Field Lengths

Use the following `VARCHAR` lengths:

| Field | Length |
|---|---:|
| `reference_number` | 64 |
| `idempotency_key` | 255 |
| `account_identifier` | 100 |
| `current_state` | 20 |

These are implementation choices because the original ERD does not specify lengths. They may be revisited if actual integration requirements justify changes.

### 2. Case Sensitivity

Use standard case-sensitive uniqueness for:
- `reference_number`
- Composite uniqueness of `(customer_id, idempotency_key)`

Do not create case-insensitive functional unique indexes for these fields.

### 3. Composite Lookup Index

Add a non-unique composite index:

`ix_payments_customer_id_created_at`

Columns:
- `customer_id`
- `created_at`

**Reason:** Support efficient customer payment history queries and daily payment-limit calculations based on `bill_amount`, as defined in ID-02 and FR-18.

---

## ID-09: Idempotency Payload Validation

**Status:** Resolved during implementation.

**Problem discovered:**
A-09 asks what should happen when the same idempotency key is reused with modified payment request data, such as a different amount or biller.

**Confirmed decision:**
1. When the same customer submits the same idempotency key with identical payment request data, the system returns the original payment result.
2. When the same customer reuses the same key with different payment request data, the system rejects the new request.
3. The API returns HTTP `409 Conflict` with a clear error indicating that the idempotency key was already used with different request data.
4. The system must not create another Payment record or execute another payment operation.
5. The system must not hold or deduct any additional customer funds.
6. Request payload comparison must use a deterministic hash of the relevant payment request fields.
7. Volatile fields such as request timestamps must be excluded from the hash.
8. The exact set of fields included in the hash must be defined consistently in the payment service implementation.

**Related requirements:** FR-10, A-09.

---

## ID-10: LedgerEntry Movement Rules

**Status:** Resolved during implementation.

**Confirmed decision:**
The seven approved `entry_type` values represent the following ledger movements:

| `entry_type` | `balance_bucket` | `direction` | `payment_id` | Amount & Rule |
|---|---|---|---|---|
| `TopUp` | `Available` | `CREDIT` | `NULL` | One entry; wallet top-ups do not require a bill payment record. |
| `Hold` | `Available` & `Held` | `DEBIT` (Available), `CREDIT` (Held) | Required | Two paired entries created in the same database transaction; amount equals `payment.total_amount`. |
| `Release` | `Held` & `Available` | `DEBIT` (Held), `CREDIT` (Available) | Required | Two paired entries created in the same database transaction; used when a payment fails before final charge. |
| `FinalCharge` | `Held` | `DEBIT` | Required | Deducts `payment.bill_amount` from `Held`. |
| `Fee` | `Held` | `DEBIT` | Required | Separate entry deducting `payment.service_fee` from `Held`; represents the customer's service-fee deduction, not a credit to a PayLink platform wallet. |
| `Commission` | `Available` | `CREDIT` | Required | Credits the Agent's `Available` balance with 40% of `payment.service_fee` for completed agent-assisted payments only. No commission for customer self-service payments or payments that are `Failed`, `Rejected`, or `Unknown`. No Platform Wallet debit entry is required in the current scope. |
| `Refund` | Reserved | Reserved | Reserved | Reserved for a future scenario where an already completed charge is reversed. A failed payment uses `Release`, not `Refund`. |

### Zero-Fee Clarification
- When `payment.service_fee == 0.00` (e.g., promotional offers under `FR-16`), no `Fee` ledger entry is created.
- No `Commission` ledger entry is created for a zero service fee.
- Zero-amount ledger entries must never be created because `amount > 0` is mandatory.
- This is a service-layer rule, not a relaxation of the database `amount > 0` constraint.

### Refund Clarification
- **Project Brief terminology (`FR-11` / `FR-12`):** In the payment lifecycle, releasing held funds after a failed payment moves the *payment state* to `Refunded`.
- **Current `LedgerEntry` decision:** Failed payments before final charge use the `Release` ledger entry type (paired `DEBIT` from `Held` and `CREDIT` to `Available`), not `Refund`. The `Refund` ledger entry type is reserved strictly for a future reversal of an already completed charge; its bucket/direction movement is not yet defined and is intentionally excluded from `ck_ledger_entries_movement_rule` until formally specified.

**Related requirements:** FR-4, FR-5, FR-12, FR-16, FR-17, FR-27, ID-01, ID-06, A-30.

---

## ID-11: Ledger Balance Rules and Layer Responsibilities

**Status:** Resolved during implementation.

### 1. Core Ledger Rules
1. `amount` must always be strictly positive (`amount > 0`).
2. `direction` (`CREDIT` or `DEBIT`) determines whether an entry increases or decreases its `balance_bucket`.
3. Balance is calculated separately per bucket as `SUM(CREDIT) - SUM(DEBIT)`.
4. The Ledger (`ledger_entries`) remains the financial source of truth.
5. Wallet cached balances (`available_balance`, `held_balance`) are only a performance optimization.

### 2. Database vs. Service Layer Responsibilities

**Database constraints should enforce:**
- Positive amount (`amount > 0`).
- Valid `entry_type` values.
- Valid `balance_bucket` values.
- Valid `direction` values.
- Approved `(entry_type, balance_bucket, direction)` combinations.

**Service layer must enforce:**
- Paired entries for `Hold` and `Release`.
- Atomicity of paired entries within the same database transaction.
- Idempotency.
- Payment business conditions (including state eligibility).
- Commission eligibility and calculation.

**Related requirements:** FR-5, FR-10, FR-11, FR-12, FR-17, NFR-1.

---

## ID-12: PaymentStateHistory Initial Transition and Lookup Index

**Status:** Resolved during implementation.

### 1. Initial Payment History Transition
- When a `Payment` is created, its initial `payment_state_history` record must represent:
  - `from_state = NULL`
  - `to_state = 'Initiated'`
- `from_state` remains nullable (`NULL`).
- `ck_payment_state_history_from_state` continues to allow `NULL` or one of the eight approved `PaymentState` values (`ID-04`).

### 2. Composite History Lookup Index
Add a non-unique composite index on `payment_state_history`:
- Name: `ix_payment_state_history_payment_id_transitioned_at`
- Columns (in exact order):
  1. `payment_id`
  2. `transitioned_at`

**Reason:** Supports efficient retrieval of a payment's ordered state-transition history (e.g., support investigation under `FR-20`).

**Related requirements:** FR-11, FR-20, ID-04.
