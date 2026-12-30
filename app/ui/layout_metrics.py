"""Shared geometry metrics for the floating bottom player overlay."""
from __future__ import annotations

# Must match PlayerBar's fixed height (see app/ui/widgets/player_bar.py).
PLAYER_BAR_HEIGHT = 72
# Floating overlay margins around #BottomPlayerIsland.
BOTTOM_OVERLAY_SIDE_MARGIN = 14
BOTTOM_OVERLAY_BOTTOM_MARGIN = 12
BOTTOM_OVERLAY_TOP_GAP = 10
# Extra scrollable clearance inside content pages so the last row/card can be
# scrolled completely above the bottom player island.
BOTTOM_OVERLAY_CLEARANCE = PLAYER_BAR_HEIGHT + 28
