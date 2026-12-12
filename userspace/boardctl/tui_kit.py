"""Pure drawing helpers for the boardctl terminal dashboard.

Braille graphs, unit meters, box-drawing frames and role spans for styling.
Stdlib only and free of curses: every function is a string-in, string-out
transform, so the dashboard's look can be checked without a terminal.
"""
import math

SUPERSCRIPT = "¹²³⁴⁵⁶⁷⁸⁹"
GRADIENT = ("g0", "g1", "g2", "g3", "g4", "g5")

_BRAILLE_LO, _BRAILLE_HI = 0x2800, 0x28FF
_LEFT_BITS = (0x01, 0x02, 0x04, 0x40)   # dot rows 0..3 of the left column
_RIGHT_BITS = (0x08, 0x10, 0x20, 0x80)  # dot rows 0..3 of the right column
_METER_FILLED, _METER_EMPTY = "■", "□"


def _is_number(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _unit(frac):
    """Clamp to 0..1; None and NaN read as 0."""
    if not isinstance(frac, (int, float)) or math.isnan(frac):
        return 0.0
    return min(1.0, max(0.0, float(frac)))


def _column_height(value, lo, hi, dots):
    """Dots to fill for one column. Empty values and hi <= lo give 0."""
    if not _is_number(value) or hi <= lo:
        return 0
    clamped = min(max(value, lo), hi)
    return max(1, round((clamped - lo) / (hi - lo) * dots))


def braille_graph(values, width, rows, lo, hi):
    """Render the last 2*width values as `rows` braille lines of `width` chars.

    Row 0 is the top line. Each cell holds two columns and four dot rows.
    """
    if width < 1 or rows < 1:
        return []
    dots = 4 * rows
    tail = list(values)[-2 * width:]
    heights = [0] * (2 * width - len(tail)) + [_column_height(v, lo, hi, dots) for v in tail]
    grid = []
    for r in range(rows):
        line = []
        for j in range(width):
            bits = 0
            for side, col_height in ((_LEFT_BITS, heights[2 * j]), (_RIGHT_BITS, heights[2 * j + 1])):
                for k in range(4):
                    if 4 * r + k >= dots - col_height:
                        bits |= side[k]
            line.append(chr(_BRAILLE_LO + bits))
        grid.append("".join(line))
    return grid


def meter(frac, width):
    """A bar of `width` cells: filled squares for the fraction, then empty squares."""
    if width < 1:
        return ""
    if not _is_number(frac):
        return _METER_EMPTY * width
    filled = round(_unit(frac) * width)
    return _METER_FILLED * filled + _METER_EMPTY * (width - filled)


def _segment(title, width, number=None):
    inner = width - 2
    if not title:
        return "─" * inner
    sup = SUPERSCRIPT[number - 1] if isinstance(number, int) and 1 <= number <= 9 else ""
    return ("─" + sup + title + " " + "─" * inner)[:inner]


def box_top(title, width, number=None):
    return "╭" + _segment(title, width, number) + "╮"


def box_mid(title, width, number=None):
    return "├" + _segment(title, width, number) + "┤"


def box_bottom(width, text=""):
    return "╰" + _segment(text, width) + "╯"


def level_role(frac):
    """Gradient role for a 0..1 level; None reads as 0."""
    return GRADIENT[min(5, int(_unit(frac) * 6))]


def _dot_rows(ch):
    """Dot rows set in a braille cell, either column counting."""
    bits = ord(ch) - _BRAILLE_LO
    return sum(1 for k in range(4) if bits & (_LEFT_BITS[k] | _RIGHT_BITS[k]))


def _braille_role(r, c, ch, graphs):
    """dim for an empty cell; inside a multi-row graph block, the level of its row; else the level of its own dots."""
    if ch == chr(_BRAILLE_LO):
        return "dim"
    for top, bottom, left, right in graphs:
        if top <= r <= bottom and left <= c < right and bottom > top:
            return level_role((bottom - r) / (bottom - top))
    return level_role(_dot_rows(ch) / 4)


def frame_spans(lines, graphs=()):
    """Per line, (start, end, role) spans for braille and meter characters.

    graphs names the multi-row graphs as (top, bottom, left, right) blocks: rows top..bottom, columns left..right-1.
    A braille cell in a block takes the level of its row, top g5 and bottom g0. Any other braille cell is a one-row
    graph and takes the level of its own dots, so one-row graphs stacked in a pane never read as one tall graph."""
    result = []
    for r, line in enumerate(lines):
        roles = {}
        for c, ch in enumerate(line):
            if _BRAILLE_LO <= ord(ch) <= _BRAILLE_HI:
                roles[c] = _braille_role(r, c, ch, graphs)
        i = 0
        while i < len(line):
            if line[i] not in (_METER_FILLED, _METER_EMPTY):
                i += 1
                continue
            j = i
            while j < len(line) and line[j] in (_METER_FILLED, _METER_EMPTY):
                j += 1
            n = j - i
            for k in range(i, j):
                if line[k] == _METER_EMPTY:
                    roles[k] = "dim"
                else:
                    roles[k] = level_role((k - i) / max(n - 1, 1))
            i = j
        result.append([(c, c + 1, roles[c]) for c in sorted(roles)])
    return result
