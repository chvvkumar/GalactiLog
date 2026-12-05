"""Add api_keys.scope so MCP keys are a separate credential from API keys.

The MCP endpoint (/api/mcp) hands a library to an AI client, which is a
different trust decision from giving a script a /api/v1 key. A key therefore
belongs to exactly one surface: ``api`` keys authenticate /api/v1 only and
``mcp`` keys authenticate /api/mcp only, so issuing one never silently grants
the other.

Existing rows are all public-API keys, which is what the server default
backfills them to. Plain add_column with no existence guard, per the project
rule that guards need a specific stated reason.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "api_keys",
        sa.Column("scope", sa.String(10), nullable=False, server_default="api"),
    )


def downgrade() -> None:
    op.drop_column("api_keys", "scope")
