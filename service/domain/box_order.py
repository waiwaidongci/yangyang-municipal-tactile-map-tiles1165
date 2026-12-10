"""Compatibility entry point for persisted spare box orders and seals."""
from .spare_box import (  # noqa: F401
    configure, issue_order, inspect_order, inspect_guarantee, list_orders,
    seal_tile, read_seal, reconfigure, _store_order, _order_document,
    issue_spare_box_order, create_spare_box_order, seal_box_tile,
    read_seal_tag, reconfigure_spare_box, ACTIONS, MUTATING_ACTIONS,
)
