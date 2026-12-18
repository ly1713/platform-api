"""Transactional knowledge change markers, one row per live asset."""

from alembic import op
import sqlalchemy as sa

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None

# Stable foreign keys and both sides of reassignment. Mark within the writer's
# transaction, without relying on timestamps or commit order across writers.
TABLES = {
    "media_asset": "id",
    "content_item": "id",
    "content_metric_snapshot": "content_id",
    "transcript": "asset_id",
    "analysis_result": "asset_id",
    "video_understanding": "asset_id",
    "viral_breakdown": "asset_id",
}


def _mark(table, column, row, pg):
    field = (
        "content_id" if table in ("content_item", "content_metric_snapshot") else "id"
    )
    stamp = "gen_random_uuid()::text" if pg else "lower(hex(randomblob(16)))"
    return f"""INSERT INTO knowledge_change(asset_id, stamp)
        SELECT id, {stamp} FROM media_asset WHERE {field} = {row}.{column}
        ON CONFLICT(asset_id) DO UPDATE SET stamp=excluded.stamp;"""


def upgrade():
    op.create_table(
        "knowledge_change",
        sa.Column(
            "asset_id",
            sa.Integer(),
            sa.ForeignKey("media_asset.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("stamp", sa.String(36), nullable=False),
    )
    op.add_column("knowledge_entry", sa.Column("stamp", sa.String(36)))
    op.add_column("knowledge_entry", sa.Column("error_code", sa.String(48)))
    pg = op.get_bind().dialect.name == "postgresql"
    for table, column in TABLES.items():
        name = f"kb_touch_{table}"
        new = _mark(table, column, "NEW", pg)
        old = _mark(table, column, "OLD", pg)
        if pg:
            op.execute(f"""CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                IF TG_OP = 'DELETE' THEN {old}
                ELSE
                    IF TG_OP = 'UPDATE' AND OLD.{column} IS DISTINCT FROM NEW.{column} THEN {old} END IF;
                    {new}
                END IF;
                RETURN NULL;
                END; $$""")
            op.execute(
                f"CREATE TRIGGER {name} AFTER INSERT OR UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"
            )
        else:
            for action, stmt in (("insert", new), ("update", new), ("delete", old)):
                op.execute(
                    f"CREATE TRIGGER {name}_{action} AFTER {action} ON {table} BEGIN {stmt} END"
                )
            op.execute(
                f"CREATE TRIGGER {name}_move AFTER UPDATE ON {table} WHEN OLD.{column} IS NOT NEW.{column} BEGIN {old} END"
            )
    op.execute(
        "INSERT INTO knowledge_change(asset_id,stamp) SELECT id,'initial' FROM media_asset WHERE true ON CONFLICT(asset_id) DO NOTHING"
    )


def downgrade():
    for table in TABLES:
        name = f"kb_touch_{table}"
        if op.get_bind().dialect.name == "postgresql":
            op.execute(f"DROP TRIGGER {name} ON {table}")
            op.execute(f"DROP FUNCTION {name}()")
        else:
            for action in ("insert", "update", "delete", "move"):
                op.execute(f"DROP TRIGGER {name}_{action}")
    op.drop_column("knowledge_entry", "error_code")
    op.drop_column("knowledge_entry", "stamp")
    op.drop_table("knowledge_change")
