"""Formula registry: the arithmetic for calculation questions, done in code with exact decimals.

The planner (or the LLM, when allowed) only names a formula and its operands; the numbers come from
validated facts (or, when a fact can't be found, from figures stated in the question, flagged as such).
Each result records its formula, inputs and units, so the answer can show exactly how it was computed.
"""

from decimal import Decimal, getcontext

getcontext().prec = 28

FORMULAS = {
    # name: (operand roles, expression text, function, result unit)
    "percent_change": (["old", "new"], "(new - old) / old * 100", lambda old, new: (new - old) / old * 100, "percent"),
    "ratio_percent": (["numerator", "denominator"], "numerator / denominator * 100",
                      lambda numerator, denominator: numerator / denominator * 100, "percent"),
    "difference": (["a", "b"], "a - b", lambda a, b: a - b, "same"),
    "sum": (["a", "b"], "a + b", lambda a, b: a + b, "same"),
}


class CalculationError(ValueError):
    pass


def compute(formula, operands):
    """operands: {role: {'value': Decimal-able, 'unit': measure}} -> result dict.
    Unit rules: percent results need operands with the same unit (money / money); 'same' keeps it."""
    if formula not in FORMULAS:
        raise CalculationError(f"unknown formula {formula!r}")
    roles, expression, function, result_unit = FORMULAS[formula]
    missing = [role for role in roles if role not in operands or operands[role].get("value") is None]
    if missing:
        raise CalculationError(f"missing operand(s): {', '.join(missing)}")
    units = {operands[role].get("unit") for role in roles}
    if len(units) > 1:
        raise CalculationError(f"operands have different units: {sorted(map(str, units))}")
    values = {role: Decimal(str(operands[role]["value"])) for role in roles}
    if formula in ("percent_change", "ratio_percent") and values[roles[0 if formula == "percent_change" else 1]] == 0:
        raise CalculationError("division by zero")
    value = function(**values)
    return {"formula": formula, "expression": expression, "inputs": {r: str(values[r]) for r in roles},
            "value": value, "unit": units.pop() if result_unit == "same" else result_unit}
