from sqlalchemy import ForeignKeyConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.base import Base
from app.modules.audit_logs.models import AuditLog
from app.modules.billers.models import Biller, BillerService
from app.modules.notifications.models import Notification
from app.modules.payments.models import Payment, PaymentStateHistory, RefundRequest
from app.modules.system_configs.models import SystemConfig
from app.modules.users.models import User, UserDevice
from app.modules.wallets.models import LedgerEntry, Wallet

EXPECTED_MODELS = (
    User,
    UserDevice,
    Wallet,
    LedgerEntry,
    Biller,
    BillerService,
    Payment,
    PaymentStateHistory,
    RefundRequest,
    Notification,
    AuditLog,
    SystemConfig,
)

EXPECTED_TABLES = {
    "users",
    "user_devices",
    "wallets",
    "ledger_entries",
    "billers",
    "biller_services",
    "payments",
    "payment_state_history",
    "refund_requests",
    "notifications",
    "audit_logs",
    "system_configs",
}


def test_all_expected_tables_registered_without_extras_or_duplicates() -> None:
    model_table_names = [model.__tablename__ for model in EXPECTED_MODELS]
    assert len(model_table_names) == len(set(model_table_names)) == 12
    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES


def test_all_registered_tables_have_primary_keys() -> None:
    for table_name in EXPECTED_TABLES:
        table = Base.metadata.tables[table_name]
        assert len(table.primary_key.columns) >= 1, f"{table_name} missing primary key"


def test_all_foreign_keys_reference_existing_tables_and_columns() -> None:
    fk_count = 0
    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            if not isinstance(constraint, ForeignKeyConstraint):
                continue
            for element in constraint.elements:
                fk_count += 1
                target_table_name = element.column.table.name
                target_col_name = element.column.name
                assert target_table_name in Base.metadata.tables
                assert target_col_name in Base.metadata.tables[target_table_name].c
    assert fk_count > 0


def test_all_tables_and_indexes_compile_with_postgresql_dialect() -> None:
    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        ddl = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in ddl
        for index in table.indexes:
            index_ddl = str(CreateIndex(index).compile(dialect=dialect))
            assert f"CREATE {'UNIQUE ' if index.unique else ''}INDEX {index.name}" in index_ddl


def test_sorted_tables_respect_foreign_key_dependencies() -> None:
    order = [table.name for table in Base.metadata.sorted_tables]
    assert set(order) == EXPECTED_TABLES
    assert order.index("users") < order.index("wallets")
    assert order.index("billers") < order.index("biller_services")
    assert order.index("users") < order.index("payments")
    assert order.index("biller_services") < order.index("payments")
    assert order.index("wallets") < order.index("ledger_entries")
    assert order.index("payments") < order.index("ledger_entries")
    assert order.index("payments") < order.index("payment_state_history")
    assert order.index("payments") < order.index("refund_requests")
    assert order.index("users") < order.index("refund_requests")
    assert order.index("users") < order.index("notifications")
    assert order.index("payments") < order.index("notifications")
    assert order.index("users") < order.index("audit_logs")
    assert order.index("users") < order.index("system_configs")
    assert order.index("users") < order.index("user_devices")
