# PayLink Backend

PayLink is a modular backend for digital bill payments and wallet operations. It supports customer authentication, wallet management, biller integrations, payment processing, notifications, refunds, and financial reconciliation.

## Technology Stack

- Python
- FastAPI
- PostgreSQL
- SQLAlchemy 2
- Alembic
- Pydantic Settings
- Pytest

## Main Features

### Users and Authentication
- JWT authentication.
- Role-based access control.
- Customer, Agent, Admin, and Support roles.

### Wallet and Ledger
- Available and Held balances.
- Ledger-based financial operations.
- Atomic fund holds, releases, and settlements.
- Duplicate-operation protection.

### Payments and Billers
- Biller and service catalog management.
- Idempotent payment creation.
- Payment state history and daily limits.
- Service fees and agent commissions.
- Velocity-based temporary account blocking.
- Unknown payment resolution and retry scheduling.

### Biller Integrations
- **ElectroCo:** REST/JSON API v2, piaster conversion, and HMAC request signing.
- **AquaCo:** SOAP-style XML integration with response delay and error handling.
- **TopUpNet:** Asynchronous REST integration with authenticated callbacks.

### Notifications
- SMS and Push notification provider interfaces.
- Payment outcome notifications.
- Delivery status and retry handling.

The included notification providers are mocks. Real SMS and Push delivery requires external provider implementations and credentials.

### Refunds and Reconciliation
- Refund request and approval workflow.
- Bill-principal refund handling.
- Manual resolution of Unknown payments.
- CSV settlement reconciliation and discrepancy logging.

### Audit and Configuration
- Audit logs for important operations.
- Database-backed system configuration.
- Configurable promotions and business rules.

## Project Structure

```text
PayLink/
├── alembic/
│   └── versions/
├── app/
│   ├── core/
│   ├── integrations/
│   └── modules/
│       ├── audit_logs/
│       ├── billers/
│       ├── notifications/
│       ├── payments/
│       ├── system_configs/
│       ├── users/
│       └── wallets/
├── docs/
├── tests/
├── .env.example
├── alembic.ini
├── requirements.txt
└── README.md
```

## Requirements

- Python 3.11 or later.
- PostgreSQL 16 or compatible version.
- pip.
- Git.

## Installation

Clone the repository:

```bash
git clone <repository-url>
cd PayLink
```

Create a virtual environment:

```bash
python -m venv .venv
```

Activate it.

Linux / macOS:

```bash
source .venv/bin/activate
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
```

Install dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## Environment Configuration

Create your local environment file:

```bash
cp .env.example .env
```

Configure the database connection in `.env`:

```env
DATABASE_URL=postgresql+psycopg://paylink_user:YOUR_PASSWORD@localhost:5432/paylink_db
```

Generate a secure JWT secret:

```bash
openssl rand -hex 32
```

Add the generated value to `.env`:

```env
JWT_SECRET_KEY=YOUR_GENERATED_SECRET
JWT_ALGORITHM=HS256
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=30
```

The JWT secret must contain at least 32 characters.

Never commit `.env` or real credentials to Git.

## Database Setup

Start PostgreSQL using Docker if it is not already running:

```bash
docker run --name paylink-postgres \
  -e POSTGRES_DB=paylink_db \
  -e POSTGRES_USER=paylink_user \
  -e POSTGRES_PASSWORD=YOUR_LOCAL_PASSWORD \
  -p 5432:5432 \
  -d postgres:16
```

Check database availability:

```bash
docker exec paylink-postgres pg_isready -U paylink_user -d paylink_db
```

Apply database migrations:

```bash
alembic upgrade head
```

Check the current migration revision:

```bash
alembic current
```

Always verify the target database before applying migrations.

## Running the API

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

API documentation:

- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`
- Health check: `http://localhost:8000/health`

## Biller Configuration

Optional integration settings:

```env
PAYLINK_BILLER_ADAPTER_MODE=unknown

PAYLINK_ELECTROCO_BASE_URL=http://localhost:8101
PAYLINK_ELECTROCO_API_SECRET=CHANGE_ME

PAYLINK_AQUACO_BASE_URL=http://localhost:8102
PAYLINK_AQUACO_RESPONSE_DELAY_SECONDS=2.5

PAYLINK_TOPUPNET_BASE_URL=http://localhost:8103
PAYLINK_TOPUPNET_CALLBACK_SECRET=CHANGE_ME
```

Configure the appropriate biller endpoints and credentials before enabling external integrations.

The safe default adapter returns Unknown when no biller integration is configured. Unknown payments keep their funds held until a conclusive result is received or reconciliation resolves the payment.

TopUpNet callbacks require the `X-TopUpNet-Signature` header using HMAC-SHA256 of the exact raw request body.

## Running Tests

Run the complete test suite:

```bash
python -m pytest -q
```

Run payment tests:

```bash
python -m pytest -q tests/modules/payments
```

Run notification tests:

```bash
python -m pytest -q tests/modules/notifications
```

### PostgreSQL Integration Tests

Integration tests require a dedicated PostgreSQL database whose name ends with `_test`.

Configure:

```bash
export TEST_DATABASE_URL="postgresql+psycopg://paylink_user:YOUR_PASSWORD@localhost:5432/paylink_integration_test"
```

Apply migrations to the test database:

```bash
DATABASE_URL="$TEST_DATABASE_URL" alembic upgrade head
```

Run integration tests:

```bash
python -m pytest -q -m integration
```

Never use the development database `paylink_db` as the test database.

## Documentation

Additional documentation is available in `docs/`:

- Requirements.
- Class diagram.
- Entity relationship diagram.
- Implementation decisions.

## Development Notes

- Financial amounts use Decimal.
- The ledger is the source of truth for wallet balances.
- Payment state transitions are recorded in payment history.
- Unknown payments retain their held funds.
- Notification failures must not reverse financial transactions.
- Biller integrations use separate adapter interfaces.

## Production Readiness

The project includes mock notification providers and configurable biller adapters. Production deployment requires validating real external providers, credentials, callback security, background processing, monitoring, and operational recovery procedures.