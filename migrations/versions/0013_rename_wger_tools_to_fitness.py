"""Rename the wger_* tools to fitness_* in stored client grants and tier overrides."""

from alembic import op

revision = "0013_wger_to_fitness"
down_revision = "0012_drop_upload_tickets"
branch_labels = None
depends_on = None


def _rewrite_grants(old: str, new: str) -> None:
    # Rewrites only elements that start with the old prefix; other tools are kept as they are.
    op.execute(
        f"""
        UPDATE client_grants
        SET tools = (
            SELECT COALESCE(jsonb_agg(DISTINCT renamed ORDER BY renamed), '[]'::jsonb)
            FROM (
                SELECT CASE
                    WHEN left(t, {len(old)}) = '{old}' THEN '{new}' || substr(t, {len(old) + 1})
                    ELSE t
                END AS renamed
                FROM jsonb_array_elements_text(tools) AS t
            ) names
        )
        WHERE EXISTS (
            SELECT 1 FROM jsonb_array_elements_text(tools) AS t WHERE left(t, {len(old)}) = '{old}'
        )
        """
    )


def _rewrite_settings(old: str, new: str) -> None:
    # A user could already hold an override under the new name; keep that one.
    op.execute(
        f"""
        DELETE FROM user_tool_settings s
        WHERE left(s.tool_name, {len(old)}) = '{old}'
          AND EXISTS (
              SELECT 1 FROM user_tool_settings n
              WHERE n.user_id = s.user_id
                AND n.tool_name = '{new}' || substr(s.tool_name, {len(old) + 1})
          )
        """
    )
    op.execute(
        f"""
        UPDATE user_tool_settings
        SET tool_name = '{new}' || substr(tool_name, {len(old) + 1})
        WHERE left(tool_name, {len(old)}) = '{old}'
        """
    )


def upgrade():
    _rewrite_grants("wger_", "fitness_")
    _rewrite_settings("wger_", "fitness_")


def downgrade():
    # Tools added after this revision (fitness_get_coaching_context, ...) have no wger_ twin;
    # they are renamed too, which leaves a grant naming a tool that no longer exists.
    _rewrite_grants("fitness_", "wger_")
    _rewrite_settings("fitness_", "wger_")
