"""Enable bill-only refund ledger credits.

Revision ID: a94c23f1d7b8
Revises: c5b461e818a7
Create Date: 2026-12-20
"""
from typing import Sequence, Union

from alembic import op

revision: str = "a94c23f1d7b8"
down_revision: Union[str, Sequence[str], None] = "c5b461e818a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("ck_ledger_entries_movement_rule", "ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_ledger_entries_movement_rule",
        "ledger_entries",
        "(entry_type = 'TopUp' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
        "(entry_type = 'Hold' AND balance_bucket = 'Available' AND direction = 'DEBIT') OR "
        "(entry_type = 'Hold' AND balance_bucket = 'Held' AND direction = 'CREDIT') OR "
        "(entry_type = 'Release' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
        "(entry_type = 'Release' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
        "(entry_type = 'FinalCharge' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
        "(entry_type = 'Fee' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
        "(entry_type = 'Commission' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
        "(entry_type = 'Refund' AND balance_bucket = 'Available' AND direction = 'CREDIT')",
    )

    op.drop_constraint("ck_ledger_entries_payment_id", "ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_ledger_entries_payment_id",
        "ledger_entries",
        "(entry_type = 'TopUp' AND payment_id IS NULL) OR "
        "(entry_type IN ('Hold', 'Release', 'FinalCharge', 'Fee', 'Commission', 'Refund') "
        "AND payment_id IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_ledger_entries_payment_id", "ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_ledger_entries_payment_id",
        "ledger_entries",
        "(entry_type = 'TopUp' AND payment_id IS NULL) OR "
        "(entry_type IN ('Hold', 'Release', 'FinalCharge', 'Fee', 'Commission') "
        "AND payment_id IS NOT NULL)",
    )

    op.drop_constraint("ck_ledger_entries_movement_rule", "ledger_entries", type_="check")
    op.create_check_constraint(
        "ck_ledger_entries_movement_rule",
        "ledger_entries",
        "(entry_type = 'TopUp' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
        "(entry_type = 'Hold' AND balance_bucket = 'Available' AND direction = 'DEBIT') OR "
        "(entry_type = 'Hold' AND balance_bucket = 'Held' AND direction = 'CREDIT') OR "
        "(entry_type = 'Release' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
        "(entry_type = 'Release' AND balance_bucket = 'Available' AND direction = 'CREDIT') OR "
        "(entry_type = 'FinalCharge' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
        "(entry_type = 'Fee' AND balance_bucket = 'Held' AND direction = 'DEBIT') OR "
        "(entry_type = 'Commission' AND balance_bucket = 'Available' AND direction = 'CREDIT')",
    )
