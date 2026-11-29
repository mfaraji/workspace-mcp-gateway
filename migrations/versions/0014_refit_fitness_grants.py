"""Re-apply the wger_* -> fitness_* grant rename for rows that went back to the old names.

0013 renamed stored client grants and tier overrides. Its own test used to run the 0013
``downgrade()`` against the shared development database and commit, which renamed every real
grant back to ``wger_*``: the client then saw only ``system_get_current_time`` and was refused
every Fitness call. This revision converges any such row to the current names. It is idempotent
(rows already on ``fitness_*`` are left alone, a name present under both prefixes keeps one
copy) and has no downgrade effect, because the old names cannot be told apart from rows that
never needed repair.
"""

from alembic import op

revision = "0014_refit_fitness_grants"
down_revision = "0013_wger_to_fitness"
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
    pass
