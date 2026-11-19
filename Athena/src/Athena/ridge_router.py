"""Features and a CPU ranker for saved Athena join orders."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Union

import numpy as np


JoinTree = Union[str, tuple["JoinTree", "JoinTree"]]
_ALIAS = re.compile(r"[a-zA-Z_][a-zA-Z0-9_$]*")
_HINT_TOKEN = re.compile(r"[()]|[a-zA-Z_][a-zA-Z0-9_$]*|\S")
_LEADING = re.compile(r"Leading\s*\((.*)\)", re.IGNORECASE | re.DOTALL)
_SCAN_NODES = {
    "Seq Scan", "Sample Scan", "Index Scan", "Index Only Scan",
    "Bitmap Heap Scan", "Tid Scan", "Tid Range Scan",
}
_JOIN_NODES = {"Hash Join", "Merge Join", "Nested Loop"}
_WRAPPER_NODES = {
    "Aggregate", "Gather", "Gather Merge", "Group", "Hash", "Incremental Sort",
    "Limit", "LockRows", "Materialize", "Memoize", "ProjectSet", "Result",
    "Sort", "Unique", "WindowAgg",
}
_FEATURE_NAMES = (
    "deepest_pair_outer_log_rows",
    "deepest_pair_inner_log_rows",
    "first_pair_outer_log_rows",
    "first_pair_inner_log_rows",
    "mean_depth_weighted_log_rows",
    "root_side_log_rows_difference",
    "max_depth",
    "root_outer_table_count",
    "matches_default_join_order",
)


def _parse_hint(text: str) -> tuple[JoinTree, frozenset[str]]:
    if not isinstance(text, str):
        raise ValueError("A Leading hint must be text.")
    expression = text.strip()
    if expression.startswith("/*+") and expression.endswith("*/"):
        expression = expression[3:-2].strip()
    if wrapped := _LEADING.fullmatch(expression):
        expression = wrapped[1]

    tokens = iter(_HINT_TOKEN.findall(expression))
    aliases: set[str] = set()

    def parse_node() -> JoinTree:
        token = next(tokens, "")
        if token == "(":
            outer = parse_node()
            inner = parse_node()
            if next(tokens, "") != ")":
                raise ValueError("Each Leading join must contain exactly two children.")
            return outer, inner
        if not _ALIAS.fullmatch(token):
            raise ValueError("A Leading hint must contain a binary tree of table aliases.")
        if token in aliases:
            raise ValueError(f"Repeated table alias in Leading hint: {token}")
        aliases.add(token)
        return token

    tree = parse_node()
    if isinstance(tree, str) or next(tokens, None) is not None:
        raise ValueError("A Leading hint must contain one joined binary tree.")
    return tree, frozenset(aliases)


def _format_tree(tree: JoinTree) -> str:
    if isinstance(tree, str):
        return tree
    outer, inner = tree
    return f"({_format_tree(outer)} {_format_tree(inner)})"


def normalize_hint(text: str) -> str:
    """Return the canonical directed tree passed inside a Leading hint."""
    tree, _ = _parse_hint(text)
    return _format_tree(tree)


def _read_plan_tree(plan: dict, scan_rows: dict[str, float] | None = None) -> JoinTree:
    if not isinstance(plan, dict) or not isinstance(plan.get("Plan"), dict):
        raise ValueError("Expected PostgreSQL EXPLAIN JSON with a Plan object.")
    aliases: set[str] = set()

    def walk(node: dict) -> JoinTree:
        node_type = node.get("Node Type")
        if not isinstance(node_type, str):
            raise ValueError("An EXPLAIN plan node must have a Node Type.")
        if node_type in _SCAN_NODES:
            alias = node.get("Alias")
            if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
                raise ValueError(f"Unsupported table alias in {node_type}: {alias!r}")
            if alias in aliases:
                raise ValueError(f"Repeated table alias in EXPLAIN plan: {alias}")
            aliases.add(alias)
            if scan_rows is not None:
                rows = node.get("Plan Rows")
                if not isinstance(rows, (float, int)) or not math.isfinite(rows) or rows < 0:
                    raise ValueError(f"Missing or invalid Plan Rows for {alias}.")
                scan_rows[alias] = float(rows)
            return alias

        children = node.get("Plans", [])
        if not isinstance(children, list) or any(not isinstance(child, dict) for child in children):
            raise ValueError(f"Invalid child nodes in {node_type}.")
        inputs = [
            child for child in children
            if child.get("Parent Relationship") not in ("InitPlan", "SubPlan")
        ]
        if node_type in _JOIN_NODES and len(inputs) == 2:
            first, second = inputs
            roles = (first.get("Parent Relationship"), second.get("Parent Relationship"))
            if roles == ("Inner", "Outer"):
                first, second = second, first
            elif roles not in ((None, None), ("Outer", "Inner")):
                raise ValueError(f"Unexpected join input roles in {node_type}: {roles}")
            return walk(first), walk(second)
        if node_type in _WRAPPER_NODES and len(inputs) == 1:
            return walk(inputs[0])
        raise ValueError(f"Unsupported node in a JOB join tree: {node_type}")

    return walk(plan["Plan"])


def join_order_matches(plan: dict, hint: str) -> bool:
    """Check that PostgreSQL used the exact directed join tree in the hint."""
    try:
        expected, _ = _parse_hint(hint)
        return _read_plan_tree(plan) == expected
    except ValueError:
        return False


def extract_features(default_plan: dict, hint: str) -> list[float]:
    """Combine a candidate's join tree with estimates from this query's default plan."""
    candidate, aliases = _parse_hint(hint)
    scan_rows: dict[str, float] = {}
    default_tree = _read_plan_tree(default_plan, scan_rows)
    plan_aliases = frozenset(scan_rows)
    if plan_aliases != aliases:
        raise ValueError(
            f"Hint and default plan aliases differ: "
            f"missing from hint {sorted(plan_aliases - aliases)}, "
            f"absent from plan {sorted(aliases - plan_aliases)}."
        )

    log_rows = {alias: math.log1p(rows) for alias, rows in scan_rows.items()}
    leaf_depths: dict[str, int] = {}
    bottom_pairs: list[tuple[int, str, str]] = []

    def walk(tree: JoinTree, depth: int) -> float:
        if isinstance(tree, str):
            leaf_depths[tree] = depth
            return log_rows[tree]
        outer, inner = tree
        if isinstance(outer, str) and isinstance(inner, str):
            bottom_pairs.append((depth, outer, inner))
        return walk(outer, depth + 1) + walk(inner, depth + 1)

    outer, inner = candidate
    if isinstance(outer, str) and isinstance(inner, str):
        bottom_pairs.append((0, outer, inner))
    outer_log_rows = walk(outer, 1)
    outer_tables = len(leaf_depths)
    inner_log_rows = walk(inner, 1)
    _, first_outer, first_inner = bottom_pairs[0]
    _, deepest_outer, deepest_inner = max(bottom_pairs, key=lambda pair: pair[0])

    return [
        log_rows[deepest_outer],
        log_rows[deepest_inner],
        log_rows[first_outer],
        log_rows[first_inner],
        sum(log_rows[alias] * depth for alias, depth in leaf_depths.items()) / len(aliases),
        (outer_log_rows - inner_log_rows) / len(aliases),
        float(max(leaf_depths.values())),
        float(outer_tables),
        float(candidate == default_tree),
    ]


@dataclass(frozen=True)
class RidgeRouter:
    """Predict the logarithm of a hinted plan's runtime divided by default runtime."""

    feature_mean: np.ndarray
    feature_scale: np.ndarray
    coefficients: np.ndarray
    intercept: float

    @classmethod
    def fit(
        cls,
        features: list[list[float]],
        runtime_ratios: list[float],
        alpha: float = 1.0,
    ) -> RidgeRouter:
        """Fit ridge regression to positive measured runtime ratios."""
        try:
            matrix = np.asarray(features, dtype=float)
            ratios = np.asarray(runtime_ratios, dtype=float)
            regularization = float(alpha)
        except (TypeError, ValueError) as error:
            raise ValueError("Router training inputs must be numeric.") from error
        num_features = len(_FEATURE_NAMES)
        if matrix.ndim != 2 or not len(matrix) or matrix.shape[1] != num_features:
            raise ValueError(f"Router training requires at least one row of {num_features} features.")
        if not np.all(np.isfinite(matrix)):
            raise ValueError("Router features must be finite.")
        if ratios.shape != (len(matrix),) or np.any(~np.isfinite(ratios) | (ratios <= 0)):
            raise ValueError("Each feature row requires one positive finite runtime ratio.")
        if not math.isfinite(regularization) or regularization < 0:
            raise ValueError("Ridge regularization must be finite and nonnegative.")

        mean = matrix.mean(axis=0)
        std = matrix.std(axis=0)
        scale = np.where(std > 0, std, 1.0)
        standardized = (matrix - mean) / scale
        targets = np.log(ratios)
        intercept = float(targets.mean())
        # Centering keeps the intercept unpenalized. Solve an augmented least
        # squares system so collinear features do not require a matrix inverse.
        penalty = math.sqrt(regularization) * np.eye(num_features)
        coefficients, _, _, _ = np.linalg.lstsq(
            np.vstack((standardized, penalty)),
            np.concatenate((targets - intercept, np.zeros(num_features))),
            rcond=None,
        )
        return cls(mean, scale, coefficients, intercept)

    def predict_log_ratio(self, default_plan: dict, hint: str) -> float:
        features = np.asarray(extract_features(default_plan, hint))
        standardized = (features - self.feature_mean) / self.feature_scale
        return float(self.intercept + standardized @ self.coefficients)

    def to_dict(self) -> dict:
        """Serialize a fitted router into JSON-compatible values."""
        return {
            "version": 1,
            "feature_names": list(_FEATURE_NAMES),
            "feature_mean": self.feature_mean.tolist(),
            "feature_scale": self.feature_scale.tolist(),
            "coefficients": self.coefficients.tolist(),
            "intercept": self.intercept,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> RidgeRouter:
        """Read a router saved by to_dict, checking its feature contract."""
        if (
            not isinstance(payload, dict)
            or payload.get("version") != 1
            or payload.get("feature_names") != list(_FEATURE_NAMES)
        ):
            raise ValueError("Unrecognized ridge router feature version.")
        try:
            mean = np.asarray(payload["feature_mean"], dtype=float)
            scale = np.asarray(payload["feature_scale"], dtype=float)
            coefficients = np.asarray(payload["coefficients"], dtype=float)
            intercept = float(payload["intercept"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Malformed ridge router weights or scaling values.") from error
        for vector in (mean, scale, coefficients):
            if vector.shape != (len(_FEATURE_NAMES),) or not np.all(np.isfinite(vector)):
                raise ValueError("Invalid ridge router feature vector.")
        if np.any(scale <= 0) or not math.isfinite(intercept):
            raise ValueError("Invalid ridge router scaling or intercept.")
        return cls(mean, scale, coefficients, intercept)
