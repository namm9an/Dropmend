from alembic import op

revision = "003"
down_revision = "002"


def upgrade():
    op.execute("""CREATE TABLE replay_states(
      run_id uuid NOT NULL, root_branch text NOT NULL DEFAULT 'root' CHECK (root_branch='root'),
      branch text NOT NULL CHECK(branch<>'root'), owner_id text NOT NULL,
      cursor_id uuid PRIMARY KEY, previous uuid NOT NULL, checkpoint text NOT NULL, request_hash text,
      UNIQUE(run_id,branch,previous),
      FOREIGN KEY(run_id,root_branch) REFERENCES branches)""")


def downgrade():
    op.execute("LOCK TABLE replay_states IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().exec_driver_sql("SELECT 1 FROM replay_states LIMIT 1").first():
        raise RuntimeError("preserve replay checkpoints before rollback")
    op.execute("DROP TABLE replay_states")
