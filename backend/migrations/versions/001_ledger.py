from alembic import op

revision = "001"
down_revision = None


def upgrade():
    op.execute("""CREATE TABLE branches (
        run_id uuid, branch text, owner_id text NOT NULL, scenario text NOT NULL,
        high_water bigint NOT NULL DEFAULT 0, PRIMARY KEY(run_id,branch))""")
    op.execute("""CREATE TABLE events (
        run_id uuid, branch text, pos bigint CHECK(pos>=0), cursor_id uuid NOT NULL UNIQUE,
        source text NOT NULL, aggregate_id text NOT NULL, seq bigint NOT NULL,
        event_id text NOT NULL, digest text NOT NULL, body jsonb NOT NULL, fleet jsonb NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), pending boolean NOT NULL,
        PRIMARY KEY(run_id,branch,pos),
        UNIQUE(run_id,branch,source,event_id),
        UNIQUE(run_id,branch,source,aggregate_id,seq),
        FOREIGN KEY(run_id,branch) REFERENCES branches)""")
    op.execute("CREATE VIEW journal AS SELECT * FROM events")
    op.execute("""CREATE TABLE quarantine (
        run_id uuid, branch text, body jsonb NOT NULL, recorded_at timestamptz DEFAULT clock_timestamp(),
        FOREIGN KEY(run_id,branch) REFERENCES branches)""")
    op.execute("""CREATE TABLE gaps (
        run_id uuid, branch text, source text, aggregate_id text, PRIMARY KEY(run_id,branch,source,aggregate_id),
        FOREIGN KEY(run_id,branch) REFERENCES branches)""")


def downgrade():
    raise RuntimeError("restore from backup instead of dropping the ledger")
