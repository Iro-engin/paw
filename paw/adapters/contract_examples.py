"""Join typed witness inputs to caller-selected specification examples only."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Example:
    inputs: tuple[int | bool, ...]
    expected: int | bool
    citation: str


def _key(values):
    return tuple((type(v), v) for v in values)


def expected_for(inputs, examples):
    """Abstain on missing, conflicting or unsupported evidence. No implementation argument."""
    if (not isinstance(inputs, tuple) or not 1 <= len(inputs) <= 2
            or any(type(v) not in (int, bool) for v in inputs)):
        return None
    result = None
    for example in examples:
        if _key(example.inputs) != _key(inputs):
            continue
        if not example.citation.strip() or type(example.expected) not in (bool, int):
            return None
        if result and _key((result.expected,)) != _key((example.expected,)):
            return None
        result = example
    return result
