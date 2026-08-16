"""VAD trace: wall-clock anchor for frame 0

Transcript lines and engine events carry epoch timestamps; VAD frames carry
milliseconds since the first audio frame. Without recording when frame 0
happened, the debugger can only guess the offset between the two - and the
overlay exists precisely to answer whether STT heard what VAD saw at the same
instant, which a guess cannot support.

Revision ID: d8b1c05e7742
Revises: c7a4f2e91b30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d8b1c05e7742"
down_revision: Union[str, Sequence[str], None] = "c7a4f2e91b30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "vad_sessions",
        sa.Column("started_epoch", sa.Float(), nullable=True, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("vad_sessions", "started_epoch")
