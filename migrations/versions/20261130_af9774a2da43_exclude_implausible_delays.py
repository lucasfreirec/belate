"""exclude implausible delays from the statistics

Revision ID: af9774a2da43
Revises: 90a2668640ea
Create Date: 2026-11-30 10:00:00

Data only: recompute the derived fields of the departures already closed, so that those
with an impossible delay (more than 10 minutes early or 3 hours late, see
app.analytics.derive) are no longer counted as reliable. Rows are kept.
"""

from collections.abc import Sequence

from alembic import op

from app.analytics.derive import DERIVE_SQL

# revision identifiers, used by Alembic.
revision: str = "af9774a2da43"
down_revision: str | Sequence[str] | None = "90a2668640ea"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(DERIVE_SQL)


def downgrade() -> None:
    """Downgrade schema."""
    # Nothing to undo: the schema is unchanged, and the previous version reads these rows
    # as they are.
