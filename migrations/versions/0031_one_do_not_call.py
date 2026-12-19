"""0031: the contact stage "do not call" and the flag are one thing

The owner could choose the stage without setting the flag, which is what the gate
reads, and could later move a flagged contact to another stage. Either one now
counts as "do not call". Leads of these people are not followed up.

Data only; there is nothing to undo on the way down.

Revision ID: 0031
Revises: 0026
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0031"
down_revision: Union[str, Sequence[str], None] = "0026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "UPDATE contacts SET do_not_call = true, stage = 'do_not_call' "
        "WHERE (stage = 'do_not_call') <> do_not_call"
    )
    op.execute(
        "UPDATE leads SET followup_state = 'stopped', next_followup_at = NULL FROM contacts "
        "WHERE contacts.id = leads.contact_id AND contacts.do_not_call AND leads.followup_state <> 'stopped'"
    )


def downgrade() -> None:
    pass
