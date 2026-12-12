"""Tests for tui_kit.py: pure drawing helpers. No curses, no terminal, no live paths."""
import unittest

from userspace.boardctl import tui_kit as k


def _dot_count(grid):
    return sum(bin(ord(ch) - 0x2800).count("1") for line in grid for ch in line)


class BrailleGraphTests(unittest.TestCase):
    def test_value_above_hi_draws_exactly_h_dots(self):
        # rows=2 gives H=8. 20 is above hi=8, so it must draw the same 8 dots as hi.
        self.assertEqual(_dot_count(k.braille_graph([20], 1, 2, 0, 8)), 8)
        self.assertEqual(k.braille_graph([20], 1, 2, 0, 8), k.braille_graph([8], 1, 2, 0, 8))

    def test_value_below_lo_draws_one_dot(self):
        # rows=2 gives H=8. -20 is below lo=0, so it must draw exactly 1 dot.
        self.assertEqual(_dot_count(k.braille_graph([-20], 1, 2, 0, 8)), 1)


    def test_full_column_at_top_of_height(self):
        # rows=2 gives H=8; value 8 fills all eight dots of the right column.
        self.assertEqual(k.braille_graph([8], 1, 2, 0, 8), ["⢸", "⢸"])

    def test_half_column(self):
        # H=4, value 2 -> height 2 -> right column dot rows 2 and 3 = 0x20|0x80.
        self.assertEqual(k.braille_graph([2], 1, 1, 0, 4), ["⢠"])

    def test_value_below_lo_clamps_and_raises_to_one_dot(self):
        # -5 clamps to lo=0, which rounds to 0; a non-empty value is raised to 1 dot (0x80).
        self.assertEqual(k.braille_graph([-5], 1, 1, 0, 4), ["⢀"])

    def test_value_above_hi_clamps_to_full(self):
        self.assertEqual(k.braille_graph([99], 1, 1, 0, 4), ["⢸"])

    def test_none_is_empty(self):
        self.assertEqual(k.braille_graph([None], 1, 1, 0, 4), ["⠀"])

    def test_none_in_left_column_leaves_it_empty(self):
        # Left column 4 is full (0x01|0x02|0x04|0x40 = 0x47); right column None is empty.
        self.assertEqual(k.braille_graph([4, None], 1, 1, 0, 4), ["⡇"])

    def test_right_alignment_with_fewer_values(self):
        # width 2 needs 4 columns; one value fills the rightmost (right column of cell 1).
        self.assertEqual(k.braille_graph([4], 2, 1, 0, 4), ["⠀⢸"])

    def test_only_last_two_width_values_used(self):
        # width 1 uses the last 2 values: [0, 4] -> left h1 (0x40), right h4 (0xB8) = 0xF8.
        self.assertEqual(k.braille_graph([0, 0, 0, 4], 1, 1, 0, 4), ["⣸"])

    def test_hi_not_above_lo_gives_empty(self):
        self.assertEqual(k.braille_graph([1, 2], 1, 1, 2, 2), ["⠀"])
        self.assertEqual(k.braille_graph([1, 2], 1, 1, 3, 1), ["⠀"])

    def test_exact_characters_one_row(self):
        # values [0,1,2,3,4], lo 0, hi 4, width 3, rows 1 -> H=4.
        # Padded columns: [empty, 0, 1, 2, 3, 4] -> heights [0, 1, 1, 2, 3, 4]
        # (0 raised to 1 dot). Dot row 0 is the top; a height-h column fills the bottom h rows.
        # Cell 0 (empty, h1): right row 3 = 0x80                      -> 0x2880
        # Cell 1 (h1, h2):   left row 3 = 0x40; right rows 2,3 = 0x20|0x80 -> 0xE0 -> 0x28E0
        # Cell 2 (h3, h4):   left rows 1,2,3 = 0x02|0x04|0x40 = 0x46;
        #                    right rows 0..3 = 0x08|0x10|0x20|0x80 = 0xB8; sum 0xFE -> 0x28FE
        self.assertEqual(k.braille_graph([0, 1, 2, 3, 4], 3, 1, 0, 4), ["⢀⣠⣾"])

    def test_two_row_graph_splits_across_lines(self):
        # H=8, value 4 -> height 4: top row empty, bottom row holds the four right dots.
        self.assertEqual(k.braille_graph([4], 1, 2, 0, 8), ["⠀", "⢸"])

    def test_width_and_rows_below_one_give_empty_list(self):
        self.assertEqual(k.braille_graph([1, 2], 0, 1, 0, 4), [])
        self.assertEqual(k.braille_graph([1, 2], 1, 0, 0, 4), [])


class MeterTests(unittest.TestCase):
    def test_zero(self):
        self.assertEqual(k.meter(0, 4), "□□□□")

    def test_half_at_width_four(self):
        self.assertEqual(k.meter(0.5, 4), "■■□□")

    def test_one(self):
        self.assertEqual(k.meter(1, 4), "■■■■")

    def test_rounds_to_nearest_cell_not_down(self):
        # 0.7 * 4 = 2.8: round gives 3 filled cells; int() would give 2.
        self.assertEqual(k.meter(0.7, 4), "■■■□")

    def test_over_one_clamps(self):
        self.assertEqual(k.meter(2, 4), "■■■■")

    def test_none(self):
        self.assertEqual(k.meter(None, 4), "□□□□")

    def test_nan(self):
        self.assertEqual(k.meter(float("nan"), 4), "□□□□")

    def test_width_below_one(self):
        self.assertEqual(k.meter(0.5, 0), "")


