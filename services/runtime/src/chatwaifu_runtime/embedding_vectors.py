"""Provider-independent vector validation and numerical operations for compatible spaces."""

import math
from collections.abc import Sequence
from typing import cast

MAX_VECTOR_DIM = 8192


def parse_embedding_vector(vector: object, expected_dim: int | None = None) -> list[float] | None:
    """Validate vector type, dimensions, non-emptiness, finite numeric values, and safe norm.

    Rejects bools (which are int subclasses in Python), strings, nulls, NaNs, infinities,
    and overflowing norms.
    """
    if not isinstance(vector, (list, tuple)):
        return None
    items = cast(Sequence[object], vector)
    if len(items) == 0 or len(items) > MAX_VECTOR_DIM:
        return None
    if expected_dim is not None and len(items) != expected_dim:
        return None

    float_vals: list[float] = []
    for val in items:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        try:
            fval = float(val)
        except OverflowError:
            return None
        if not math.isfinite(fval):
            return None
        float_vals.append(fval)

    try:
        norm = math.hypot(*float_vals)
    except OverflowError:
        return None

    if not math.isfinite(norm) or norm <= 1e-12:
        return None

    return float_vals


def validate_embedding_vector(vector: object, expected_dim: int | None = None) -> bool:
    return parse_embedding_vector(vector, expected_dim) is not None


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity safely without float overflow using unit components."""
    if len(a) != len(b) or len(a) == 0:
        raise ValueError(f"vector dimension mismatch: {len(a)} vs {len(b)}")

    try:
        norm_a = math.hypot(*a)
        norm_b = math.hypot(*b)
    except OverflowError:
        return 0.0

    if norm_a <= 1e-12 or norm_b <= 1e-12 or not math.isfinite(norm_a) or not math.isfinite(norm_b):
        return 0.0

    dot = math.fsum((x / norm_a) * (y / norm_b) for x, y in zip(a, b, strict=True))
    if not math.isfinite(dot):
        return 0.0
    return max(-1.0, min(1.0, dot))
