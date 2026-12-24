"""Test helper: run one seeded fuzz test as several tests, so pytest-xdist can spread its seeds over the workers.

    @in_parts(300, 6)
    def test_fuzz(self, seeds):
        for seed in seeds:
            ...

The class then has test_fuzz_seeds_000_to_049 up to test_fuzz_seeds_250_to_299, and no test_fuzz. Every seed runs in
exactly one part. A check that a counter is above zero holds for each part alone.
"""


def split(total, parts):
    """`parts` ranges that cover 0..total-1 once, in order, none empty."""
    if not 1 <= parts <= total:
        raise ValueError(f"cannot split {total} seeds into {parts} parts")
    return [range(total * k // parts, total * (k + 1) // parts) for k in range(parts)]


class in_parts:
    def __init__(self, total, parts):
        self.ranges = split(total, parts)
        self.digits = len(str(total - 1))

    def __call__(self, test):
        self.test = test
        return self

    def __set_name__(self, owner, name):
        delattr(owner, name)
        for seeds in self.ranges:
            part = self._part(seeds)
            part.__name__ = f"{name}_seeds_{seeds[0]:0{self.digits}}_to_{seeds[-1]:0{self.digits}}"
            part.__qualname__ = f"{owner.__qualname__}.{part.__name__}"
            part.__doc__ = self.test.__doc__
            setattr(owner, part.__name__, part)

    def _part(self, seeds):
        return lambda case: self.test(case, seeds)
