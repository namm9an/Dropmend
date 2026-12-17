from alembic import op

revision = "004"
down_revision = "003"


def upgrade():
    op.execute("""CREATE TABLE recovery(
        run_id uuid, branch text, document jsonb NOT NULL,
        PRIMARY KEY(run_id,branch), FOREIGN KEY(run_id,branch) REFERENCES branches)""")
    op.execute("""CREATE TABLE recovery_requests(
        run_id uuid, branch text, actor text, request_key text, digest text NOT NULL,
        result jsonb NOT NULL, PRIMARY KEY(run_id,branch,actor,request_key),
        FOREIGN KEY(run_id,branch) REFERENCES branches)""")
    op.execute("""CREATE TABLE sandbox_receipts(
        run_id uuid, branch text, effect_id uuid, receipt uuid NOT NULL,
        PRIMARY KEY(run_id,branch,effect_id), FOREIGN KEY(run_id,branch) REFERENCES branches)""")


def downgrade():
    op.execute(
        "LOCK TABLE recovery,recovery_requests,sandbox_receipts IN ACCESS EXCLUSIVE MODE"
    )
    if (
        op.get_bind()
        .exec_driver_sql("""SELECT 1 FROM recovery UNION ALL
            SELECT 1 FROM recovery_requests UNION ALL
            SELECT 1 FROM sandbox_receipts LIMIT 1""")
        .first()
    ):
        raise RuntimeError("preserve recovery evidence before rollback")
    op.execute("DROP TABLE sandbox_receipts,recovery_requests,recovery")
