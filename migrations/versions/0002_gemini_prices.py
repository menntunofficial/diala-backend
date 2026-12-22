"""Gemini prices: align the seeded per-1M-token USD prices with Google's
published paid-tier prices, so per-call cost, usage and margin figures are not
understated.

* gemini-3.1-flash-lite: text in $0.25, audio in $0.50, out $1.50
* gemini-3.6-flash: in (text and audio) $1.50, out $7.50 (Google's standard
  price from 1 January 2027; the introductory price until 31 December 2026 is
  half of that)

Only rows that still carry the original seed values are changed, so prices a
super admin has already edited are left alone. Verify against Google's pricing
page before go-live; super admins can edit them in Admin > AI models.

Revision ID: 0002_gemini_prices
Revises: 0001_initial
"""
from __future__ import annotations

from alembic import op

revision = "0002_gemini_prices"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

# (model, old input, old audio, old output) -> (new input, new audio, new output)
CHANGES = [
    ("gemini-3.1-flash-lite", (0.10, 0.30, 0.40), (0.25, 0.50, 1.50)),
    ("gemini-3.6-flash", (0.30, 1.00, 2.50), (1.50, 1.50, 7.50)),
]


def _apply(pairs: list[tuple[str, tuple[float, float, float], tuple[float, float, float]]]) -> None:
    for model, old, new in pairs:
        op.execute(
            "UPDATE ai_model_config SET input_price_per_m_usd = {0}, audio_input_price_per_m_usd = {1}, "
            "output_price_per_m_usd = {2} WHERE model = '{m}' AND input_price_per_m_usd = {3} "
            "AND audio_input_price_per_m_usd = {4} AND output_price_per_m_usd = {5}".format(
                *new, *old, m=model))


def upgrade() -> None:
    _apply(CHANGES)


def downgrade() -> None:
    _apply([(m, new, old) for m, old, new in CHANGES])
