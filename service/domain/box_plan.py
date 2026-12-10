"""Compatibility entry point for spare-box planning (implementation in spare_box)."""
from .spare_box import (
    ACTIONS, MUTATING_ACTIONS, configure, publish_ranges, inspect_ranges,
    list_range_versions, normalize_ranges, load_ranges, build_plan, plan,
    issue_order, inspect_order, inspect_guarantee, list_orders, seal_tile,
    read_seal, reconfigure, enumerate_placements, enumerate_boxes, evaluate_box,
    choose_boxes, plan_spare_box, recall_spare_box, plan_box, build_box_plan,
    compose_box_order, issue_spare_box_order, create_spare_box_order,
    sign_spare_box_order, get_spare_box_order, box_guarantee,
    choose_spare_boxes, select_box, seal_box_tile, lead_seal_tile,
    apply_lead_seal, read_seal_tag, seal_readback, reconfigure_spare_box,
    renew_spare_box, publish_batch_ranges, record_release_ranges,
    get_release_ranges, robust_minimum_floor, RangeConflictError,
)
from .release_model import robust_floor, RobustResult, RangeConflict

__all__ = [name for name in list(globals()) if not name.startswith("_")]