class BoxTests(unittest.TestCase):
    def test_width_two_is_corners_only(self):
        self.assertEqual(k.box_top("CPU", 2), "╭╮")
        self.assertEqual(k.box_mid("CPU", 2), "├┤")
        self.assertEqual(k.box_bottom(2), "╰╯")

    def test_width_three(self):
        self.assertEqual(k.box_top("CPU", 3), "╭─╮")
        self.assertEqual(k.box_mid("CPU", 3), "├─┤")
        self.assertEqual(k.box_bottom(3), "╰─╯")

    def test_width_160_exact_length(self):
        for line in (k.box_top("CPU", 160, number=3), k.box_mid("CPU", 160), k.box_bottom(160, "x")):
            self.assertEqual(len(line), 160)
        self.assertTrue(k.box_top("CPU", 160).endswith("╮"))

    def test_superscript_for_one_and_nine(self):
        self.assertEqual(k.box_top("X", 20, number=1)[:4], "╭─¹X")
        self.assertEqual(k.box_top("X", 20, number=9)[:4], "╭─⁹X")

    def test_no_superscript_for_zero_or_ten(self):
        self.assertEqual(k.box_top("X", 20, number=0)[:3], "╭─X")
        self.assertEqual(k.box_top("X", 20, number=10)[:3], "╭─X")

    def test_title_cut_at_narrow_width(self):
        # inner 4: "─ABCDEF " cut to 4 characters.
        self.assertEqual(k.box_top("ABCDEF", 6), "╭─ABC╮")

    def test_bottom_text_placed_after_one_dash(self):
        self.assertEqual(k.box_bottom(10, "hi"), "╰─hi ────╯")


class LevelRoleTests(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(k.level_role(0), "g0")
        self.assertEqual(k.level_role(0.5), "g3")
        self.assertEqual(k.level_role(0.999), "g5")
        self.assertEqual(k.level_role(1), "g5")
        self.assertEqual(k.level_role(-1), "g0")
        self.assertEqual(k.level_role(2), "g5")
        self.assertEqual(k.level_role(None), "g0")


class FrameSpansTests(unittest.TestCase):
    def test_three_line_graph_top_middle_bottom(self):
        spans = k.frame_spans(["⣿", "⣿", "⣿"], [(0, 2, 0, 1)])
        self.assertEqual(spans, [[(0, 1, "g5")], [(0, 1, "g3")], [(0, 1, "g0")]])

    def test_stacked_one_row_graphs_outside_a_block_take_their_own_dots(self):
        # Two one-row graphs in one column, as the fans and thermals panes stack them: each cell
        # is colored by its own height, never by its row in the column.
        self.assertEqual(k.frame_spans(["⣀", "⣿", "⣀"]), [[(0, 1, "g1")], [(0, 1, "g5")], [(0, 1, "g1")]])

    def test_block_bounds_are_rows_inclusive_and_columns_half_open(self):
        spans = k.frame_spans(["⣿⣿", "⣿⣿", "⣿⣿"], [(0, 1, 0, 1)])
        self.assertEqual(spans, [[(0, 1, "g5"), (1, 2, "g5")], [(0, 1, "g0"), (1, 2, "g5")], [(0, 1, "g5"), (1, 2, "g5")]])

    def test_one_row_block_reads_its_own_dots(self):
        self.assertEqual(k.frame_spans(["⣀"], [(0, 0, 0, 1)]), [[(0, 1, "g1")]])

    def test_one_line_cell_with_two_dot_rows_gives_g3(self):
        # 0x2803 sets left dot rows 0 and 1: count 2 of 4 -> g3.
        self.assertEqual(k.frame_spans(["⠃"]), [[(0, 1, "g3")]])

    def test_one_line_cell_with_dots_only_in_right_column_gives_g3(self):
        # 0x2800 + 0x20 + 0x80: right column rows 2 and 3 only. Counting only the
        # left column would read 0 dot rows (g0), so this pins the either-column rule.
        self.assertEqual(k.frame_spans(["⢠"]), [[(0, 1, "g3")]])

    def test_blank_braille_is_dim(self):
        self.assertEqual(k.frame_spans(["⠀"]), [[(0, 1, "dim")]])

    def test_meter_run(self):
        self.assertEqual(
            k.frame_spans(["■■□□"]),
            [[(0, 1, "g0"), (1, 2, "g2"), (2, 3, "dim"), (3, 4, "dim")]],
        )

    def test_lines_of_different_lengths(self):
        spans = k.frame_spans(["⣿⣿", "⣿"], [(0, 1, 0, 2)])
        self.assertEqual(spans, [[(0, 1, "g5"), (1, 2, "g5")], [(0, 1, "g0")]])


if __name__ == "__main__":
    unittest.main()
