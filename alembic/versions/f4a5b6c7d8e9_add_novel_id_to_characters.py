"""add novel_id to characters and fix unique constraint

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-06-14 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4a5b6c7d8e9"
down_revision: str | None = "e3f4a5b6c7d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Add novel_id FK column to characters.
    op.add_column(
        "characters",
        sa.Column("novel_id", sa.UUID(), nullable=True),
    )
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        # Add FK constraint separately (needed for PostgreSQL).
        conn.execute(
            sa.text(
                "ALTER TABLE characters "
                "ADD CONSTRAINT fk_characters_novel_id "
                "FOREIGN KEY (novel_id) REFERENCES novels(id) ON DELETE SET NULL"
            )
        )
        # Drop old single-column unique constraint.
        conn.execute(sa.text("ALTER TABLE characters DROP CONSTRAINT IF EXISTS uix_canonical_name"))
        # Add composite unique constraint (canonical_name, novel_id).
        conn.execute(
            sa.text(
                "ALTER TABLE characters "
                "ADD CONSTRAINT uix_canonical_name_novel "
                "UNIQUE (canonical_name, novel_id)"
            )
        )
    else:
        # SQLite: recreate the table is complex; just drop and re-add the unique index.
        op.drop_constraint("uix_canonical_name", "characters", type_="unique")
        op.create_unique_constraint(
            "uix_canonical_name_novel", "characters", ["canonical_name", "novel_id"]
        )


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        conn.execute(
            sa.text("ALTER TABLE characters DROP CONSTRAINT IF EXISTS uix_canonical_name_novel")
        )
        conn.execute(
            sa.text(
                "ALTER TABLE characters ADD CONSTRAINT uix_canonical_name UNIQUE (canonical_name)"
            )
        )
        conn.execute(
            sa.text("ALTER TABLE characters DROP CONSTRAINT IF EXISTS fk_characters_novel_id")
        )
    op.drop_column("characters", "novel_id")
