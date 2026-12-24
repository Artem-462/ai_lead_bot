import sqlalchemy as sa

from alembic import context, op

revision = "0003_daily_usage_and_indexes"
down_revision = "0002_fsm_states"
branch_labels = None
depends_on = None


def upgrade() -> None:
    offline = context.is_offline_mode()
    inspector = None if offline else sa.inspect(op.get_bind())
    tables = set() if inspector is None else set(inspector.get_table_names())

    if "daily_usage" not in tables:
        op.create_table(
            "daily_usage",
            sa.Column("user_id", sa.BigInteger(), primary_key=True, autoincrement=False, nullable=False),
            sa.Column("day_utc", sa.String(), primary_key=True, nullable=False),
            sa.Column("count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
        if not offline and "history" in tables:
            op.get_bind().execute(
                sa.text(
                    """
                    INSERT OR IGNORE INTO daily_usage (user_id, day_utc, count)
                    SELECT user_id, substr(timestamp, 1, 10), COUNT(*)
                    FROM history
                    WHERE role = 'user' AND timestamp IS NOT NULL
                    GROUP BY user_id, substr(timestamp, 1, 10)
                    """
                )
            )

    history_indexes = (
        set() if inspector is None else {idx["name"] for idx in inspector.get_indexes("history")}
    )
    if "ix_history_user_role_ts" not in history_indexes:
        op.create_index("ix_history_user_role_ts", "history", ["user_id", "role", "timestamp"])

    fsm_indexes = (
        set() if inspector is None else {idx["name"] for idx in inspector.get_indexes("fsm_states")}
    )
    if "ix_fsm_states_updated_at" not in fsm_indexes:
        op.create_index("ix_fsm_states_updated_at", "fsm_states", ["updated_at"])


def downgrade() -> None:
    op.drop_index("ix_fsm_states_updated_at", table_name="fsm_states")
    op.drop_index("ix_history_user_role_ts", table_name="history")
    op.drop_table("daily_usage")
