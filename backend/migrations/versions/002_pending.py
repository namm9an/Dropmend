from alembic import op

revision = "002"
down_revision = "001"


def upgrade():
    op.execute("ALTER TABLE events RENAME COLUMN fleet TO snapshot")
    op.execute("CREATE INDEX pending_events ON events(run_id,branch,pos) WHERE pending")


def downgrade():
    op.execute("DROP INDEX pending_events")
    op.execute("ALTER TABLE events RENAME COLUMN snapshot TO fleet")
