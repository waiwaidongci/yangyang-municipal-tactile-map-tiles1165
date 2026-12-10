"""Connect measured operation evidence to incident reports and live decisions."""
from . import diagnostics, dispatches, inventory, observations, spare_box
from . import tile_layout as rules


def configure(db):
    inventory.configure(db)
    observations.configure(db)
    diagnostics.configure(db)
    dispatches.configure(db)
    spare_box.configure(db)


def stage(db, data):
    return inventory.stage(db, data, rules.asset)


def record(db, data):
    frame = observations.append(db, data, rules.measurement)
    return diagnostics.report(db, frame, rules.analyze)


def recommend(db, data):
    # Box-planning parameters ride along on the recommendation entry: the
    # layout proposal is composed from the map criteria, and when spare-box
    # constraints are present the same evidence revision yields a box plan.
    box_parameter_names = {
        "weight_limit", "weight_cap", "payload_limit", "max_payload", "load_limit",
        "driver_weight", "driver_max_weight", "driver_limit", "willing_weight",
        "carry_weight", "max_carry", "driver_kg",
        "target_cheng", "desired_cheng", "confidence_cheng", "success_cheng",
        "wanted_cheng", "required_cheng", "target_probability", "target_prob",
        "required_probability", "success_target", "release_ranges", "ranges",
        "warehouse_ranges", "release_forecast", "forecast", "scope",
        "prefer", "selection_preference", "priority", "anchor", "boxes",
    }
    box_data = {key: value for key, value in data.items() if key in box_parameter_names}
    layout_data = {key: value for key, value in data.items() if key not in box_parameter_names}
    report = dispatches.compose(db, layout_data, rules)
    if box_data:
        box_data.setdefault("request_id", report["request_id"])
        report["spare_box"] = spare_box.plan(db, box_data)
    return report


ACTIONS = {
    "stage-tactile-map-stock": stage,
    "publish-tactile-map-stock": inventory.publish,
    "measure-tile-inspections": record,
    "recall-tactile-map-layout": recommend,
    "release-map-layout": dispatches.release,
    "inventory-history": inventory.history,
    "diagnose-incidents": diagnostics.review,
    "incident-history": diagnostics.events,
    "compare-invariant-residuals": diagnostics.drift,
    "list-inventory-incidents": diagnostics.open_by_inventory,
    "list-measurement-frames": observations.history,
    "list-measurement-streams": observations.streams,
    "inspect-measurements-at": observations.by_time,
    "compare-measurement-frames": observations.difference,
    "inspect-recommendation": dispatches.inspect,
    "inspect-release": dispatches.receipt_detail,
    "list-releases": dispatches.release_history,
    **getattr(rules, "ACTIONS", {}),
    **spare_box.ACTIONS,
}

# The box custody actions carry their own durable identifiers (box number and
# seal tag) and also honour the transport idempotency key.  Read-only actions
# always re-evaluate current state.
REPLAY_ACTIONS = set(spare_box.MUTATING_ACTIONS)
