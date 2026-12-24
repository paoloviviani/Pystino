"""Text to speech: a price per million characters.

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-23

Additive, one nullable column. ``model_prices.per_mchar`` is what most speech
providers charge by. Nullable, like ``per_minute``, because a zero would read as
"characters are free" rather than "this model is not priced by the character".
No usage column: the charge is in ``cost``, and nothing reports characters.

The downgrade refuses while there are speech models or Kokoro providers: 0.47.0
cannot read a model of kind ``speech`` (its model list answers 500) and has no
``kokoro`` provider type. They are the operator's to delete, not a migration's.
Speech requests left unfinished are filed as transcriptions, so that 0.47.0 can close them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("model_prices", schema=None) as batch_op:
        batch_op.add_column(sa.Column("per_mchar", sa.Numeric(24, 12), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    speech = bind.scalar(sa.text("SELECT count(*) FROM models WHERE kind = 'speech'"))
    kokoro = bind.scalar(sa.text("SELECT count(*) FROM providers WHERE plugin = 'kokoro'"))
    if speech or kokoro:
        raise RuntimeError(
            f"Cannot go back with {speech} speech model(s) and {kokoro} Kokoro provider(s): "
            "delete them in the console first (users' own ones are deleted by their owners), "
            "then run the downgrade again. Nothing was changed."
        )
    # A speech request cut off with the gateway: the older release's clean-up of abandoned requests
    # cannot read its surface and would fail as a whole. Under the nearest surface it closes the row.
    op.execute(
        "UPDATE usage_records SET api_surface = 'transcription' "
        "WHERE api_surface = 'speech' AND status = 'in_progress'"
    )
    with op.batch_alter_table("model_prices", schema=None) as batch_op:
        batch_op.drop_column("per_mchar")
