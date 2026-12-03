"""Add the box of each control (2026-12-03)

The scan saves where each control was in the photo, so the press can re-find it (`refind`, FR-09) and the
watch can tell the enclave where to look (`recognize` with purpose watch, FR-04). Null for controls saved
before this, until the next scan sees them.

Revision ID: d7a3c1e9f402
Revises: c5e81b3f9d27
Create Date: 2026-12-03 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d7a3c1e9f402"
down_revision: Union[str, Sequence[str], None] = "c5e81b3f9d27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("controls", sa.Column("box", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("controls") as batch:
        batch.drop_column("box")
