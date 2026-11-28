"""在 model_call 中记录缓存命中的输入 token，并约束范围不超总输入。"""

import sqlalchemy as sa

from alembic import op

revision = "20261128_04"
down_revision = "20261128_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "model_call", sa.Column("prompt_cache_hit_tokens", sa.Integer(), nullable=True)
    )
    op.create_check_constraint(
        "ck_model_call_cache_hit_tokens",
        "model_call",
        "prompt_cache_hit_tokens >= 0",
    )
    op.create_check_constraint(
        "ck_model_call_cache_hit_bound",
        "model_call",
        "prompt_cache_hit_tokens IS NULL OR "
        "(prompt_tokens IS NOT NULL AND prompt_cache_hit_tokens <= prompt_tokens)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_model_call_cache_hit_bound", "model_call", type_="check")
    op.drop_constraint("ck_model_call_cache_hit_tokens", "model_call", type_="check")
    op.drop_column("model_call", "prompt_cache_hit_tokens")
