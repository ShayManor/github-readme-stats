"""Shared "Generated with gh-stats.com" footer for standalone widget SVGs.

Every widget served at /api/<u>/<widget>.svg carries this footer; keeping it
in one place means all eight cards render it at the same size, opacity and
offset from the card's bottom edge.
"""

# Vertical space the footer needs at the bottom of a card. Widgets without
# that much bottom padding already grow by it; composite.py reads the same
# number back off data-gh-h to reclaim it when the widget is inlined.
FOOTER_H = 16


def attribution_text(theme: dict, x: float, y: float, reserved_h: int = FOOTER_H) -> str:
    """Footer <text>, centered on x with its baseline at y.

    data-gh-attribution marks it for composite.py to strip; data-gh-h says how
    much card height the composite reclaims along with it (0 when the footer
    sits inside padding the card already had).
    """
    return f'''<text data-gh-attribution="1" data-gh-h="{reserved_h}"
          x="{x}" y="{y}" text-anchor="middle"
          font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif"
          font-size="10" fill="{theme["text_secondary"]}" opacity="0.75">Generated with gh-stats.com</text>'''
