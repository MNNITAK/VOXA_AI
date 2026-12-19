"""0020: phone numbers stored in the carrier's form become E.164

Until now an inbound caller was stored as the carrier wrote them, ``09876543210``,
beside ``+919876543210`` from everywhere else. That made two contacts of one
person, and an opt-out of one did not stop calls to the other.

Data only. A contact whose other form exists as well is merged into it: calls and
whatever else points at it move over, "do not call" of either one wins, the E.164
contact keeps its own details and takes what it lacks. Both may have a lead since
0017, and those are merged in the same way. ``compliance_audit`` is a
record of what happened and stays as written.

There is nothing to undo on the way down.

Revision ID: 0020
Revises: 0019
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: Union[str, Sequence[str], None] = "0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: As in core/utils/phone.py when this was written.
_INDIAN = r"^\+?0?(91)?0?[1-9][0-9]{9}$"
_FOREIGN = r"^\+(?!91)[1-9][0-9]{6,14}$"
_TABLES = {
    "contacts": "phone_number", "calls": "phone_number", "campaign_contacts": "phone_number",
    "consent_records": "phone", "dnc_entries": "phone", "platform_dnc": "phone",
}


def _clean(column: str) -> str:
    return rf"regexp_replace(regexp_replace({column}, '[\s().-]', '', 'g'), '^00', '+')"


def _new(column: str) -> str:
    return f"'+91' || right({_clean(column)}, 10)"


def _old(column: str) -> str:
    """The row is in another form of an Indian number."""
    return (
        f"({_clean(column)} ~ '{_INDIAN}' AND {_clean(column)} !~ '{_FOREIGN}' "
        f"AND {column} <> {_new(column)})"
    )


def upgrade() -> None:
    _merge_contacts()
    for table, column in _TABLES.items():
        if table == "dnc_entries":
            _run(
                f"DELETE FROM dnc_entries d WHERE {_old('d.phone')} AND EXISTS (SELECT 1 FROM dnc_entries o "
                f"WHERE o.workspace_id = d.workspace_id AND o.id <> d.id AND (o.phone = {_new('d.phone')} "
                f"OR ({_old('o.phone')} AND {_new('o.phone')} = {_new('d.phone')} AND o.id < d.id)))"
            )
        elif table == "platform_dnc":
            # One that is in force beats one that was cleared.
            _run(
                f"UPDATE platform_dnc k SET cleared_at = NULL, cleared_reason = NULL WHERE EXISTS "
                f"(SELECT 1 FROM platform_dnc d WHERE {_old('d.phone')} AND d.cleared_at IS NULL "
                f"AND {_new('d.phone')} = CASE WHEN {_old('k.phone')} THEN {_new('k.phone')} ELSE k.phone END)"
            )
            _run(
                f"DELETE FROM platform_dnc d WHERE {_old('d.phone')} AND EXISTS (SELECT 1 FROM platform_dnc o "
                f"WHERE o.phone <> d.phone AND (o.phone = {_new('d.phone')} OR ({_old('o.phone')} "
                f"AND {_new('o.phone')} = {_new('d.phone')} AND o.phone < d.phone)))"
            )
        _run(f"UPDATE {table} SET {column} = {_new(column)} WHERE {_old(column)}")
    # 0017 makes no lead of the owner's own phone, but did not know its other form.
    _run(
        "DELETE FROM leads l USING contacts c, user_phones u WHERE l.source = 'migration' AND c.id = l.contact_id "
        "AND u.workspace_id = l.workspace_id AND u.e164 = c.phone_number AND u.verified_at IS NOT NULL"
    )


def downgrade() -> None:
    pass


def _merge_contacts() -> None:
    _run(
        f"""
        CREATE TEMPORARY TABLE contact_merge ON COMMIT DROP AS
        WITH forms AS (
            SELECT id, workspace_id, created_at, {_old('phone_number')} AS old,
                   CASE WHEN {_old('phone_number')} THEN {_new('phone_number')} ELSE phone_number END AS number
            FROM contacts
        ), ranked AS (
            SELECT id, first_value(id) OVER (
                PARTITION BY workspace_id, number ORDER BY old, created_at, id) AS keep
            FROM forms
        )
        SELECT id, keep FROM ranked WHERE id <> keep
        """
    )
    _merge_leads()
    # Every table that points at a contact, those of later migrations too.
    referring = op.get_bind().execute(
        sa.text(
            "SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables t "
            "USING (table_schema, table_name) WHERE c.table_schema = current_schema() "
            "AND c.column_name = 'contact_id' AND t.table_type = 'BASE TABLE' ORDER BY 1"
        )
    ).scalars().all()
    for table in referring:
        _run(f'UPDATE "{table}" r SET contact_id = m.keep FROM contact_merge m WHERE r.contact_id = m.id')
    _run(
        """
        UPDATE contacts k SET
            do_not_call = k.do_not_call OR s.do_not_call,
            name = coalesce(nullif(k.name, ''), s.name),
            email = coalesce(nullif(k.email, ''), s.email),
            company = coalesce(nullif(k.company, ''), s.company),
            timezone = coalesce(k.timezone, s.timezone),
            language = coalesce(k.language, s.language),
            fields = CASE WHEN jsonb_typeof(k.fields::jsonb) = 'object'
                          THEN (s.fields || k.fields::jsonb)::json ELSE k.fields END,
            stage = CASE WHEN k.stage = 'new' THEN coalesce(s.stage, k.stage) ELSE k.stage END,
            notes = concat_ws(E'\\n', nullif(k.notes, ''), s.notes),
            next_action = CASE WHEN k.next_action = '' THEN coalesce(s.next_action, '') ELSE k.next_action END,
            next_action_at = coalesce(k.next_action_at, s.next_action_at),
            first_seen_at = least(k.first_seen_at, s.first_seen_at),
            last_call_id = CASE WHEN k.last_contacted_at IS NULL OR s.last_contacted_at > k.last_contacted_at
                                THEN coalesce(s.last_call_id, k.last_call_id) ELSE k.last_call_id END,
            last_contacted_at = greatest(k.last_contacted_at, s.last_contacted_at),
            call_count = k.call_count + s.call_count,
            updated_at = now()
        FROM (
            SELECT m.keep, bool_or(c.do_not_call) AS do_not_call, max(nullif(c.name, '')) AS name,
                   max(nullif(c.email, '')) AS email, max(nullif(c.company, '')) AS company,
                   max(c.timezone) AS timezone, max(c.language) AS language,
                   coalesce((SELECT jsonb_object_agg(e.key, e.value) FROM contact_merge n
                             JOIN contacts d ON d.id = n.id
                             CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(d.fields::jsonb) = 'object'
                                                           THEN d.fields::jsonb ELSE '{}' END) e
                             WHERE n.keep = m.keep), '{}') AS fields,
                   max(c.stage) FILTER (WHERE c.stage <> 'new') AS stage,
                   string_agg(nullif(c.notes, ''), E'\\n' ORDER BY c.created_at) AS notes,
                   max(nullif(c.next_action, '')) AS next_action, min(c.next_action_at) AS next_action_at,
                   min(c.first_seen_at) AS first_seen_at, max(c.last_contacted_at) AS last_contacted_at,
                   (array_agg(c.last_call_id ORDER BY c.last_contacted_at DESC NULLS LAST))[1] AS last_call_id,
                   sum(c.call_count) AS call_count
            FROM contact_merge m JOIN contacts c ON c.id = m.id GROUP BY m.keep
        ) s
        WHERE k.id = s.keep
        """
    )
    _run("DELETE FROM contacts WHERE id IN (SELECT id FROM contact_merge)")


def _merge_leads() -> None:
    """A contact has one lead, and one more from self-demos (``uq_lead_contact``)."""
    _run(
        """
        CREATE TEMPORARY TABLE lead_merge ON COMMIT DROP AS
        WITH ranked AS (
            SELECT l.id, first_value(l.id) OVER (
                PARTITION BY l.workspace_id, coalesce(m.keep, l.contact_id), l.is_demo
                ORDER BY m.id IS NOT NULL, l.created_at, l.id) AS keep
            FROM leads l LEFT JOIN contact_merge m ON m.id = l.contact_id
        )
        SELECT id, keep FROM ranked WHERE id <> keep
        """
    )
    _run(
        """
        UPDATE leads k SET
            stage = CASE WHEN k.stage IN ('new', 'contacted') THEN coalesce(s.stage, k.stage) ELSE k.stage END,
            closed_at = CASE WHEN k.stage IN ('new', 'contacted') THEN s.closed_at ELSE k.closed_at END,
            notes = concat_ws(E'\\n', nullif(k.notes, ''), s.notes),
            agent_id = CASE WHEN s.newer THEN coalesce(s.agent_id, k.agent_id) ELSE k.agent_id END,
            last_call_id = CASE WHEN s.newer THEN coalesce(s.last_call_id, k.last_call_id) ELSE k.last_call_id END,
            last_interaction_at = greatest(k.last_interaction_at, s.last_interaction_at),
            interactions = k.interactions + s.interactions,
            auto_recalls_total = k.auto_recalls_total + s.auto_recalls_total,
            -- The stricter one.
            followup_state = CASE WHEN 'stopped' IN (k.followup_state, s.strictest) THEN 'stopped'
                                  WHEN 'paused' IN (k.followup_state, s.strictest) THEN 'paused'
                                  WHEN 'parked' IN (k.followup_state, s.strictest) THEN 'parked'
                                  ELSE k.followup_state END,
            updated_at = now()
        FROM (
            SELECT m.keep,
                   (array_agg(l.stage ORDER BY array_position(
                       ARRAY['lost', 'won', 'booked', 'qualified', 'contacted', 'new'], l.stage::text)))[1] AS stage,
                   max(l.closed_at) AS closed_at,
                   string_agg(nullif(l.notes, ''), E'\\n' ORDER BY l.created_at) AS notes,
                   (array_agg(l.agent_id ORDER BY l.last_interaction_at DESC NULLS LAST))[1] AS agent_id,
                   (array_agg(l.last_call_id ORDER BY l.last_interaction_at DESC NULLS LAST))[1] AS last_call_id,
                   max(l.last_interaction_at) AS last_interaction_at,
                   sum(l.interactions) AS interactions, sum(l.auto_recalls_total) AS auto_recalls_total,
                   (array_agg(l.followup_state ORDER BY array_position(
                       ARRAY['stopped', 'paused', 'parked', 'active'], l.followup_state::text)))[1] AS strictest,
                   coalesce(max(l.last_interaction_at) > max(o.last_interaction_at),
                            max(o.last_interaction_at) IS NULL) AS newer
            FROM lead_merge m JOIN leads l ON l.id = m.id JOIN leads o ON o.id = m.keep GROUP BY m.keep
        ) s
        WHERE k.id = s.keep
        """
    )
    _run("UPDATE call_briefs r SET lead_id = m.keep FROM lead_merge m WHERE r.lead_id = m.id")
    _run("UPDATE lead_score_history r SET lead_id = m.keep FROM lead_merge m WHERE r.lead_id = m.id")
    # Nothing follows leads up yet, so followup_runs is empty.
    _run("DELETE FROM leads WHERE id IN (SELECT id FROM lead_merge)")


def _run(sql: str) -> None:
    op.get_bind().exec_driver_sql(sql)
