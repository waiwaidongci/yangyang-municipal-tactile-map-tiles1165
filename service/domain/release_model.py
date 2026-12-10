"""Robust release probability over all warehouse-consistent situation distributions.

The warehouse only states intervals for batch release chances and, for some
groups, an interval for the chance that every batch in the group is released
together.  Dependencies it cannot vouch for are left unknown: the guarantee of
a box is the *minimum* success probability over **every** probability
distribution over atomic release states that satisfies the stated intervals.

The problem is a small linear program whose variables are the weights of the
``2 ** len(lots)`` atomic states.  A compact two-phase simplex with
:class:`fractions.Fraction` keeps the optimum exact and returns a witness
distribution that actually attains the floor.  The standard library only is
used so the service keeps running on the project's plain Python image.
"""
from fractions import Fraction

__all__ = ("RangeConflict", "as_fraction", "probability_value", "robust_floor",
           "RobustResult", "simplex_min")


class RangeConflict(ValueError):
    """The stated intervals cannot hold for any release distribution."""

    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = conflicts or []


def as_fraction(value):
    """Coerce JSON/CLI numbers and ``"1/2"`` style strings to an exact fraction."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise ValueError("boolean is not a probability bound")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("%"):
            return Fraction(text[:-1].strip()) / 100
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError):
            return Fraction(float(text))
    raise ValueError(f"Unsupported probability value: {value!r}")


def probability_value(value, name):
    """Parse a probability bound that must lie in ``[0, 1]``."""
    fraction = as_fraction(value)
    if not 0 <= fraction <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return fraction


def simplex_min(tableau, basis, costs):
    """Run Bland-rule simplex for a minimization tableau.

    ``tableau`` is the constraint matrix with the right-hand side in the last
    column and is mutated in place.  ``basis[i]`` is the column of the basic
    variable of row ``i``.  ``costs[j]`` is the objective coefficient of
    variable ``j``.  Returns nothing; the tableau and basis are advanced to an
    optimum (or the caller detects the phase-1 artificial residual).
    """
    rows = len(tableau)
    columns = len(costs)
    while True:
        basic_cost = [costs[column] for column in basis]
        reduced = []
        for column in range(columns):
            value = costs[column]
            for row in range(rows):
                value -= basic_cost[row] * tableau[row][column]
            reduced.append(value)
        entering = next((column for column in range(columns) if reduced[column] < 0), None)
        if entering is None:
            return
        chosen_row = -1
        chosen_ratio = None
        chosen_basis = None
        for row in range(rows):
            pivot_coefficient = tableau[row][entering]
            if pivot_coefficient <= 0:
                continue
            ratio = tableau[row][-1] / pivot_coefficient
            incumbent_basis = basis[row]
            if (chosen_row < 0 or ratio < chosen_ratio or
                    (ratio == chosen_ratio and incumbent_basis < chosen_basis)):
                chosen_row, chosen_ratio, chosen_basis = row, ratio, incumbent_basis
        if chosen_row < 0:
            # Every variable is bounded below by zero and the RHS is fixed;
            # an unbounded objective here means the model is malformed.
            raise RuntimeError("release probability linear program is unbounded")
        pivot = tableau[chosen_row][entering]
        tableau[chosen_row] = [cell / pivot for cell in tableau[chosen_row]]
        for row in range(rows):
            if row == chosen_row:
                continue
            factor = tableau[row][entering]
            if factor:
                tableau[row] = [left - factor * right
                                for left, right in zip(tableau[row], tableau[chosen_row])]
        basis[chosen_row] = entering


class RobustResult:
    """Outcome of :func:`robust_floor`."""

    def __init__(self, feasible, floor=None, distribution=None, conflicts=None):
        self.feasible = feasible
        self.floor = floor  # Fraction | None
        # mapping atomic state mask -> Fraction weight (only positive weights)
        self.distribution = distribution or {}
        self.conflicts = conflicts or []

    def witness(self, lot_ids):
        scenarios = []
        for mask in sorted(self.distribution):
            weight = self.distribution[mask]
            if weight <= 0:
                continue
            releases = {lot: bool(mask & (1 << index)) for index, lot in enumerate(lot_ids)}
            scenarios.append({"state": mask, "weight": weight, "releases": releases})
        return scenarios


def robust_floor(lot_ids, success_masks, intervals):
    """Minimize ``P(success)`` over all distributions satisfying ``intervals``.

    Args:
        lot_ids: ordered batch/lot identifiers; bit ``i`` of an atomic state
            marks ``lot_ids[i]`` as released.
        success_masks: iterable of atomic state masks for which the packed map
            can be laid (a complete compatible assignment uses only released
            batches).
        intervals: list of ``{"event": mask, "low": value, "high": value}``.
            The event occurs for state ``s`` when ``(s & event) == event``
            (marginal events are one-bit masks, joint all-release events are
            the OR of their batch bits).  Either bound may be ``None``; missing
            bounds default to the universal ``[0, 1]``.

    Returns:
        :class:`RobustResult`.  When the intervals are contradictory
        ``feasible`` is False and :attr:`conflicts` lists the failing checks.
    """
    lot_ids = list(lot_ids)
    lot_count = len(lot_ids)
    state_count = 1 << lot_count
    success = set(success_masks)

    parsed = []
    conflicts = []
    for index, interval in enumerate(intervals):
        event = int(interval["event"])
        low = probability_value(interval["low"] if interval.get("low") is not None else 0,
                                f"interval[{index}].low")
        high = probability_value(interval["high"] if interval.get("high") is not None else 1,
                                 f"interval[{index}].high")
        if low > high:
            conflicts.append({"interval": index, "event": event,
                              "reason": "lower_bound_exceeds_upper_bound", "low": str(low),
                              "high": str(high)})
        parsed.append((event, low, high))
    if conflicts:
        return RobustResult(False, conflicts=conflicts)

    constraint_count = len(parsed)
    # Columns: state weights (N), upper slacks (K), lower surpluses (K),
    # lower artificials (K), one artificial for the sum-to-one row.
    weight_columns = state_count
    slack_start = weight_columns
    surplus_start = slack_start + constraint_count
    artificial_start = surplus_start + constraint_count
    sum_artificial = artificial_start + constraint_count
    column_count = sum_artificial + 1
    row_count = 1 + 2 * constraint_count

    tableau = [[Fraction(0) for _ in range(column_count + 1)] for _ in range(row_count)]
    basis = [0] * row_count

    # Sum of atomic weights equals one.
    for state in range(state_count):
        tableau[0][state] = Fraction(1)
    tableau[0][sum_artificial] = Fraction(1)
    tableau[0][-1] = Fraction(1)
    basis[0] = sum_artificial

    artificial_columns = {sum_artificial}
    for k, (event, low, high) in enumerate(parsed):
        upper_row = 1 + 2 * k
        lower_row = upper_row + 1
        for state in range(state_count):
            coefficient = Fraction(1) if (state & event) == event else Fraction(0)
            tableau[upper_row][state] = coefficient
            tableau[lower_row][state] = coefficient
        slack_column = slack_start + k
        surplus_column = surplus_start + k
        artificial_column = artificial_start + k
        tableau[upper_row][slack_column] = Fraction(1)
        tableau[upper_row][-1] = high
        basis[upper_row] = slack_column

        tableau[lower_row][surplus_column] = Fraction(-1)
        tableau[lower_row][artificial_column] = Fraction(1)
        tableau[lower_row][-1] = low
        basis[lower_row] = artificial_column
        artificial_columns.add(artificial_column)

    # Phase 1: drive every artificial variable to zero.
    phase_one_costs = [Fraction(0) for _ in range(column_count)]
    for column in artificial_columns:
        phase_one_costs[column] = Fraction(1)
    simplex_min(tableau, basis, phase_one_costs)

    artificial_residual = Fraction(0)
    for row, basic_column in enumerate(basis):
        if basic_column in artificial_columns:
            artificial_residual += tableau[row][-1]
    if artificial_residual > 0:
        return RobustResult(False, conflicts=[{
            "reason": "inconsistent_release_ranges",
            "detail": "No release distribution satisfies all warehouse intervals",
            "phase_one_residual": str(artificial_residual),
        }])

    # Degenerate artificials may still sit in the basis at zero.  Pivot them
    # out on any nonzero real coefficient (their row RHS is zero, so the
    # pivot preserves feasibility); rows with no real coefficient are
    # redundant and are dropped.  Then remove the artificial columns so
    # phase 2 can never treat a surrogate as a free variable.
    real_columns = [column for column in range(column_count)
                    if column not in artificial_columns]
    for row in range(row_count):
        if basis[row] not in artificial_columns:
            continue
        pivot_column = next((column for column in real_columns
                             if tableau[row][column] != 0), None)
        if pivot_column is None:
            continue
        pivot = tableau[row][pivot_column]
        tableau[row] = [cell / pivot for cell in tableau[row]]
        for other in range(row_count):
            if other == row:
                continue
            factor = tableau[other][pivot_column]
            if factor:
                tableau[other] = [left - factor * right
                                  for left, right in zip(tableau[other], tableau[row])]
        basis[row] = pivot_column

    kept_rows = [row for row in range(row_count) if basis[row] not in artificial_columns]
    old_to_new = {old: new for new, old in enumerate(real_columns)}
    reduced_tableau = [[tableau[row][column] for column in real_columns] + [tableau[row][-1]]
                       for row in kept_rows]
    reduced_basis = [old_to_new[basis[row]] for row in kept_rows]
    reduced_columns = len(real_columns)

    # Phase 2: minimise the mass of success states.
    phase_two_costs = [Fraction(0) for _ in range(reduced_columns)]
    for state in success:
        phase_two_costs[state] = Fraction(1)  # state weights keep their first N indices
    simplex_min(reduced_tableau, reduced_basis, phase_two_costs)

    distribution = {}
    for row, basic_column in enumerate(reduced_basis):
        if basic_column < weight_columns:
            weight = reduced_tableau[row][-1]
            if weight > 0:
                distribution[basic_column] = weight
    # Non-basic state weights are zero; keep the map complete for callers.
    floor = sum((weight for state, weight in distribution.items() if state in success),
                Fraction(0))
    return RobustResult(True, floor=floor, distribution=distribution)


def decimal(value, digits=12):
    """JSON-safe rounded float for an exact fraction."""
    if isinstance(value, Fraction):
        return round(float(value), digits)
    return value
