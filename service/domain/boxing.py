"""Compatibility entry point for the spare-tile box service."""
from .spare_box import *  # noqa: F401,F403
from .spare_box import (  # noqa: F401
    plan, issue_order, seal_tile, read_seal, reconfigure, build_plan,
    plan_spare_box, issue_spare_box_order, seal_box_tile, read_seal_tag,
    reconfigure_spare_box, choose_boxes, robust_floor, configure, ACTIONS,
)
