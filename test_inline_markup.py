#!/usr/bin/env python3
"""Tests for inline_markup() — emphasis handling (bold/italic, * and _).

Run:  python3 test_inline_markup.py
"""
import contextlib
import io
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import zlib
from pathlib import Path

import main
from reportlab.platypus import KeepTogether, Paragraph, Preformatted, Table, XPreformatted


class EmojiWrapping(unittest.TestCase):
    def test_arrow_is_recognized_as_an_emoji(self):
        # U+2192 RIGHTWARDS ARROW sits in the Arrows block (U+2190-U+21FF),
        # which is commonly used in generated text ("A -> B") but was missing
        # from EMOJI_RE's ranges, so it fell through to the body font (which
        # lacks the glyph) and rendered as a tofu box.
        self.assertTrue(main.EMOJI_RE.search("→"))

    def test_wrap_emojis_skips_a_registered_font_that_lacks_the_glyph(self):
        # Noto Emoji is registered first (it covers most pictographs) but
        # doesn't ship a glyph for plain arrows like →. Wrapping in it anyway
        # just moves the tofu box into the embedded font instead of fixing
        # it, so wrapping must fall through to the next font that actually
        # has the glyph (Apple Symbols).
        covers = {"MDEmoji": False, "MDEmojiSymbols": True}
        with (
            unittest.mock.patch.object(main, "_get_emoji_fonts", return_value=["MDEmoji", "MDEmojiSymbols"]),
            unittest.mock.patch.object(main, "_font_covers", side_effect=lambda font, cp: covers[font]),
        ):
            wrapped = main._wrap_emojis("send → Aseel")
        self.assertIn('<font name="MDEmojiSymbols">→</font>', wrapped)

    def test_wrap_emojis_leaves_text_unwrapped_when_no_registered_font_covers_it(self):
        with (
            unittest.mock.patch.object(main, "_get_emoji_fonts", return_value=["MDEmoji"]),
            unittest.mock.patch.object(main, "_font_covers", return_value=False),
        ):
            wrapped = main._wrap_emojis("send → Aseel")
        self.assertEqual(wrapped, "send → Aseel")


class CLIOutput(unittest.TestCase):
    def test_output_forms_reach_converter(self):
        for arguments, expected in [
            (["input.md"], None),
            (["input.md", "output file.pdf"], Path("output file.pdf")),
            (["input.md", "exports/"], Path("exports/")),
            (["input.md", "--out", "output.pdf"], Path("output.pdf")),
            (["input.md", "output.pdf", "--black-text"], Path("output.pdf")),
        ]:
            with (
                self.subTest(arguments=arguments),
                unittest.mock.patch.object(sys, "argv", ["markdown-to-pdf", *arguments]),
                unittest.mock.patch.object(main, "convert_markdown_to_pdf") as convert,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main.main()
                self.assertEqual(convert.call_args.args, (Path("input.md"), expected))
                self.assertEqual(convert.call_args.kwargs["black_text"], "--black-text" in arguments)

    def test_duplicate_output_is_an_argument_error(self):
        with (
            unittest.mock.patch.object(sys, "argv", [
                "markdown-to-pdf", "input.md", "first.pdf", "--out", "second.pdf",
            ]),
            unittest.mock.patch.object(main, "convert_markdown_to_pdf") as convert,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as error,
        ):
            main.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("cannot use output together with --out", stderr.getvalue())
        convert.assert_not_called()


class Version(unittest.TestCase):
    def test_version_is_semver(self):
        # __version__ is the single source of truth for the tool's version.
        self.assertTrue(hasattr(main, "__version__"))
        self.assertRegex(main.__version__, r"^\d+\.\d+\.\d+$")

    def test_cli_version_flag(self):
        # --version prints "markdown-to-pdf <version>" and exits 0.
        out = subprocess.run(
            [sys.executable, main.__file__, "--version"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(out.returncode, 0)
        self.assertIn(main.__version__, out.stdout)
        self.assertIn("markdown-to-pdf", out.stdout)

    def test_cli_version_short_alias(self):
        # -v is an alias for --version.
        out = subprocess.run(
            [sys.executable, main.__file__, "-v"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(out.returncode, 0)
        self.assertIn(main.__version__, out.stdout)


class OutputPath(unittest.TestCase):
    def test_output_directory_uses_markdown_filename(self):
        with tempfile.TemporaryDirectory() as output_dir:
            markdown = Path("notes/chapter.md")
            self.assertEqual(
                main.resolve_output_path(markdown, Path(output_dir)),
                Path(output_dir) / "chapter.pdf",
            )


class PdfTitleMetadata(unittest.TestCase):
    """PDF /Title uses the document title, never the output filename.

    Callers may render to a temp name such as prepared.pdf and rename later,
    so the embedded title must come from the first H1, falling back to the
    input stem, matching the footer title resolution.
    """

    def pdf_title(self, path):
        raw = path.read_bytes()
        match = re.search(rb"/Title\s*(\(|<)", raw)
        self.assertIsNotNone(match, "PDF has no /Title entry")
        start = match.end()
        if match.group(1) == b"<":
            end = raw.index(b">", start)
            data = bytes.fromhex(re.sub(rb"\s+", b"", raw[start:end]).decode("ascii"))
        else:
            data = bytearray()
            i = start
            while i < len(raw):
                byte = raw[i : i + 1]
                if byte == b"\\":
                    nxt = raw[i + 1 : i + 2]
                    escapes = {
                        b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b",
                        b"f": b"\f", b"(": b"(", b")": b")", b"\\": b"\\",
                    }
                    if nxt in escapes:
                        data.extend(escapes[nxt])
                        i += 2
                    elif nxt in b"01234567":
                        j = i + 1
                        while j < len(raw) and j < i + 4 and raw[j : j + 1] in b"01234567":
                            j += 1
                        data.append(int(raw[i + 1 : j], 8))
                        i = j
                    else:
                        data.extend(nxt)
                        i += 2
                elif byte == b")":
                    break
                else:
                    data.extend(byte)
                    i += 1
            else:
                self.fail("Unterminated /Title string in PDF")
            data = bytes(data)
        if data.startswith(b"\xfe\xff"):
            return data[2:].decode("utf-16-be")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("latin-1")

    def render_cli(self, root, name, text, output_name="prepared.pdf"):
        source = root / name
        source.write_text(text, encoding="utf-8")
        output = root / output_name
        result = subprocess.run(
            [sys.executable, main.__file__, str(source), "--out", str(output)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(output.exists())
        return output

    def test_pdf_title_uses_first_h1_not_output_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf = self.render_cli(
                Path(directory), "input-name.md",
                "# Quarterly Planning Guide\n\nBody text.\n",
            )
            self.assertEqual(self.pdf_title(pdf), "Quarterly Planning Guide")

    def test_pdf_title_falls_back_to_input_stem_not_output_stem(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf = self.render_cli(
                Path(directory), "quarterly-notes.md",
                "## Section Only\n\nBody text without an H1.\n",
            )
            self.assertEqual(self.pdf_title(pdf), "quarterly-notes")

    def test_pdf_title_strips_inline_markup_from_h1(self):
        with tempfile.TemporaryDirectory() as directory:
            pdf = self.render_cli(
                Path(directory), "input-name.md",
                "# **Quarterly** Planning Guide\n\nBody text.\n",
            )
            self.assertEqual(self.pdf_title(pdf), "Quarterly Planning Guide")


class UnderscoreEmphasis(unittest.TestCase):
    def test_underscore_italic(self):
        self.assertEqual(main.inline_markup("_italic_"), "<i>italic</i>")

    def test_underscore_bold(self):
        self.assertEqual(main.inline_markup("__bold__"), "<b>bold</b>")

    def test_underscore_italic_midsentence(self):
        self.assertEqual(
            main.inline_markup("a _mix_ here"), "a <i>mix</i> here"
        )

    def test_underscore_emphasis_with_punctuation_boundary(self):
        # parens are non-word chars, so emphasis still fires
        self.assertEqual(main.inline_markup("(_note_)"), "(<i>note</i>)")

    def test_bold_before_italic(self):
        self.assertEqual(
            main.inline_markup("__b__ and _i_"), "<b>b</b> and <i>i</i>"
        )


class UnderscoreLeftLiteral(unittest.TestCase):
    """Intraword underscores must NOT become emphasis."""

    def test_snake_case(self):
        self.assertEqual(main.inline_markup("snake_case"), "snake_case")

    def test_snake_case_multi(self):
        self.assertEqual(
            main.inline_markup("snake_case_word"), "snake_case_word"
        )

    def test_filename(self):
        self.assertEqual(main.inline_markup("file_name.py"), "file_name.py")

    def test_leading_space_not_emphasis(self):
        # CommonMark: "_ x _" (space after opener) is not emphasis
        self.assertEqual(main.inline_markup("_ x _"), "_ x _")


class AsteriskStillWorks(unittest.TestCase):
    def test_nested_emphasis_closes_in_order(self):
        cases = [
            ("**active performance, with noise *amplification up to +20.4 dB***",
             "<b>active performance, with noise <i>amplification up to +20.4 dB</i></b>"),
            ("*outer **inner***", "<i>outer <b>inner</b></i>"),
            ("***both***", "<i><b>both</b></i>"),
            ("**outer *inner* end**", "<b>outer <i>inner</i> end</b>"),
            ("__outer _inner___", "<b>outer <i>inner</i></b>"),
            ("_outer __inner___", "<i>outer <b>inner</b></i>"),
            ("**outer _inner_ end**", "<b>outer <i>inner</i> end</b>"),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                rendered = main.inline_markup(source)
                self.assertEqual(rendered, expected)
                Paragraph(rendered, main.make_styles()["body"])

    def test_unmatched_and_crossed_emphasis_stays_parseable(self):
        for source in ("**unclosed", "*unclosed", "**bold _crossed** italic_",
                       "_italic **crossed_ bold**", "plain * text *"):
            with self.subTest(source=source):
                Paragraph(main.inline_markup(source), main.make_styles()["body"])

    def test_asterisk_italic(self):
        self.assertEqual(main.inline_markup("*italic*"), "<i>italic</i>")

    def test_asterisk_bold(self):
        self.assertEqual(main.inline_markup("**bold**"), "<b>bold</b>")

    def test_mixed_underscore_and_asterisk(self):
        self.assertEqual(
            main.inline_markup("a _u_ and *s*"), "a <i>u</i> and <i>s</i>"
        )


class CodeSpansProtectUnderscores(unittest.TestCase):
    def test_underscores_in_code_are_literal(self):
        out = main.inline_markup("`a_b_c`")
        # underscores inside code must NOT be italicized
        self.assertNotIn("<i>", out)
        self.assertIn("a_b_c", out)

    def test_code_span_next_to_emphasis(self):
        out = main.inline_markup("`snake_case` and _yes_")
        self.assertIn("snake_case", out)
        self.assertIn("<i>yes</i>", out)
        # the code-span underscores stayed literal
        self.assertNotIn("<i>snake", out)


class Links(unittest.TestCase):
    def test_external_link_becomes_anchor(self):
        out = main.inline_markup("[Devex](https://www.devex.com)")
        self.assertIn('href="https://www.devex.com"', out)
        self.assertIn("<a ", out)
        self.assertIn('underline="0">Devex</a>', out)

    def test_mailto_kept(self):
        out = main.inline_markup("[mail me](mailto:a@b.com)")
        self.assertIn('href="mailto:a@b.com"', out)

    def test_anchor_kept(self):
        out = main.inline_markup("[jump](#section)")
        self.assertIn('href="#section"', out)

    def test_local_file_resolved_to_absolute_file_uri(self):
        import pathlib

        base = "/tmp/songs"
        expected = (pathlib.Path(base) / "song-list.md").resolve().as_uri()
        out = main.inline_markup("[notes](song-list.md)", base_dir=base)
        self.assertIn(f'href="{expected}"', out)
        self.assertTrue(expected.startswith("file://"))

    def test_resolve_href_percent_encodes_spaces(self):
        # _resolve_href is the pure helper; a nonexistent base won't hit symlinks
        got = main._resolve_href("my file.pdf", "/nonexistent-base-xyz")
        self.assertEqual(got, "file:///nonexistent-base-xyz/my%20file.pdf")

    def test_resolve_href_passes_external_through(self):
        self.assertEqual(
            main._resolve_href("https://x.com/a?b=1&c=2", "/base"),
            "https://x.com/a?b=1&c=2",
        )

    def test_no_basedir_leaves_relative_href(self):
        # global base dir is None in unit tests → relative path preserved
        main._LINK_BASE_DIR = None
        out = main.inline_markup("[notes](song-list.md)")
        self.assertIn('href="song-list.md"', out)

    def test_plain_brackets_are_not_a_link(self):
        self.assertEqual(main.inline_markup("[just brackets]"), "[just brackets]")

    def test_link_text_emphasis_still_processed(self):
        out = main.inline_markup("[**bold**](https://x.com)")
        self.assertIn("<b>bold</b>", out)

    def test_code_formatted_link_label_is_clickable_code(self):
        base = str(Path.cwd())
        target = (Path(base) / "docs/design.md").as_uri()
        out = main.inline_markup("[`docs/design.md`](docs/design.md)", base_dir=base)
        cell = Paragraph(out, main.make_styles()["body"])
        self.assertEqual(cell.getPlainText(), "docs/design.md")
        self.assertNotIn("\x01", out)
        code = cell.frags[0]
        self.assertEqual(code.fontName, main.CODE_FONT)
        self.assertLess(code.fontSize, cell.style.fontSize)
        self.assertIn(target, [href for _, href in code.link])

    def test_linked_and_unlinked_code_spans_keep_their_own_text(self):
        out = main.inline_markup(
            "`before` [`first.md`](https://example.com/first) "
            "and [`second.md`](https://example.com/second) `after`"
        )
        cell = Paragraph(out, main.make_styles()["body"])
        self.assertEqual(cell.getPlainText(), "before first.md and second.md after")
        self.assertNotRegex(out, r"[\x01\x02]")

    def test_code_in_link_labels_stays_literal_and_escaped(self):
        out = main.inline_markup(
            "[**Use** ``a_b <T> & `x` *literal*``](https://example.com)"
        )
        cell = Paragraph(out, main.make_styles()["body"])
        self.assertEqual(cell.getPlainText(), "Use a_b <T> & `x` *literal*")
        self.assertIn("<b>Use</b>", out)
        self.assertIn("&lt;T&gt; &amp;", out)
        self.assertNotIn("<i>", out)

    def test_underscore_in_href_not_italicized(self):
        out = main.inline_markup("[a](song_list.md)", base_dir="/d")
        self.assertNotIn("<i>", out)
        self.assertIn("song_list.md", out)

    def test_black_text_mode_makes_links_black(self):
        main._BLACK_TEXT = True
        try:
            out = main.inline_markup("[article](https://example.com/article)")
        finally:
            main._BLACK_TEXT = False
        self.assertIn('color="0x000000"', out)

    def test_links_are_clickable_without_underlines(self):
        out = main.inline_markup("[article](https://example.com/article)")
        self.assertIn('href="https://example.com/article"', out)
        self.assertIn('underline="0"', out)
        self.assertNotIn("<u>", out)


class InternalAnchors(unittest.TestCase):
    def test_heading_slug_matches_github_style(self):
        self.assertEqual(main.heading_slug("9. Status by part"), "9-status-by-part")
        self.assertEqual(main.heading_slug("4.6 The `brain` command"), "46-the-brain-command")
        self.assertEqual(main.heading_slug("Hello, World! (v2)"), "hello-world-v2")
        self.assertEqual(
            main.heading_slug("**Bold** and [linked](https://example.com)"),
            "bold-and-linked",
        )

    def test_valid_heading_anchor_converts_and_points_to_target_page(self):
        filler = "\n\n".join(f"Paragraph {i}. " + ("word " * 40) for i in range(18))
        md = (
            "# Document title\n\n"
            "> See [section 9](#9-status-by-part) below.\n\n"
            f"{filler}\n\n"
            "## 9. Status by part\n\n"
            "Everything is tracked here.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "doc.md"
            out = Path(d) / "doc.pdf"
            src.write_text(md, encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                main.convert_markdown_to_pdf(src, out, density="compact")
            self.assertEqual(stderr.getvalue(), "")
            raw = out.read_bytes().decode("latin-1", "replace")
            kids_match = re.search(r"/Kids \[\s*([^\]]+)\]", raw)
            self.assertIsNotNone(kids_match)
            page_refs = re.findall(r"\d+ \d+ R", kids_match.group(1))
            self.assertGreaterEqual(len(page_refs), 2)
            dest_match = re.search(r"/Dest \[\s*(\d+ \d+ R)\s+/XYZ", raw)
            self.assertIsNotNone(dest_match)
            self.assertNotEqual(dest_match.group(1), page_refs[0])
            self.assertIn(dest_match.group(1), page_refs[1:])

    def test_duplicate_headings_get_numbered_anchors(self):
        md = (
            "# Title\n\n"
            "First [summary](#summary) and second [summary](#summary-1).\n\n"
            "## Summary\n\nOne.\n\n"
            "## Summary\n\nTwo.\n"
        )
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "dup.md"
            out = Path(d) / "dup.pdf"
            src.write_text(md, encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                main.convert_markdown_to_pdf(src, out)
            self.assertEqual(stderr.getvalue(), "")
            self.assertTrue(out.exists())

    def test_unresolved_anchors_warn_and_render_without_failing(self):
        md = (
            "# Title\n\n"
            "Broken [missing section](#does-not-exist), "
            "empty [blank](#), and "
            "explicit [doc link](document:missing-target).\n\n"
            "| Col |\n"
            "| --- |\n"
            "| [in table](#also-missing) |\n"
        )
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "broken.md"
            out = Path(d) / "broken.pdf"
            src.write_text(md, encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                main.convert_markdown_to_pdf(src, out)
            self.assertTrue(out.exists())
            warnings = stderr.getvalue()
            self.assertIn("warning:", warnings)
            self.assertIn("#does-not-exist", warnings)
            self.assertIn("#also-missing", warnings)
            self.assertIn("document:missing-target", warnings)
            with contextlib.redirect_stderr(io.StringIO()):
                story = main.parse_markdown(md)
            plain = " ".join(p.getPlainText() for f in story for p in _paragraphs(f))
            self.assertIn("missing section", plain)
            self.assertIn("in table", plain)


class TableRowParsing(unittest.TestCase):
    def test_plain_row_splits_on_pipes(self):
        self.assertEqual(
            main._parse_table_row("| 1 | Article | Publication |"),
            ["1", "Article", "Publication"],
        )

    def test_escaped_pipe_stays_inside_its_cell(self):
        # A title like "Opinion | Three minutes on Sudan" is escaped `\|` in
        # GFM. It must NOT split the cell into two (which would shift every
        # later cell right and invent a phantom column).
        self.assertEqual(
            main._parse_table_row(r"| 4 | Opinion \| Three minutes on Sudan | TNH |"),
            ["4", "Opinion | Three minutes on Sudan", "TNH"],
        )

    def test_escaped_pipe_inside_a_link_label(self):
        row = main._parse_table_row(
            r"| 4 | [Opinion \| Three minutes](https://x.org/a) | TNH |"
        )
        self.assertEqual(
            row, ["4", "[Opinion | Three minutes](https://x.org/a)", "TNH"]
        )

    def test_escaped_backslash_before_a_real_separator(self):
        # `\\` is a literal backslash; the pipe after it still separates.
        self.assertEqual(main._parse_table_row(r"| a\\ | b |"), ["a\\", "b"])

    def test_separator_row_with_escaped_pipe_is_not_a_separator(self):
        self.assertFalse(main._is_table_separator(r"| --- \| --- |"))

    def test_alignments_unaffected_by_escaping(self):
        self.assertEqual(
            main._parse_table_alignments("| ---: | --- | :---: |"),
            ["RIGHT", "LEFT", "CENTER"],
        )


class ColumnWidths(unittest.TestCase):
    def test_narrow_column_stays_narrow(self):
        # A `#` column of single digits must not eat a third of the table.
        widths = main.fit_column_widths([10, 40, 30], [20, 300, 120], 500)
        self.assertLess(widths[0], 40)
        self.assertGreater(widths[1], widths[2])

    def test_widths_always_fill_the_available_space(self):
        for mins, maxs in (
            ([10, 40, 30], [20, 300, 120]),
            ([10, 40, 30], [20, 900, 400]),
            ([200, 300, 250], [400, 600, 500]),
            ([5], [9]),
        ):
            widths = main.fit_column_widths(mins, maxs, 500)
            self.assertAlmostEqual(sum(widths), 500, places=6)

    def test_content_that_fits_keeps_its_proportions(self):
        widths = main.fit_column_widths([10, 40], [100, 300], 400)
        self.assertAlmostEqual(widths[0], 100, places=6)
        self.assertAlmostEqual(widths[1], 300, places=6)

    def test_overflow_shrinks_toward_the_minimum_width(self):
        widths = main.fit_column_widths([20, 100], [40, 800], 300)
        # Every column keeps at least its longest-word width when there is room.
        self.assertGreaterEqual(widths[0], 20)
        self.assertGreaterEqual(widths[1], 100)
        # The greedy column absorbs almost all of the shortfall.
        self.assertLess(widths[0], 40)
        self.assertGreater(widths[1], 200)

    def test_impossible_minimums_split_proportionally(self):
        widths = main.fit_column_widths([100, 300], [150, 400], 200)
        self.assertAlmostEqual(sum(widths), 200, places=6)
        self.assertGreater(widths[1], widths[0])

    def test_no_columns_yields_no_widths(self):
        self.assertEqual(main.fit_column_widths([], [], 500), [])

    def test_zero_content_falls_back_to_equal_columns(self):
        self.assertEqual(main.fit_column_widths([0, 0], [0, 0], 400), [200, 200])

    def test_narrow_column_never_shrinks_below_the_floor(self):
        # A `#` column beside four columns whose longest unbreakable token is a
        # long file path. The minimums cannot all fit, so widths are shared out
        # in proportion; without a floor the `#` column gets ~7pt, which is less
        # than the 16pt of cell padding, and ReportLab is handed a negative
        # available width and raises.
        mins = [22.0] + [416.0] * 4
        maxs = [24.0] + [4016.0] * 4
        widths = main.fit_column_widths(mins, maxs, 522.0, floor=22.0)
        for width in widths:
            self.assertGreaterEqual(width, 22.0)

    def test_flooring_still_fills_the_available_space(self):
        widths = main.fit_column_widths(
            [22.0] + [416.0] * 4, [24.0] + [4016.0] * 4, 522.0, floor=22.0
        )
        self.assertAlmostEqual(sum(widths), 522.0, places=6)

    def test_floor_is_opt_in_and_defaults_to_off(self):
        # Without a floor the three original branches are untouched.
        self.assertEqual(main.fit_column_widths([0, 0], [0, 0], 400), [200, 200])
        widths = main.fit_column_widths([10, 40], [100, 300], 400)
        self.assertAlmostEqual(widths[0], 100, places=6)

    def test_floor_wider_than_the_page_still_returns_usable_widths(self):
        # More columns than the text block can seat. There is no width that both
        # fits the page and clears the padding, so every column gets the floor
        # and the table overflows visibly rather than crashing.
        widths = main.fit_column_widths([50.0] * 40, [80.0] * 40, 522.0, floor=22.0)
        self.assertEqual(len(widths), 40)
        for width in widths:
            self.assertGreaterEqual(width, 22.0)


class TableRendering(unittest.TestCase):
    def _widths(self, header, rows, alignments):
        styles = main.make_styles()
        table = main.render_table(header, rows, alignments, styles)
        return table._argW

    def test_index_column_is_sized_to_its_digits(self):
        header = ["#", "Article", "Publication"]
        rows = [
            ["1", "Exclusive: WFP to extend Palantir contract despite concerns", "FRANCE 24"],
            ["2", "Deep dive: the organizations still hiring in global development", "Devex Newswire"],
        ]
        widths = self._widths(header, rows, ["RIGHT", "LEFT", "LEFT"])
        available = main.CONTENT_WIDTH
        self.assertAlmostEqual(sum(widths), available, places=4)
        # The `#` column holds one digit; it should be by far the narrowest.
        self.assertLess(widths[0], available / 8)
        self.assertGreater(widths[1], widths[2])

    def test_ragged_rows_are_padded_not_widened(self):
        widths = self._widths(["A", "B"], [["only one cell"]], ["LEFT", "LEFT"])
        self.assertEqual(len(widths), 2)

    def test_long_unbreakable_tokens_never_starve_a_narrow_column(self):
        # The regression: a one-character `#` column beside four columns whose
        # longest words are long file paths. Every column must leave room for
        # its own 16pt of padding, or ReportLab raises "negative availWidth".
        header = ["#", "Assumption", "Falsifier", "If falsified", "Owner"]
        path = "shared/models/queries/StructuredQuery/sqlToStructuredQuery.ts:118"
        rows = [
            [
                str(n),
                f"An assumption naming {path} and {path}",
                f"Falsified when {path} reports dialectArtefactSuspected",
                f"Cancel the phase described in {path}",
                f"{path}",
            ]
            for n in range(1, 9)
        ]
        widths = self._widths(header, rows, ["LEFT"] * 5)
        available = main.CONTENT_WIDTH
        self.assertAlmostEqual(sum(widths), available, places=4)
        for width in widths:
            self.assertGreater(width, 16.0)

    def test_a_table_of_long_paths_actually_renders(self):
        # End to end through ReportLab: the table that used to raise must wrap.
        header = ["#", "Assumption", "Falsifier", "If falsified", "Owner"]
        path = "shared/models/queries/StructuredQuery/sqlToStructuredQuery.ts:118"
        rows = [[str(n), path, path, path, path] for n in range(1, 9)]
        styles = main.make_styles()
        table = main.render_table(header, rows, ["LEFT"] * 5, styles)
        available = main.PAGE_WIDTH - main.LEFT_MARGIN - main.RIGHT_MARGIN
        table.wrap(available, main.PAGE_HEIGHT)


class AdaptiveTables(unittest.TestCase):
    def render(self, header, rows):
        return main.render_table(header, rows, ["LEFT"] * len(header), main.make_styles())

    def lines(self, cell, width):
        # Measure a fresh paragraph: ReportLab mutates fragments during wrapping.
        p = Paragraph(cell.text, cell.style)
        p.wrap(width - 16, main.CONTENT_HEIGHT)
        return p, p.blPara.lines

    def test_balances_prose_before_reducing_font(self):
        table = self.render(["#", "Description", "Notes"], [[
            "1", "A detailed explanation with several ordinary words " * 12,
            "Short useful notes about this item",
        ]])
        self.assertEqual(table._cellvalues[1][1].style.fontSize, 10.5)
        for cell, width in zip(table._cellvalues[1][1:], table._argW[1:]):
            p, lines = self.lines(cell, width)
            self.assertGreaterEqual(len(p.getPlainText().split()) / len(lines), 2)

    def test_retries_at_smaller_font_and_keeps_shared_styles_unchanged(self):
        styles = main.make_styles()
        table = main.render_table(["Label"] * 6, [["ordinary words"] * 6], ["LEFT"] * 6, styles)
        self.assertLess(table._cellvalues[1][0].style.fontSize, 10.5)
        self.assertGreaterEqual(table._cellvalues[1][0].style.fontSize, 8)
        for cell, width in zip(table._cellvalues[1], table._argW):
            _, lines = self.lines(cell, width)
            self.assertEqual(len(lines), 1)
        self.assertEqual(styles["table_cell"].fontSize, 10.5)
        self.assertEqual(styles["body"].fontSize, 10.5)

    def test_dense_table_stops_at_readable_floor_without_splitting_words(self):
        table = self.render(["Category", "Details", "Quality", "Text/UI", "Duration", "Cost", "Maturity"], [[
            "Programmatic / video-as-code (Canvas, Templater/nexrender/Plainly)",
            "Deterministic motion graphics from code/templates",
            "Whatever you author; exact and repeatable",
            "Exact: text is a first-class layer with no glyph garbling " * 5,
            "Yes: arbitrary duration for generated videos",
            "A few pennies per rendered minute claimed on a standard service " * 5,
            "Mature rendering; code generation needs careful review",
        ]])
        self.assertEqual(table._cellvalues[1][0].style.fontSize, 8)
        self.assertEqual(table._cellvalues[1][0].style.leading, 12)
        self.assertAlmostEqual(sum(table._argW), main.CONTENT_WIDTH)
        for row in table._cellvalues:
            for cell, width in zip(row, table._argW):
                p, lines = self.lines(cell, width)
                self.assertEqual(p._splitLongWordCount, 0)
                for line in lines:
                    remaining = line[0] if p.blPara.kind == 0 else line.extraSpace
                    self.assertGreaterEqual(remaining, -0.01)

    def test_headers_never_split_short_words_even_with_soft_hyphens(self):
        table = self.render(["Qua\u00adlity", "Text/UI", "Category", "Status", "Owner", "Cost", "Summary"],
                            [["Ordinary words repeated here " * 5] * 7])
        for cell, width in zip(table._cellvalues[0], table._argW):
            p, _ = self.lines(cell, width)
            self.assertEqual(p._splitLongWordCount, 0)
            self.assertEqual(p._hyphenations, 0)

    def test_long_rows_paginate_with_repeated_headers(self):
        markers = [f"item{n:04d}" for n in range(600)]
        table = self.render(["Label", "Description"], [["Entry", " ".join(markers)]])
        from reportlab.platypus import SimpleDocTemplate
        stream = io.BytesIO()
        SimpleDocTemplate(stream, pagesize=(main.PAGE_WIDTH, main.PAGE_HEIGHT), pageCompression=0).build([table])
        pdf = stream.getvalue()
        pages = len(re.findall(rb"/Type /Page\b", pdf))
        self.assertGreater(pages, 1)
        self.assertEqual(pdf.count(b"(Description)"), pages)
        for marker in markers:
            self.assertEqual(pdf.count(marker.encode()), 1)

    def test_styled_cells_preserve_links_and_readable_code(self):
        table = self.render(["Label"] * 6, [[
            "**ordinary words** with `some/path` and [text/UI](https://example.com/a/b)"
        ] * 6])
        for cell, width in zip(table._cellvalues[1], table._argW):
            self.assertIn('https://example.com/a/b', cell.text)
            self.assertEqual(cell.getPlainText().replace("/ ", "/"),
                             "ordinary words with some/path and text/UI")
            for frag in cell.frags:
                if getattr(frag, "text", "").strip():
                    self.assertGreaterEqual(frag.fontSize, 8)
            p, lines = self.lines(cell, width)
            self.assertEqual(p._splitLongWordCount, 0)
            self.assertTrue(all(line.extraSpace >= -0.01 for line in lines))

    def test_font_adjustment_does_not_rewrite_literal_code(self):
        table = self.render(["Example"], [['`size="-2"`']])
        self.assertEqual(table._cellvalues[1][0].getPlainText(), 'size="-2"')

    def test_a_normal_row_moves_whole_to_the_next_page(self):
        table = self.render(["Label", "Description"], [["Entry", "Ordinary words for this row. " * 20]])
        table.wrap(main.CONTENT_WIDTH, main.CONTENT_HEIGHT)
        # There is room for the header and a few lines, but the entire row can
        # fit on a fresh page. Do not repeat the header halfway down this one.
        self.assertEqual(table.split(main.CONTENT_WIDTH, 80), [])


class Styles(unittest.TestCase):
    def test_black_text_mode_makes_every_style_black(self):
        styles = main.make_styles(black_text=True)
        for style in styles.values():
            self.assertEqual(style.textColor, main.BLACK)


class BulletGlyphIsExtractable(unittest.TestCase):
    """A list bullet must survive copy/paste and text extraction.

    ReportLab's WinAnsi table follows Adobe in mapping every unused code above
    40 to `bullet`, and picks the lowest such code (127) when encoding U+2022.
    Extractors implement the strict table instead, where 127 is undefined, so
    the bullet comes back as `(cid:127)` or vanishes. Encoding it at 149 — the
    one code the strict table also calls `bullet` — makes every reader agree.
    """

    def _font(self):
        from reportlab.pdfbase import pdfmetrics

        return pdfmetrics.getFont(main.BULLET_FONT)

    def test_bullet_encodes_to_the_unambiguous_winansi_code(self):
        self.assertEqual("•".encode(self._font().encName), b"\x95")

    def test_the_ambiguous_bullet_aliases_are_left_undefined(self):
        vector = self._font().encoding.vector
        self.assertEqual(vector[149], "bullet")
        for code in (127, 129, 141, 143, 144, 157):
            self.assertIsNone(vector[code])

    def test_ordinary_characters_still_encode_as_winansi(self):
        encoding = self._font().encName
        self.assertEqual("Grill the plan".encode(encoding), b"Grill the plan")
        self.assertEqual("café — naïve".encode(encoding), "café — naïve".encode("WinAnsiEncoding"))

    def test_unordered_lists_render_with_the_bullet_safe_font(self):
        story = []
        buffer = [("unordered", "alpha", None, None), ("unordered", "beta", None, None)]
        main.flush_bullets(buffer, story, main.make_styles())
        self.assertEqual(story[0]._bulletFontName, main.BULLET_FONT)

    def test_ordered_lists_are_unaffected(self):
        story = []
        buffer = [("ordered", "alpha", None, None)]
        main.flush_bullets(buffer, story, main.make_styles())
        self.assertEqual(story[0]._bulletType, "1")


def _item_texts(list_flowable):
    """The rendered text of each ListItem in a ReportLab ListFlowable."""
    texts = []
    for item in list_flowable._content:
        content = item._content[0] if hasattr(item, "_content") else item
        texts.append(content.text)
    return texts


class SoftLineBreaksInLists(unittest.TestCase):
    """A wrapped list item is one item, not an item plus a paragraph.

    In Markdown a single newline inside a list item is a soft break: it exists
    so the source can be wrapped at a sane column, and it folds into a space.
    Splitting on it turns every wrapped bullet into its own one-item list with
    an orphaned paragraph after it.
    """

    def test_wrapped_bullet_stays_one_item(self):
        story = main.parse_markdown(
            "- **Choice one.** Rejected:\n"
            "  the alternative, because reasons.\n"
            "- **Choice two.** Kept.\n"
        )
        lists = [f for f in story if type(f).__name__ == "ListFlowable"]
        self.assertEqual(len(lists), 1)
        self.assertEqual(
            _item_texts(lists[0]),
            [
                "<b>Choice one.</b> Rejected: the alternative, because reasons.",
                "<b>Choice two.</b> Kept.",
            ],
        )

    def test_wrapped_bullet_emits_no_stray_paragraph(self):
        story = main.parse_markdown("- one\n  continued\n")
        self.assertEqual([type(f).__name__ for f in story], ["ListFlowable"])

    def test_wrapped_ordered_item_stays_one_item(self):
        story = main.parse_markdown(
            "1. First item that wraps\n"
            "   onto a second line.\n"
            "2. Second item.\n"
        )
        lists = [f for f in story if type(f).__name__ == "ListFlowable"]
        self.assertEqual(len(lists), 1)
        self.assertEqual(
            _item_texts(lists[0]),
            ["First item that wraps onto a second line.", "Second item."],
        )

    def test_unindented_continuation_also_joins(self):
        # CommonMark lazy continuation: the continuation need not be indented.
        story = main.parse_markdown("- one\ncontinued\n")
        lists = [f for f in story if type(f).__name__ == "ListFlowable"]
        self.assertEqual(_item_texts(lists[0]), ["one continued"])

    def test_three_continuation_lines_all_join(self):
        story = main.parse_markdown("- a\n  b\n  c\n  d\n")
        lists = [f for f in story if type(f).__name__ == "ListFlowable"]
        self.assertEqual(_item_texts(lists[0]), ["a b c d"])

    def test_blank_line_ends_the_list(self):
        story = main.parse_markdown("- one\n\nA new paragraph.\n")
        self.assertEqual(
            [type(f).__name__ for f in story], ["ListFlowable", "Paragraph"]
        )

    def test_a_heading_ends_the_list(self):
        story = main.parse_markdown("- one\n## Heading\n")
        self.assertEqual(
            [type(f).__name__ for f in story], ["ListFlowable", "Paragraph"]
        )
        self.assertEqual(story[1].text, "Heading")

    def test_a_fence_ends_the_list(self):
        story = main.parse_markdown("- one\n```\ncode\n```\n")
        self.assertEqual([type(f).__name__ for f in story], ["ListFlowable", "Table"])

    def test_a_table_ends_the_list(self):
        story = main.parse_markdown("- one\n| a | b |\n| --- | --- |\n| 1 | 2 |\n")
        self.assertEqual(len(story), 2)
        self.assertIsInstance(story[0], main.ListFlowable)
        self.assertIsInstance(story[1], main.Table)

    def test_a_blockquote_ends_the_list(self):
        story = main.parse_markdown("- one\n> quoted\n")
        self.assertEqual([type(f).__name__ for f in story], ["ListFlowable", "Table"])


class HardLineBreaks(unittest.TestCase):
    """Two trailing spaces, or a trailing backslash, is the only real break."""

    def test_two_trailing_spaces_break_the_line(self):
        story = main.parse_markdown("alpha  \nbeta\n")
        self.assertEqual(story[0].text, "alpha<br/>beta")

    def test_more_than_two_trailing_spaces_still_break(self):
        story = main.parse_markdown("alpha    \nbeta\n")
        self.assertEqual(story[0].text, "alpha<br/>beta")

    def test_trailing_backslash_breaks_the_line(self):
        story = main.parse_markdown("alpha\\\nbeta\n")
        self.assertEqual(story[0].text, "alpha<br/>beta")

    def test_single_newline_is_a_space(self):
        story = main.parse_markdown("alpha\nbeta\n")
        self.assertEqual(story[0].text, "alpha beta")

    def test_one_trailing_space_is_not_a_break(self):
        story = main.parse_markdown("alpha \nbeta\n")
        self.assertEqual(story[0].text, "alpha beta")

    def test_last_line_of_a_paragraph_never_breaks(self):
        story = main.parse_markdown("alpha  \n")
        self.assertEqual(story[0].text, "alpha")

    def test_hard_break_inside_a_bullet(self):
        story = main.parse_markdown("- alpha  \n  beta\n")
        lists = [f for f in story if type(f).__name__ == "ListFlowable"]
        self.assertEqual(_item_texts(lists[0]), ["alpha<br/>beta"])


def _code_cell(source, language, *, black_text=False):
    """The single flowable inside the table a fenced code block renders to."""
    table = main.code_block(
        source, language, main.make_styles()["code"], black_text=black_text
    )
    return table._cellvalues[0][0]


class CodeBlockPagination(unittest.TestCase):
    def _render(self, source, *, black_text=False):
        # Keep content streams readable so we can check that pagination neither
        # drops nor duplicates source text, without a PDF-reader dependency.
        canvas_type = main.NumberedCanvas

        def uncompressed_canvas(*args, **kwargs):
            canvas = canvas_type(*args, **kwargs)
            canvas.setPageCompression(0)
            return canvas

        with tempfile.TemporaryDirectory() as directory:
            markdown = Path(directory) / "long-code.md"
            markdown.write_text(source, encoding="utf-8")
            with unittest.mock.patch.object(main, "NumberedCanvas", uncompressed_canvas):
                pdf = main.convert_markdown_to_pdf(markdown, black_text=black_text)
            return pdf.read_bytes()

    def test_long_fences_preserve_every_line_across_pages(self):
        lines = [f'print("line_{n:03d}", {n})' for n in range(120)]
        for info, black_text in [
            ("", False), ("python", False), ("python", True),
            ("unknown-language", False), ("python {2-5}", False),
        ]:
            with self.subTest(info=info, black_text=black_text):
                pdf = self._render(
                    f"```{info}\n" + "\n".join(lines) + "\n```\n",
                    black_text=black_text,
                )
                self.assertGreater(len(re.findall(rb"/Type /Page\b", pdf)), 1)
                for n in range(120):
                    self.assertEqual(pdf.count(f"line_{n:03d}".encode()), 1)

    def test_one_wrapped_source_line_can_span_pages(self):
        for info in ("", "python"):
            with self.subTest(info=info):
                # Each marker fits on one physical line even after wrapping.
                source = " ".join(f"item_{n:04d}" for n in range(1000))
                pdf = self._render(f"```{info}\n{source}\n```\n")
                self.assertGreater(len(re.findall(rb"/Type /Page\b", pdf)), 1)
                for n in range(1000):
                    self.assertEqual(pdf.count(f"item_{n:04d}".encode()), 1)


class SyntaxHighlighting(unittest.TestCase):
    """A tagged fence is colored per token; an untagged one stays plain.

    Highlighting degrades silently when Pygments is missing, so the dependency
    itself is asserted: without it every fence renders plain and no test that
    only checked the fallback would notice.
    """

    def test_pygments_is_installed(self):
        self.assertTrue(
            main._PYGMENTS_AVAILABLE,
            "pygments must be installed for highlighting; see requirements.txt",
        )

    def test_typescript_is_highlighted(self):
        cell = _code_cell(["const x: number = 1;"], "typescript")
        self.assertEqual(type(cell).__name__, "XPreformatted")
        self.assertIn("<font color=", cell.text)

    def test_python_is_highlighted(self):
        cell = _code_cell(["def f(x):", "    return x + 1"], "python")
        self.assertEqual(type(cell).__name__, "XPreformatted")
        self.assertIn("<font color=", cell.text)

    def _visible(self, markup):
        """The text a reader sees, with markup stripped and entities restored."""
        text = re.sub(r"<[^>]+>", "", markup)
        for entity, char in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):
            text = text.replace(entity, char)
        return text

    def test_highlighting_loses_no_source(self):
        # The guard for the whole bug class: reportlab's own pygments2xpre
        # collapses every span between the first and last on a line, so
        # `const x: number = 1;` came back as `const ;`. Exact equality is the
        # only assertion that catches a silently dropped token.
        source = "const x: number = 1;"
        self.assertEqual(self._visible(main.highlight_to_xpre(source, "typescript")), source)

    def test_highlighting_loses_no_source_across_lines(self):
        source = "function f(a: string): void {\n  return;\n}"
        self.assertEqual(self._visible(main.highlight_to_xpre(source, "typescript")), source)

    def test_highlighting_adds_no_trailing_blank_line(self):
        self.assertFalse(main.highlight_to_xpre("const x = 1;", "typescript").endswith("\n"))

    def test_highlighting_escapes_markup_characters(self):
        # `<` and `&` must reach the PDF as text, not as reportlab markup.
        markup = main.highlight_to_xpre("if (a < b && c > d) {}", "typescript")
        self.assertIn("&lt;", markup)
        self.assertIn("&amp;", markup)
        self.assertEqual(self._visible(markup), "if (a < b && c > d) {}")

    def test_an_untagged_fence_is_plain(self):
        cell = _code_cell(["just text"], "")
        self.assertEqual(type(cell).__name__, "Preformatted")

    def test_an_unknown_language_falls_back_to_plain(self):
        cell = _code_cell(["whatever"], "not-a-real-language")
        self.assertEqual(type(cell).__name__, "Preformatted")

    def test_black_text_mode_is_plain(self):
        # Printable-black mode wants no color anywhere, including code.
        cell = _code_cell(["const x = 1;"], "typescript", black_text=True)
        self.assertEqual(type(cell).__name__, "Preformatted")

    def test_a_tagged_fence_survives_the_full_parse(self):
        story = main.parse_markdown("```typescript\nconst x: number = 1;\n```\n")
        self.assertEqual(len(story), 1)
        cell = story[0]._cellvalues[0][0]
        self.assertEqual(type(cell).__name__, "XPreformatted")


def _write_test_png(path: Path, width: int, height: int) -> None:
    """Write a solid RGB PNG using only the standard library."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", checksum)
        )

    row = b"\x00" + (b"\x33\x66\x99" * width)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * height))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


class LocalImages(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_directory.name)
        self.markdown_directory = self.root / "guide"
        self.assets_directory = self.markdown_directory / "assets"
        self.assets_directory.mkdir(parents=True)
        self.image_path = self.assets_directory / "screenshot.png"
        _write_test_png(self.image_path, 1000, 500)

    def tearDown(self):
        main._LINK_BASE_DIR = None
        self.temp_directory.cleanup()

    def parse(self, markdown: str):
        main._LINK_BASE_DIR = str(self.markdown_directory)
        return main.parse_markdown(markdown)

    def test_a_local_image_becomes_an_image_flowable(self):
        story = self.parse("![Screenshot](assets/screenshot.png)\n")

        self.assertEqual([type(item).__name__ for item in story], ["Image"])
        self.assertEqual(
            Path(story[0].filename).resolve(), self.image_path.resolve()
        )

    def test_a_local_image_preserves_ratio_and_fits_the_page(self):
        image = main.local_image_block(
            "assets/screenshot.png", str(self.markdown_directory)
        )
        content_width = main.PAGE_WIDTH - main.LEFT_MARGIN - main.RIGHT_MARGIN
        content_height = main.PAGE_HEIGHT - main.TOP_MARGIN - main.BOTTOM_MARGIN

        self.assertLessEqual(image.drawWidth, content_width)
        self.assertLessEqual(image.drawHeight, content_height)
        self.assertAlmostEqual(image.drawWidth / image.drawHeight, 2.0, places=2)
        self.assertLess(image.drawWidth, 1000)

    def test_a_local_image_fits_inside_the_frame_padding(self):
        image = main.local_image_block(
            "assets/screenshot.png", str(self.markdown_directory)
        )
        frame_width = (
            main.PAGE_WIDTH
            - main.LEFT_MARGIN
            - main.RIGHT_MARGIN
            - 12
        )

        self.assertLessEqual(image.drawWidth, frame_width)

    def test_a_tall_image_converts_without_a_layout_error(self):
        portrait_path = self.assets_directory / "portrait.png"
        _write_test_png(portrait_path, 100, 1000)
        markdown_path = self.markdown_directory / "portrait.md"
        output_path = self.root / "portrait.pdf"
        markdown_path.write_text(
            "![Portrait](assets/portrait.png)\n", encoding="utf-8"
        )

        result = main.convert_markdown_to_pdf(markdown_path, output_path)

        self.assertEqual(result, output_path)
        self.assertTrue(output_path.is_file())

    def test_conversion_resolves_from_the_markdown_directory(self):
        markdown_path = self.markdown_directory / "walkthrough.md"
        output_path = self.root / "walkthrough.pdf"
        markdown_path.write_text(
            "![Screenshot](assets/screenshot.png)\n", encoding="utf-8"
        )
        other_directory = self.root / "elsewhere"
        other_directory.mkdir()
        previous_directory = Path.cwd()
        image_calls = []
        original_image_block = getattr(main, "local_image_block", None)

        def record_image_block(target, base_dir=None):
            image_calls.append((target, base_dir))
            return main.Spacer(1, 1)

        main.local_image_block = record_image_block
        try:
            os.chdir(other_directory)
            result = main.convert_markdown_to_pdf(markdown_path, output_path)
        finally:
            os.chdir(previous_directory)
            if original_image_block is None:
                del main.local_image_block
            else:
                main.local_image_block = original_image_block

        self.assertEqual(result, output_path)
        self.assertTrue(output_path.is_file())
        self.assertEqual(
            image_calls,
            [("assets/screenshot.png", str(self.markdown_directory.resolve()))],
        )

    def test_an_image_after_a_list_is_a_separate_block(self):
        story = self.parse("- item\n![Screenshot](assets/screenshot.png)\n")

        self.assertEqual(
            [type(item).__name__ for item in story],
            ["ListFlowable", "Image"],
        )

    def test_a_missing_image_reports_the_resolved_path(self):
        expected_path = (self.markdown_directory / "assets/missing.png").resolve()

        with self.assertRaisesRegex(
            FileNotFoundError, re.escape(str(expected_path))
        ):
            self.parse("![Missing](assets/missing.png)\n")

    def test_an_unreadable_image_reports_the_resolved_path(self):
        unreadable_path = self.assets_directory / "unreadable.png"
        unreadable_path.write_text("not an image", encoding="utf-8")

        with self.assertRaisesRegex(
            ValueError, re.escape(str(unreadable_path.resolve()))
        ):
            self.parse("![Unreadable](assets/unreadable.png)\n")

    def test_a_remote_image_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "local image path"):
            self.parse("![Remote](https://example.com/image.png)\n")


class MermaidDiagrams(unittest.TestCase):
    """A ```mermaid fence renders as a diagram, or degrades to its source.

    Rendering shells out to mermaid-cli, so one render is shared across the
    tests that only inspect the resulting flowable.
    """

    DIAGRAM = "flowchart TD\n    A[start] --> B[done]\n"

    @classmethod
    def setUpClass(cls):
        cls.story = main.parse_markdown(f"```mermaid\n{cls.DIAGRAM}```\n")

    def test_a_renderer_is_available(self):
        self.assertIsNotNone(
            main.find_mermaid_renderer(),
            "mermaid-cli must be installed; run ./install.sh",
        )

    def test_a_mermaid_fence_becomes_an_image(self):
        self.assertEqual([type(f).__name__ for f in self.story], ["Image"])

    def test_the_diagram_fits_the_content_width(self):
        content_width = main.PAGE_WIDTH - main.LEFT_MARGIN - main.RIGHT_MARGIN
        self.assertLessEqual(self.story[0].drawWidth, content_width)

    def test_the_diagram_fits_the_page_height(self):
        page_height = main.PAGE_HEIGHT - main.TOP_MARGIN - main.BOTTOM_MARGIN
        self.assertLessEqual(self.story[0].drawHeight, page_height)

    def test_the_diagram_keeps_its_aspect_ratio(self):
        reader = main.render_mermaid(self.DIAGRAM)
        self.assertIsNotNone(reader)
        native_width, native_height = reader.getSize()
        drawn = self.story[0]
        self.assertAlmostEqual(
            drawn.drawWidth / drawn.drawHeight,
            native_width / native_height,
            places=2,
        )

    def test_a_missing_renderer_falls_back_to_the_source(self):
        original = main.find_mermaid_renderer
        main.find_mermaid_renderer = lambda: None
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                story = main.parse_markdown(f"```mermaid\n{self.DIAGRAM}```\n")
        finally:
            main.find_mermaid_renderer = original
        self.assertEqual([type(f).__name__ for f in story], ["Table"])
        cell = story[0]._cellvalues[0][0]
        self.assertIn("flowchart TD", "\n".join(cell.lines))

    def test_a_missing_renderer_warns_on_stderr(self):
        original = main.find_mermaid_renderer
        main.find_mermaid_renderer = lambda: None
        captured = io.StringIO()
        try:
            with contextlib.redirect_stderr(captured):
                main.parse_markdown(f"```mermaid\n{self.DIAGRAM}```\n")
        finally:
            main.find_mermaid_renderer = original
        self.assertIn("mermaid", captured.getvalue().lower())

    def test_unrenderable_source_falls_back_to_the_source(self):
        with contextlib.redirect_stderr(io.StringIO()):
            story = main.parse_markdown("```mermaid\n%%not a diagram%%\n```\n")
        self.assertEqual([type(f).__name__ for f in story], ["Table"])

    def test_the_language_tag_is_matched_case_insensitively(self):
        story = main.parse_markdown(f"```Mermaid\n{self.DIAGRAM}```\n")
        self.assertEqual([type(f).__name__ for f in story], ["Image"])

    def test_a_non_mermaid_fence_is_still_a_code_block(self):
        story = main.parse_markdown("```typescript\nconst x = 1;\n```\n")
        self.assertEqual([type(f).__name__ for f in story], ["Table"])


class Typography(unittest.TestCase):
    """Families are registered as families, and code is one font everywhere.

    Helvetica for body text is a signage face: closed apertures, and `I`, `l`
    and `1` are near-identical, which is expensive in a document full of
    identifiers. These tests pin the replacements and the two defects found
    alongside them.
    """

    def test_body_font_is_registered(self):
        from reportlab.pdfbase import pdfmetrics
        pdfmetrics.getFont(main.BODY_FONT)

    def test_heading_font_is_registered(self):
        from reportlab.pdfbase import pdfmetrics
        pdfmetrics.getFont(main.HEADING_FONT)

    def test_body_bold_is_a_distinct_face(self):
        # `<b>` inside a paragraph resolves through the registered family, so a
        # family whose bold maps back to its regular silently loses emphasis.
        from reportlab.pdfbase import pdfmetrics
        regular = pdfmetrics.getFont(main.BODY_FONT)
        bold = pdfmetrics.getFont(main.BODY_FONT_BOLD)
        self.assertNotEqual(regular.fontName, bold.fontName)

    def test_body_family_is_mapped_for_inline_bold_and_italic(self):
        from reportlab.lib.fonts import tt2ps
        self.assertEqual(tt2ps(main.BODY_FONT, 1, 0), main.BODY_FONT_BOLD)
        self.assertEqual(tt2ps(main.BODY_FONT, 0, 1), main.BODY_FONT_ITALIC)

    def test_code_font_is_not_a_light_weight(self):
        # /System/Library/Fonts/SFNSMono.ttf is SF Mono *Light*, so the previous
        # candidate list produced anaemic code on every macOS run.
        self.assertNotIn("light", main.CODE_FONT_FACE_NAME.lower())

    def test_inline_code_uses_the_code_font(self):
        # Code blocks used the discovered mono while inline spans hardcoded
        # Courier, so the same identifier had two faces in one document.
        markup = main.inline_markup("call `getNeededColumns` here")
        self.assertIn(f'name="{main.CODE_FONT}"', markup)
        self.assertNotIn('name="Courier"', markup)

    def test_inline_code_is_smaller_than_surrounding_serif_text(self):
        # Equal point sizes make Menlo look larger than Charter. Check the
        # parsed fragments, including styles used by tables and lists.
        for shrink in (0, 1):
            styles = main.make_styles(font_shrink=shrink)
            for key in ("body", "table_cell", "table_header", "bullet", "callout"):
                with self.subTest(shrink=shrink, style=key):
                    style = styles[key]
                    cell = Paragraph(main.inline_markup("Text `identifier` text"), style)
                    prose, code, trailing = cell.frags
                    self.assertLessEqual(code.fontSize, prose.fontSize * 0.85)
                    self.assertGreaterEqual(code.fontSize, 7)
                    self.assertEqual(prose.fontSize, style.fontSize)
                    self.assertEqual(trailing.fontSize, style.fontSize)

    def test_inline_code_size_tracks_the_paragraph_style(self):
        markup = main.inline_markup("`identifier`")
        for key in ("body", "table_cell", "h2"):
            normal = main.make_styles()[key]
            smaller = main.make_styles(font_shrink=1)[key]
            original = Paragraph(markup, normal).frags[0]
            reduced = Paragraph(markup, smaller).frags[0]
            with self.subTest(style=key):
                self.assertLess(original.fontSize, normal.fontSize)
                self.assertAlmostEqual(original.fontSize - reduced.fontSize, 1)

    def test_inline_filename_fits_without_an_unnecessary_table_line(self):
        cell = Paragraph(
            main.inline_markup("`schemas/20.database_connections__postgres.sql`"),
            main.make_styles()["table_cell"],
        )
        _, height = cell.wrap(250, 100)
        self.assertEqual(height, cell.style.leading)

    def test_fenced_code_is_compact_and_legible(self):
        for shrink in (0, 1):
            styles = main.make_styles(font_shrink=shrink)
            code = styles["code"]
            with self.subTest(shrink=shrink):
                self.assertLessEqual(code.fontSize, styles["body"].fontSize * 0.85)
                self.assertGreaterEqual(code.fontSize, 7)
                self.assertLessEqual(code.leading, 12)
                self.assertGreaterEqual(code.leading / code.fontSize, 1.25)

    def test_body_leading_is_open_enough_for_a_long_measure(self):
        # The text block fits over 100 characters per line, well past the 65-75
        # print ideal, and 80-column code blocks stop the column narrowing.
        # Extra leading is what keeps the return sweep findable.
        body = main.make_styles()["body"]
        self.assertGreaterEqual(body.leading / body.fontSize, 1.5)

    def test_heading_levels_are_visually_distinct(self):
        styles = main.make_styles()
        sizes = [styles[k].fontSize for k in ("title", "h2", "h3", "h4")]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        for bigger, smaller in zip(sizes, sizes[1:]):
            self.assertGreaterEqual(bigger - smaller, 1.0)
        self.assertGreater(sizes[-1], styles["body"].fontSize)

    def test_code_block_still_fits_eighty_columns(self):
        from reportlab.pdfbase import pdfmetrics
        code = main.make_styles()["code"]
        width = pdfmetrics.stringWidth("M" * 80, code.fontName, code.fontSize)
        available = main.PAGE_WIDTH - main.LEFT_MARGIN - main.RIGHT_MARGIN - 20
        self.assertLessEqual(width, available)

    def test_families_fall_back_when_nothing_is_installed(self):
        # A machine with none of the candidates must still produce a PDF.
        self.assertEqual(main.register_font_family([], "Times-Roman"), "Times-Roman")


class FenceInfoString(unittest.TestCase):
    """The text after ``` carries a language and optional highlighted lines.

    The convention is the one Docusaurus, Shiki and rehype-pretty-code use:
    ```ts {2,4-6}. Real MDX (JSX inside Markdown) is out of scope; only the
    meta string is read.
    """

    def test_language_only(self):
        self.assertEqual(main.parse_fence_info("typescript"), ("typescript", frozenset()))

    def test_language_and_single_line(self):
        self.assertEqual(main.parse_fence_info("ts {3}"), ("ts", frozenset({3})))

    def test_a_range_expands(self):
        self.assertEqual(main.parse_fence_info("ts {2,4-6}"), ("ts", frozenset({2, 4, 5, 6})))

    def test_highlight_without_a_language(self):
        self.assertEqual(main.parse_fence_info("{1}"), ("", frozenset({1})))

    def test_empty_info(self):
        self.assertEqual(main.parse_fence_info(""), ("", frozenset()))

    def test_a_malformed_spec_is_ignored_not_fatal(self):
        # A fence is still readable content; a bad spec must not lose it.
        self.assertEqual(main.parse_fence_info("ts {nope}"), ("ts", frozenset()))

    def test_whitespace_inside_the_spec(self):
        self.assertEqual(main.parse_fence_info("ts { 2 , 4 - 5 }"), ("ts", frozenset({2, 4, 5})))


class PerLineHighlighting(unittest.TestCase):
    """Highlighted lines need per-line markup, which tokens can straddle."""

    SOURCE = 'function f(a: string): void {\n  /* a comment\n     spanning lines */\n  return;\n}'

    def test_one_entry_per_source_line(self):
        got = main.highlight_to_xpre_lines(self.SOURCE, "typescript")
        self.assertEqual(len(got), len(self.SOURCE.split("\n")))

    def test_every_line_closes_its_own_tags(self):
        # A comment or string token spans lines, so a naive split would leave
        # an unclosed <font> on one line and a stray </font> on the next, and
        # ReportLab renders that as literal text or raises.
        for line in main.highlight_to_xpre_lines(self.SOURCE, "typescript"):
            self.assertEqual(line.count("<font"), line.count("</font>"), line)

    def test_the_source_survives_line_by_line(self):
        got = main.highlight_to_xpre_lines(self.SOURCE, "typescript")
        visible = []
        for line in got:
            text = re.sub(r"<[^>]+>", "", line)
            for entity, char in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):
                text = text.replace(entity, char)
            visible.append(text)
        self.assertEqual("\n".join(visible), self.SOURCE)


class HighlightedCodeBlocks(unittest.TestCase):
    def _table(self, lines, language="typescript", highlight=frozenset()):
        return main.code_block(
            lines, language, main.make_styles()["code"], highlight_lines=highlight
        )

    def test_no_highlight_keeps_the_single_cell_shape(self):
        table = self._table(["a = 1", "b = 2"])
        self.assertEqual(len(table._cellvalues), 1)

    def test_highlighting_uses_one_row_per_line(self):
        table = self._table(["a = 1", "b = 2", "c = 3"], highlight=frozenset({2}))
        self.assertEqual(len(table._cellvalues), 3)

    def test_the_highlighted_row_gets_its_own_background(self):
        table = self._table(["a = 1", "b = 2", "c = 3"], highlight=frozenset({2}))
        rows = {cmd[1][1] for cmd in table._bkgrndcmds if cmd[3] == main.CODE_HIGHLIGHT_FILL}
        self.assertEqual(rows, {1})  # zero-based row index for source line 2

    def test_an_out_of_range_line_is_ignored(self):
        table = self._table(["a = 1"], highlight=frozenset({9}))
        highlighted = [c for c in table._bkgrndcmds if c[3] == main.CODE_HIGHLIGHT_FILL]
        self.assertEqual(highlighted, [])

    def test_the_highlight_fill_differs_from_the_block_fill(self):
        self.assertNotEqual(main.CODE_HIGHLIGHT_FILL, main.CODE_FILL)

    def test_parse_markdown_reads_the_spec_off_the_fence(self):
        story = main.parse_markdown(
            "```typescript {2}\nconst a = 1;\nconst b = 2;\n```\n"
        )
        self.assertEqual(len(story), 1)
        self.assertEqual(len(story[0]._cellvalues), 2)
        rows = {c[1][1] for c in story[0]._bkgrndcmds if c[3] == main.CODE_HIGHLIGHT_FILL}
        self.assertEqual(rows, {1})

    def test_a_highlighted_fence_still_highlights_syntax(self):
        table = self._table(["const a = 1;", "const b = 2;"], highlight=frozenset({1}))
        cell = table._cellvalues[0][0]
        self.assertEqual(type(cell).__name__, "XPreformatted")
        self.assertIn("<font color=", cell.text)


class EmojiMetrics(unittest.TestCase):
    """Noto Emoji is monospaced: every glyph advances 1.27em (2600/2048 units)
    while drawing only ~1.0em of ink, and each glyph's ink is centred in that
    oversized cell behind a large left side bearing. Rendered verbatim, an
    emoji at the start of a heading pushes the heading off the left margin and
    opens a gap of up to a full em before the words.
    """

    def setUp(self):
        if not main._get_emoji_fonts():
            self.skipTest("no emoji font available on this machine")

    def test_emoji_ink_box_reports_left_bearing_and_ink_width(self):
        # U+2757 HEAVY EXCLAMATION MARK ORNAMENT is the pathological case: a
        # narrow bar of ink floating in the middle of the 1.27em cell, so its
        # left side bearing is over half an em.
        font = main._font_for(ord("❗"))
        self.assertIsNotNone(font)
        lsb, ink = main._emoji_ink_box(font, ord("❗"))
        self.assertAlmostEqual(lsb, 0.522, places=2)
        self.assertGreater(ink, 0)
        # Ink must fit inside the cell it was drawn for.
        self.assertLess(lsb + ink, 1.27)

    def test_emoji_ink_box_is_none_for_a_glyphless_codepoint(self):
        font = main._font_for(ord("❗"))
        # 'A' is not in the emoji font's cmap, so there is no box to report.
        self.assertIsNone(main._emoji_ink_box(font, ord("A")))

    def test_emoji_advance_is_tightened_to_the_ink_extent(self):
        # The registered font's advance must end where the ink ends, instead
        # of running on for the font's uniform 1.27em. charWidths is in
        # /1000-em units, so 1.27em reads as ~1269.5.
        from reportlab.pdfbase import pdfmetrics

        font = main._font_for(ord("✅"))
        face = pdfmetrics.getFont(font).face
        lsb, ink = main._emoji_ink_box(font, ord("✅"))
        self.assertAlmostEqual(
            face.charWidths[ord("✅")], 1000 * (lsb + ink), places=1
        )
        self.assertLess(face.charWidths[ord("✅")], 1269.0)

    def test_zero_width_variation_selector_keeps_a_zero_advance(self):
        from reportlab.pdfbase import pdfmetrics

        font = main._font_for(ord("✅"))
        face = pdfmetrics.getFont(font).face
        # U+FE0F carries no ink; tightening must not hand it a width.
        if 0xFE0F in face.charWidths:
            self.assertEqual(face.charWidths[0xFE0F], 0)


class LeadingEmojiHangsIntoTheMargin(unittest.TestCase):
    """A heading that starts with an emoji must align with a plain heading.

    The emoji's ink sits `lsb` in from the glyph origin, so placing the origin
    at the margin leaves the heading visibly indented (6.75pt for `❗` at
    15pt). Compensating with a negative firstLineIndent hangs the bearing into
    the margin so the ink itself lands flush.
    """

    def setUp(self):
        if not main._get_emoji_fonts():
            self.skipTest("no emoji font available on this machine")
        self.styles = main.make_styles()

    def test_plain_heading_keeps_its_first_line_indent(self):
        style = main.make_styles()["h2"]
        hung = main._hang_leading_emoji("Suggested order", style)
        self.assertEqual(hung.firstLineIndent, style.firstLineIndent)
        self.assertIs(hung, style)

    def test_emoji_heading_gets_a_negative_first_line_indent(self):
        style = self.styles["h2"]
        hung = main._hang_leading_emoji("❗ MITs - if only these get done", style)
        lsb, _ = main._emoji_ink_box(main._font_for(ord("❗")), ord("❗"))
        self.assertAlmostEqual(
            hung.firstLineIndent,
            style.firstLineIndent - lsb * style.fontSize,
            places=2,
        )
        self.assertLess(hung.firstLineIndent, 0)

    def test_hang_is_proportional_to_the_heading_font_size(self):
        h2 = self.styles["h2"]
        h3 = self.styles["h3"]
        self.assertGreater(h2.fontSize, h3.fontSize)
        hung2 = main._hang_leading_emoji("🔥 Big", h2)
        hung3 = main._hang_leading_emoji("🔥 Small", h3)
        # Larger type needs a proportionally larger hang.
        self.assertLess(hung2.firstLineIndent, hung3.firstLineIndent)

    def test_paragraph_applies_the_hang_to_an_emoji_heading(self):
        style = self.styles["h2"]
        para = main.paragraph("✅ Completed today", style)
        self.assertLess(para.style.firstLineIndent, 0)

    def test_paragraph_leaves_a_plain_heading_untouched(self):
        style = self.styles["h2"]
        para = main.paragraph("Cut order if the day slips", style)
        self.assertEqual(para.style.firstLineIndent, style.firstLineIndent)

    def test_emoji_not_at_the_start_does_not_hang(self):
        style = self.styles["h2"]
        hung = main._hang_leading_emoji("Today is a win ❗", style)
        self.assertIs(hung, style)


class DeepHeadings(unittest.TestCase):
    """`#####` and `######` are valid CommonMark headings (h5/h6).

    The heading chain stopped at `#### `, so a deeper heading matched nothing
    and fell through to the paragraph buffer, printing its own hash marks as
    literal body text. Agenda appendices nest five levels deep, so every
    newsletter article title rendered as "##### 1. Title" instead of a heading.
    """

    def _story(self, md):
        return main.parse_markdown(md)

    def test_h5_is_a_heading_not_literal_text(self):
        story = self._story("##### Article title")
        texts = [f.text for f in story if hasattr(f, "text")]
        self.assertTrue(texts, "no flowable produced")
        self.assertNotIn("#####", " ".join(texts))
        self.assertIn("Article title", " ".join(texts))

    def test_h6_is_a_heading_not_literal_text(self):
        story = self._story("###### Deepest")
        texts = [f.text for f in story if hasattr(f, "text")]
        self.assertNotIn("#", " ".join(texts))
        self.assertIn("Deepest", " ".join(texts))

    def test_h5_uses_its_own_style(self):
        story = self._story("##### Five")
        styles = [f.style.name for f in story if hasattr(f, "style")]
        self.assertTrue(any("Heading" in n or "Minor" in n or "Deep" in n
                            for n in styles), styles)

    def test_h5_is_not_larger_than_h4(self):
        s = main.make_styles()
        self.assertLessEqual(s["h5"].fontSize, s["h4"].fontSize)
        self.assertLessEqual(s["h6"].fontSize, s["h5"].fontSize)

    def test_seven_hashes_is_not_a_heading(self):
        # CommonMark caps ATX headings at six.
        story = self._story("####### Not a heading")
        texts = " ".join(f.text for f in story if hasattr(f, "text"))
        self.assertIn("#######", texts)


class LongCodeLinesWrap(unittest.TestCase):
    """A source line wider than the text block must wrap, not run off the page.

    ReportLab's Preformatted/XPreformatted do not wrap: they lay the line out
    at its natural width and let it overflow the frame, so a long function
    signature printed past the right margin and its tail was simply lost.
    """

    def test_code_columns_matches_the_measured_text_block(self):
        style = main.make_styles()["code"]
        from reportlab.pdfbase import pdfmetrics
        columns = main.code_columns(style)
        width = pdfmetrics.stringWidth("M" * columns, style.fontName, style.fontSize)
        available = main.CONTENT_WIDTH - 20
        self.assertLessEqual(width, available)
        over = pdfmetrics.stringWidth("M" * (columns + 1), style.fontName, style.fontSize)
        self.assertGreater(over, available)

    def test_a_short_line_is_returned_unchanged(self):
        self.assertEqual(main.wrap_code_line("select 1;", 40), ["select 1;"])

    def test_an_exactly_full_line_is_not_wrapped(self):
        self.assertEqual(main.wrap_code_line("a" * 40, 40), ["a" * 40])

    def test_a_long_line_breaks_into_pieces_within_the_budget(self):
        line = "create or replace function public.util__is_workspace_member (p_workspace_id uuid) returns boolean"
        pieces = main.wrap_code_line(line, 40)
        self.assertGreater(len(pieces), 1)
        for piece in pieces:
            self.assertLessEqual(len(piece), 40)

    def test_continuations_are_marked_so_a_wrap_is_not_read_as_source(self):
        pieces = main.wrap_code_line("alpha beta gamma delta epsilon", 12)
        self.assertFalse(pieces[0].lstrip().startswith(main.CODE_WRAP_MARKER))
        for piece in pieces[1:]:
            self.assertTrue(piece.lstrip().startswith(main.CODE_WRAP_MARKER))

    def test_the_original_text_survives_the_wrap(self):
        line = "  select id, workspace_id, owner_id from public.dashboards where id = $1"
        pieces = main.wrap_code_line(line, 24)
        rejoined = pieces[0] + "".join(
            p.lstrip()[len(main.CODE_WRAP_MARKER):] for p in pieces[1:]
        )
        self.assertEqual(rejoined.split(), line.split())

    def test_continuations_keep_the_original_indent(self):
        pieces = main.wrap_code_line("        deeply indented and quite long here", 24)
        self.assertGreater(len(pieces), 1)
        for piece in pieces[1:]:
            self.assertTrue(piece.startswith("        "))

    def test_a_word_longer_than_the_budget_is_hard_cut(self):
        pieces = main.wrap_code_line("x" * 100, 20)
        for piece in pieces:
            self.assertLessEqual(len(piece), 20)
        self.assertEqual("".join(p.lstrip().removeprefix(main.CODE_WRAP_MARKER) for p in pieces), "x" * 100)

    def test_markup_wrapping_counts_visible_characters_only(self):
        markup = '<font color="#111111">select</font> <font color="#222222">something_long</font>'
        pieces = main.wrap_code_markup(markup, 12)
        self.assertGreater(len(pieces), 1)

    def test_markup_wrapping_closes_and_reopens_the_open_span(self):
        markup = '<font color="#111111">' + ("a" * 30) + "</font>"
        pieces = main.wrap_code_markup(markup, 12)
        for piece in pieces:
            self.assertEqual(piece.count("<font"), piece.count("</font>"))

    def test_markup_wrapping_treats_an_entity_as_one_character(self):
        # &lt; is one visible glyph; counting its five source characters would
        # wrap far too early.
        markup = "&lt;" * 10
        pieces = main.wrap_code_markup(markup, 10)
        self.assertEqual(len(pieces), 1)

    def test_a_long_line_in_a_rendered_block_is_broken_up(self):
        from reportlab.pdfbase import pdfmetrics
        style = main.make_styles()["code"]
        long_line = "create or replace function public.util__is_workspace_member (p_workspace_id uuid, p_user_id uuid) returns boolean language sql security definer stable"
        table = main.code_block([long_line], "sql", style)
        cell = table._cellvalues[0][0]
        rendered = re.sub(r"<[^>]*>", "", cell.text if hasattr(cell, "text") else "\n".join(cell.lines))
        available = main.CONTENT_WIDTH - 20
        physical = rendered.split("\n")
        self.assertGreater(len(physical), 1)
        for line in physical:
            drawn = pdfmetrics.stringWidth(line, style.fontName, style.fontSize)
            self.assertLessEqual(drawn, available)

    def test_highlight_follows_a_line_that_wrapped(self):
        style = main.make_styles()["code"]
        lines = ["short one", "y" * 400, "short three"]
        table = main.code_block(lines, "", style, highlight_lines=frozenset({3}))
        # Line 3 is still highlighted even though line 2 became several rows.
        backgrounds = [
            command for command in table._bkgrndcmds if command[3] == main.CODE_HIGHLIGHT_FILL
        ]
        self.assertEqual(len(backgrounds), 1)
        # The whole of source line 3 is covered: it is the last row, and it did
        # not wrap, so first and last row of the span are the same.
        first_row, last_row = backgrounds[0][1][1], backgrounds[0][2][1]
        self.assertEqual(first_row, len(table._cellvalues) - 1)
        self.assertEqual(last_row, len(table._cellvalues) - 1)
        self.assertEqual(len(table._cellvalues), len(main.wrap_code_line("y" * 400, main.code_columns(style))) + 2)


class MermaidDiagramsFillTheTextBlock(unittest.TestCase):
    """A diagram is scaled to the page, not left at whatever size it rendered.

    Capping the fit factor at 1.0 meant mermaid's own in-viewport shrink was
    the last word on label size, so a diagram with verbose labels printed its
    text far smaller than body text and could not be read.
    """

    def test_a_small_diagram_is_scaled_up_to_the_text_width(self):
        scale = main.mermaid_fit(200.0, 100.0)
        self.assertGreater(scale, 1.0)

    def test_a_wide_diagram_is_scaled_down_to_the_text_width(self):
        scale = main.mermaid_fit(4000.0, 100.0)
        self.assertLess(scale, 1.0)

    def test_a_tall_diagram_is_bounded_by_the_frame_height(self):
        scale = main.mermaid_fit(200.0, 4000.0)
        self.assertLessEqual(4000.0 * scale, main.CONTENT_HEIGHT + 0.5)

    def test_the_fit_always_uses_the_full_width_when_height_allows(self):
        self.assertAlmostEqual(
            200.0 * main.mermaid_fit(200.0, 100.0), main.CONTENT_WIDTH, places=3
        )

    def test_the_renderer_is_given_a_wide_viewport(self):
        # mermaid shrinks a diagram, type included, to fit its viewport. At the
        # 800px default a diagram with descriptive labels arrives pre-squashed,
        # and that shrink compounds with the fit-to-page scaling.
        calls = []

        def _fake_run(argv, **kwargs):
            calls.append(argv)
            raise OSError("stop after capturing argv")

        with unittest.mock.patch.object(main, "find_mermaid_renderer", lambda: ["mmdc"]):
            with unittest.mock.patch.object(main.subprocess, "run", _fake_run):
                main.render_mermaid("flowchart TD\n  a --> b")
        self.assertTrue(calls)
        argv = calls[0]
        self.assertIn("-w", argv)
        self.assertGreaterEqual(int(argv[argv.index("-w") + 1]), 1600)

    def test_the_content_box_subtracts_the_frame_padding(self):
        # ReportLab's Frame pads 6pt on every side. Sizing a figure to the raw
        # margin box overflows the frame by 12pt and ReportLab raises
        # LayoutError rather than shrinking it.
        self.assertAlmostEqual(
            main.CONTENT_WIDTH,
            main.PAGE_WIDTH - main.LEFT_MARGIN - main.RIGHT_MARGIN - 2 * main.FRAME_PADDING,
            places=6,
        )
        self.assertAlmostEqual(
            main.CONTENT_HEIGHT,
            main.PAGE_HEIGHT - main.TOP_MARGIN - main.BOTTOM_MARGIN - 2 * main.FRAME_PADDING,
            places=6,
        )

    def test_a_code_block_never_exceeds_the_frame(self):
        style = main.make_styles()["code"]
        table = main.code_block(["select 1;"], "sql", style)
        self.assertLessEqual(sum(table._colWidths), main.CONTENT_WIDTH + 0.01)



class DiagramAndCaptionShareOnePage(unittest.TestCase):
    """A figure is the diagram plus whatever explains it, and it must not split.

    Scaling a diagram to the full content height pushed its caption and its
    glossary onto the next page, so the reader had to flip back and forth to
    read the labels against their definitions.
    """

    def _story(self, markdown):
        return main.parse_markdown(markdown)

    DIAGRAM = "```mermaid\nflowchart TD\n  a[\"alpha\"] --> b[\"beta\"]\n```"

    def test_a_caption_paragraph_is_recognized(self):
        story = self._story(f"{self.DIAGRAM}\n\n*What to notice here.*\n")
        caption = story[-1]
        self.assertTrue(main.is_diagram_caption(caption))

    def test_ordinary_prose_is_not_a_caption(self):
        story = self._story(f"{self.DIAGRAM}\n\nOrdinary prose follows.\n")
        self.assertFalse(main.is_diagram_caption(story[-1]))

    def test_a_diagram_and_its_caption_become_one_unit(self):
        story = main.group_diagram_figures(
            self._story(f"{self.DIAGRAM}\n\n*What to notice here.*\n"),
            main.make_styles(),
        )
        self.assertEqual(len(story), 1)
        self.assertIsInstance(story[0], KeepTogether)

    def test_the_glossary_between_them_joins_the_unit(self):
        markdown = (
            f"{self.DIAGRAM}\n\nWhere:\n\n"
            "- **alpha** - the first thing.\n"
            "- **beta** - the second thing.\n\n"
            "*What to notice here.*\n"
        )
        story = main.group_diagram_figures(self._story(markdown), main.make_styles())
        self.assertEqual(len(story), 1)
        self.assertIsInstance(story[0], KeepTogether)
        self.assertEqual(len(story[0]._content), 4)

    def test_prose_after_the_caption_stays_outside_the_unit(self):
        markdown = f"{self.DIAGRAM}\n\n*What to notice.*\n\nUnrelated prose.\n"
        story = main.group_diagram_figures(self._story(markdown), main.make_styles())
        self.assertEqual(len(story), 2)
        self.assertIsInstance(story[0], KeepTogether)
        self.assertNotIsInstance(story[1], KeepTogether)

    def test_a_diagram_with_no_caption_is_left_alone(self):
        markdown = f"{self.DIAGRAM}\n\nOrdinary prose follows.\n"
        story = main.group_diagram_figures(self._story(markdown), main.make_styles())
        self.assertEqual(len(story), 2)
        self.assertNotIsInstance(story[0], KeepTogether)

    def test_heading_stays_with_a_full_page_diagram_without_eating_prose(self):
        styles = main.make_styles()
        heading = Paragraph("Recommended pipeline", styles["h3"])
        diagram = main.Flowable()
        diagram._mermaid_natural_size = (200, 1000)
        diagram.drawWidth, diagram.drawHeight = 200, main.CONTENT_HEIGHT
        prose = Paragraph("Ordinary prose follows.", styles["body"])
        story = main.group_diagram_figures([heading, diagram, prose], styles)
        self.assertEqual(len(story), 2)
        self.assertIsInstance(story[0], KeepTogether)
        self.assertEqual(story[0]._content, [heading, diagram])
        self.assertIs(story[1], prose)
        self.assertLessEqual(diagram.drawHeight + main._measure([heading]),
                             main.CONTENT_HEIGHT - main.FIGURE_SLACK + 0.01)

    def test_a_heading_stops_the_search(self):
        markdown = f"{self.DIAGRAM}\n\n## A heading\n\n*Not this diagram's caption.*\n"
        story = main.group_diagram_figures(self._story(markdown), main.make_styles())
        for flowable in story:
            self.assertNotIsInstance(flowable, KeepTogether)

    def test_the_whole_figure_fits_one_page(self):
        markdown = (
            f"{self.DIAGRAM}\n\nWhere:\n\n"
            + "".join(f"- **term {n}** - a definition long enough to wrap onto a second line of body text.\n" for n in range(6))
            + "\n*A caption that itself runs to several lines so the reserved height is not trivial, "
            "and which therefore has to be measured rather than guessed at.*\n"
        )
        story = main.group_diagram_figures(self._story(markdown), main.make_styles())
        self.assertEqual(len(story), 1)
        # KeepTogether cannot be wrapped outside a build, so measure what it holds.
        height = main._measure(story[0]._content)
        # Strictly under, by the slack: a group that needs the entire page can
        # only be placed on a completely empty one, and KeepTogether gives up
        # and splits rather than emitting a blank page first.
        self.assertLessEqual(height, main.CONTENT_HEIGHT - main.FIGURE_SLACK + 0.5)

    def test_the_diagram_keeps_a_usable_share_of_the_page(self):
        # The reservation must not crush the drawing: past a floor the caption
        # is shrunk instead.
        markdown = (
            f"{self.DIAGRAM}\n\nWhere:\n\n"
            + "".join(f"- **term {n}** - a definition long enough to wrap onto a second line of body text.\n" for n in range(14))
            + "\n*A caption.*\n"
        )
        story = main.group_diagram_figures(self._story(markdown), main.make_styles())
        image = story[0]._content[0]
        self.assertGreaterEqual(image.drawHeight, main.MIN_DIAGRAM_HEIGHT_FRACTION * main.CONTENT_HEIGHT)

    def test_a_glossary_list_is_measured_not_treated_as_free(self):
        # ListFlowable.wrap() raises without a canvas. Swallowing that made a
        # glossary cost nothing, so the reservation was far too small and
        # KeepTogether gave up and split the figure anyway.
        markdown = (
            f"{self.DIAGRAM}\n\nWhere:\n\n"
            + "".join(f"- **term {n}** - a definition long enough to wrap onto a second line of body text.\n" for n in range(6))
            + "\n*A caption.*\n"
        )
        story = self._story(markdown)
        glossary = [f for f in story if isinstance(f, main.ListFlowable)]
        self.assertEqual(len(glossary), 1)
        self.assertGreater(main._measure(glossary), 60.0)

    def test_an_unmeasurable_flowable_is_treated_as_expensive(self):
        class Unmeasurable(main.Flowable):
            def wrap(self, *args):
                raise RuntimeError("no canvas")

        # Erring high gives the drawing less room; erring low overflows the page.
        self.assertGreater(main._measure([Unmeasurable()]), 0.0)

    def test_shrinking_a_caption_does_not_shrink_the_body_style(self):
        # MDBody is one shared ParagraphStyle object. Mutating it in place to
        # squeeze one caption would shrink every paragraph in the document.
        styles = main.make_styles()
        before = styles["body"].fontSize
        caption = Paragraph("<i>A caption.</i>", styles["body"])
        tall = caption.wrap(120.0, main.CONTENT_HEIGHT)[1]
        shrunk = main._shrink_caption([caption], 0.5)
        self.assertEqual(styles["body"].fontSize, before)
        self.assertLess(shrunk[0].style.fontSize, before)
        # The smaller type must actually take less room, which it only does if
        # the paragraph was rebuilt rather than having its style swapped.
        self.assertLess(shrunk[0].wrap(120.0, main.CONTENT_HEIGHT)[1], tall)

    def test_a_reserved_height_shrinks_the_diagram(self):
        tall = main.mermaid_fit(200.0, 100.0)
        short = main.mermaid_fit(200.0, 100.0, reserved_height=300.0)
        self.assertLessEqual(short, tall)



class FigureCaptionBox(unittest.TestCase):
    """A blockquote straight after a diagram or an image is that figure's
    caption: its paragraphs and its key table print a size smaller, in a
    shaded box, and the box stays on the figure's page.

    A caption and a `Where:` list set as body text read as the next paragraph
    of prose rather than as part of the figure above them.
    """

    DIAGRAM = "```mermaid\nflowchart TD\n  a[\"alpha\"] --> b[\"beta\"]\n```"

    @staticmethod
    def caption(rows=2):
        return (
            "> *What to notice here.*\n"
            ">\n"
            "> **Diagram key**\n"
            ">\n"
            "> | | |\n"
            "> | --- | --- |\n"
            + "".join(f"> | **term {n}** | What term {n} means in this drawing. |\n" for n in range(rows))
        )

    def box(self, markdown):
        story = main.parse_markdown(markdown)
        boxes = [f for f in story if main.is_figure_caption_box(f)]
        self.assertEqual(len(boxes), 1)
        return boxes[0], story

    def contents(self, box):
        return box._cellvalues[0][0]

    def test_a_quote_after_a_diagram_becomes_its_caption_box(self):
        box, story = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        self.assertIs(story[-1], box)

    def test_the_box_keeps_the_caption_first_then_the_key_table(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        caption, label, table = self.contents(box)
        self.assertEqual(caption.text.strip(), "<i>What to notice here.</i>")
        self.assertIn("Diagram key", label.text)
        self.assertIsInstance(table, main._ReadableTable)
        # The empty header row is omitted, leaving one row per term.
        self.assertEqual(len(table._cellvalues), 2)

    def test_the_box_is_set_a_size_smaller(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        caption, _label, table = self.contents(box)
        self.assertEqual(caption.style.fontSize, 9.0)
        self.assertEqual(table._cellvalues[0][1].style.fontSize, 9.0)

    def test_a_bold_line_is_a_small_capitals_label(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        caption, label, _table = self.contents(box)
        self.assertEqual(label.style.textTransform, "uppercase")
        self.assertLess(label.style.fontSize, caption.style.fontSize - 1)
        self.assertEqual(label.style.fontName, main.HEADING_FONT_BOLD)

    def test_the_label_sits_tight_between_the_caption_and_the_key(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        caption, label, table = self.contents(box)
        self.assertLessEqual(caption.getSpaceAfter(), 6)
        self.assertEqual(label.getSpaceBefore(), 0)
        self.assertLessEqual(label.getSpaceAfter(), 3)
        self.assertEqual(table.getSpaceBefore(), 0)

    def test_the_key_table_draws_no_lines(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        table = self.contents(box)[-1]
        self.assertEqual(table._linecmds, [])
        self.assertEqual(table._bkgrndcmds, [])

    def test_the_terms_line_up_with_the_caption(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        table = self.contents(box)[-1]
        self.assertEqual(table._cellStyles[0][0].leftPadding, 0)
        self.assertGreater(table._cellStyles[0][0].rightPadding, 0)

    def test_the_box_is_shaded_and_fits_the_text_block(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        commands = {command[0] for command in box._bkgrndcmds} | {
            command[0] for command in box._linecmds
        }
        self.assertIn("BOX", commands)
        self.assertTrue(box._bkgrndcmds)
        width, _height = box.wrap(main.CONTENT_WIDTH, main.CONTENT_HEIGHT)
        self.assertLessEqual(width, main.CONTENT_WIDTH + 0.01)

    def test_the_key_table_is_tighter_than_a_body_table(self):
        box, _ = self.box(f"{self.DIAGRAM}\n\n{self.caption()}")
        table = self.contents(box)[-1]
        self.assertEqual(table._cellStyles[0][1].topPadding, main.CAPTION_TABLE_PADDING)
        self.assertLess(main.CAPTION_TABLE_PADDING, 3)

    def test_the_last_block_leaves_no_gap_above_the_box_edge(self):
        for markdown in (self.caption(), "> *Only a caption.*\n"):
            with self.subTest(markdown=markdown):
                box, _ = self.box(f"{self.DIAGRAM}\n\n{markdown}")
                last = self.contents(box)[-1]
                self.assertEqual(last.getSpaceAfter(), 0)

    def test_a_quote_after_prose_is_an_ordinary_callout(self):
        story = main.parse_markdown(f"{self.DIAGRAM}\n\nProse.\n\n> one\n> two\n")
        self.assertFalse(any(main.is_figure_caption_box(f) for f in story))

    def test_a_diagram_and_its_caption_box_become_one_unit(self):
        box, story = self.box(f"{self.DIAGRAM}\n\n{self.caption()}\nProse after.\n")
        grouped = main.group_diagram_figures(story, main.make_styles())
        self.assertEqual(len(grouped), 2)
        self.assertIsInstance(grouped[0], KeepTogether)
        self.assertIs(grouped[0]._content[-1], box)

    def test_the_whole_figure_fits_one_page(self):
        _box, story = self.box(f"{self.DIAGRAM}\n\n{self.caption(rows=8)}")
        grouped = main.group_diagram_figures(story, main.make_styles())
        height = main._measure(grouped[0]._content)
        self.assertLessEqual(height, main.CONTENT_HEIGHT - main.FIGURE_SLACK + 0.5)

    def test_a_tall_box_shrinks_before_the_diagram_does(self):
        _box, story = self.box(f"{self.DIAGRAM}\n\n{self.caption(rows=30)}")
        grouped = main.group_diagram_figures(story, main.make_styles())
        image, shrunk = grouped[0]._content
        self.assertGreaterEqual(
            image.drawHeight, main.MIN_DIAGRAM_HEIGHT_FRACTION * main.CONTENT_HEIGHT
        )
        self.assertLess(self.contents(shrunk)[0].style.fontSize, 9.0)

    def test_an_image_keeps_its_caption_box_on_its_page(self):
        with tempfile.TemporaryDirectory() as directory:
            _write_test_png(Path(directory) / "shot.png", 1000, 500)
            main._LINK_BASE_DIR = directory
            try:
                box, story = self.box(f"![Shot](shot.png)\n\n{self.caption()}")
            finally:
                main._LINK_BASE_DIR = None
        grouped = main.group_diagram_figures(story, main.make_styles())
        self.assertEqual(len(grouped), 1)
        self.assertIsInstance(grouped[0], KeepTogether)
        self.assertIs(grouped[0]._content[-1], box)


class CssPageBreak(unittest.TestCase):
    """The CSS page-break idiom on an empty div breaks the page.

    Markdown has no page-break syntax. HTML-based converters honor this div,
    and GitHub strips its style and shows nothing, so it is the portable way
    for a document to ask for a new page.
    """

    BREAKS = (
        '<div style="page-break-before: always"></div>',
        '<div style="page-break-before: always;"></div>',
        "<div style='break-before: page'></div>",
        '<div style="page-break-after: always"></div>',
        '<div style="break-after:page" />',
        '<DIV STYLE="page-break-before: always"></DIV>',
    )

    def test_each_spelling_becomes_a_page_break(self):
        for line in self.BREAKS:
            with self.subTest(line=line):
                story = main.parse_markdown(f"Before.\n\n{line}\n\nAfter.\n")
                self.assertEqual(len(story), 3)
                self.assertIsInstance(story[1], main.PageBreak)

    def test_the_line_needs_no_blank_lines_around_it(self):
        story = main.parse_markdown(f"Before.\n{self.BREAKS[0]}\n## Heading\n")
        before, page_break, heading = story
        self.assertEqual(before.text, "Before.")
        self.assertIsInstance(page_break, main.PageBreak)
        self.assertEqual(heading.text, "Heading")

    def test_a_div_with_another_style_is_not_a_break(self):
        story = main.parse_markdown('Before.\n\n<div style="color: red"></div>\n\nAfter.\n')
        self.assertFalse(any(isinstance(f, main.PageBreak) for f in story))

    def _pages(self, markdown):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "doc.md"
            source.write_text(markdown)
            output = Path(directory) / "doc.pdf"
            with contextlib.redirect_stdout(io.StringIO()):
                main.convert_markdown_to_pdf(source, output)
            return len(re.findall(rb"/Type\s*/Page\b", output.read_bytes()))

    def test_the_heading_after_a_break_starts_a_new_page(self):
        self.assertEqual(self._pages(f"Intro.\n\n{self.BREAKS[0]}\n\n## Appendix A\n"), 2)

    def test_a_break_at_the_top_of_a_page_adds_no_blank_page(self):
        markdown = f"Intro.\n\n{self.BREAKS[0]}\n\n{self.BREAKS[0]}\n\nEnd.\n"
        self.assertEqual(self._pages(markdown), 2)


class _RecordingCanvas:
    """Records only what the footer needs, so the drawing code can be tested
    without a real page: a canvas here is a sink for two or three calls."""

    def __init__(self):
        self.strings = []
        self.font = None
        self.fill_color = None
        self.state_depth = 0

    def saveState(self):
        self.state_depth += 1

    def restoreState(self):
        self.state_depth -= 1

    def setFont(self, name, size):
        self.font = (name, size)

    def setFillColor(self, color):
        self.fill_color = color

    def drawCentredString(self, x, y, text):
        self.strings.append((x, y, text))


class PageNumbers(unittest.TestCase):
    def test_the_footer_is_the_bare_page_number(self):
        self.assertEqual(main.page_number_text(3, 12), "3 of 12")

    def test_a_single_page_document_is_not_numbered(self):
        # A "1" alone on a one-page document tells the reader nothing: there is
        # no sequence to place it in. Numbering starts to earn its ink at two
        # pages, so a one-page document gets no footer at all.
        self.assertEqual(main.page_number_text(1, 1), "")

    def test_nothing_is_drawn_when_there_is_no_number(self):
        canvas = _RecordingCanvas()

        main.draw_page_footer(canvas, 1, 1)

        self.assertEqual(canvas.strings, [])

    def test_the_footer_clears_the_text_frame(self):
        # The footer is drawn inside the bottom margin, under the frame. If it
        # reached into the frame it would sit on top of the last line of body
        # text, because ReportLab lays flowables out with no knowledge of what
        # a page callback draws afterwards.
        self.assertGreater(main.FOOTER_BASELINE, 0)
        self.assertLess(
            main.FOOTER_BASELINE + main.FOOTER_FONT_SIZE, main.BOTTOM_MARGIN
        )

    def test_the_footer_is_centred_on_the_page(self):
        canvas = _RecordingCanvas()

        main.draw_page_footer(canvas, 2, 5)

        self.assertEqual(
            canvas.strings,
            [(main.PAGE_WIDTH / 2.0, main.FOOTER_BASELINE, "2 of 5")],
        )
        self.assertEqual(canvas.font, (main.HEADING_FONT, main.FOOTER_FONT_SIZE))
        # Drawing must not leak the footer's font and colour into the next
        # page's flowables.
        self.assertEqual(canvas.state_depth, 0)

    def test_every_page_is_numbered_with_the_document_total(self):
        # The total is only known once the whole story is laid out, so the
        # footers are drawn in a second pass over the saved pages. This is the
        # test that the second pass runs and sees every page.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            markdown_path = root / "long.md"
            markdown_path.write_text(
                "# Long\n\n" + ("Body text that fills the page.\n\n" * 200),
                encoding="utf-8",
            )
            drawn = []

            def record(canvas, page, total):
                drawn.append((page, total))

            with unittest.mock.patch.object(main, "draw_page_footer", record):
                output_path = main.convert_markdown_to_pdf(
                    markdown_path, root / "long.pdf", title_footer=False
                )

            self.assertTrue(output_path.is_file())
            self.assertGreater(len(drawn), 1)
            total = len(drawn)
            self.assertEqual(drawn, [(n + 1, total) for n in range(total)])


class FooterTemplate(unittest.TestCase):
    CTX = {"pageNum": "2", "totalPages": "5", "title": "A *Star* Doc", "author": "Ada",
           "date": "2026-11-23", "year": "2026", "month": "11", "day": "23",
           "fileName": "guide.md", "fileStem": "guide", "outputFile": "guide.pdf",
           "outputStem": "guide", "version": "9.9.9"}

    def test_default_template_is_title_left_and_page_count_right(self):
        self.assertEqual(main.DEFAULT_FOOTER_TEMPLATE,
                         "${left}${title}${right}${pageNum} of ${totalPages}")
        columns = main.parse_footer_template(main.DEFAULT_FOOTER_TEMPLATE)
        self.assertEqual(columns, {"left": "${title}", "center": "", "right": "${pageNum} of ${totalPages}"})

    def test_columns_split_and_text_before_first_marker_is_left(self):
        columns = main.parse_footer_template("Hello ${center}Mid ${right}Right")
        self.assertEqual(columns, {"left": "Hello ", "center": "Mid ", "right": "Right"})

    def test_middle_is_an_alias_for_center_and_percent_syntax_is_accepted(self):
        columns = main.parse_footer_template("%{left}L %{middle}M %{right}${pageNum}")
        self.assertEqual(columns["center"], "M ")
        self.assertEqual(columns["right"], "${pageNum}")

    def test_markdown_is_parsed_after_tokens_are_extracted(self):
        columns = main.render_footer_columns("${left}**Hello**", self.CTX)
        self.assertEqual(columns["left"], "<b>Hello</b>")

    def test_variables_substitute_and_title_stays_literal(self):
        columns = main.render_footer_columns(
            "${left}${title}${center}${date}${right}Page ${pageNum} of ${totalPages} (${fileName})", self.CTX)
        self.assertEqual(columns["left"], "A *Star* Doc")
        self.assertEqual(columns["center"], "2026-11-23")
        self.assertEqual(columns["right"], "Page 2 of 5 (guide.md)")

    def test_variable_aliases_resolve(self):
        columns = main.render_footer_columns("${left}${page}/${pages} ${author} ${version}", self.CTX)
        self.assertEqual(columns["left"], "2/5 Ada 9.9.9")

    def test_escaped_token_is_literal(self):
        columns = main.render_footer_columns("${left}$${title}", self.CTX)
        self.assertEqual(columns["left"], "${title}")

    def test_unknown_and_unclosed_tokens_raise(self):
        for bad in ("${bogus}", "${pageNum", "${}", "Text %{nope}"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                main.parse_footer_template(bad)

    def test_output_and_date_part_variables_render(self):
        columns = main.render_footer_columns(
            "${left}${outputFile}|${outputStem}|${year}-${month}-${day}|${fileStem}", self.CTX)
        self.assertEqual(columns["left"], "guide.pdf|guide|2026-11-23|guide")

    def test_columns_too_narrow_for_a_glyph_are_rejected(self):
        for width in (2, 6, 17):
            with self.subTest(width=width), self.assertRaises(ValueError):
                main.footer_columns_height("${left}Hello", self.CTX, width)

    def test_footer_context_builds_document_values(self):
        import datetime
        ctx = main.footer_context(title="T", markdown_path=Path("docs/guide.md"),
                                  output_path=Path("out/guide.pdf"), page=3, total=7,
                                  on=datetime.date(2026, 1, 2))
        self.assertEqual((ctx["pageNum"], ctx["totalPages"], ctx["fileName"], ctx["fileStem"],
                          ctx["outputFile"], ctx["outputStem"], ctx["date"]),
                         ("3", "7", "guide.md", "guide", "guide.pdf", "guide", "2026-01-02"))


class AgendaTables(unittest.TestCase):
    """Agenda-mode tables are dense, borderless layout grids."""

    HABITS = "|  |  |\n|---|---|\n| ◻ **H1** Morning walk | ◻ **H2** Water the plants |\n| ◻ **H3** Read for twenty minutes | ✅ **H4** Stretch |\n"
    HTML = "<table><tr><th>Publisher</th><th>Emails</th></tr><tr><td>TLDR</td><td>2</td></tr></table>\n"

    def tables(self, source, **options):
        return [f for f in main.parse_markdown(source, **options) if isinstance(f, main.Table)]

    def agenda(self, source):
        return self.tables(source, table_borders=False, compact_tables=True, agenda_tables=True)

    def cell_paragraph(self, table):
        return table._cellvalues[-1][0]

    def test_agenda_table_text_is_smaller_than_an_ordinary_table(self):
        agenda = self.cell_paragraph(self.agenda(self.HABITS)[0])
        ordinary = self.cell_paragraph(self.tables(self.HABITS)[0])
        self.assertLessEqual(agenda.style.fontSize, ordinary.style.fontSize - 1.5)
        self.assertGreaterEqual(agenda.style.fontSize, main.MIN_TABLE_FONT_SIZE)
        self.assertLess(agenda.style.leading, ordinary.style.leading)

    def test_agenda_table_cells_have_no_vertical_padding(self):
        cell = self.agenda(self.HABITS)[0]._cellStyles[0][0]
        self.assertEqual((cell.topPadding, cell.bottomPadding), (0, 0))

    def test_agenda_table_draws_no_lines(self):
        table = self.agenda(self.HABITS)[0]
        self.assertEqual(table._linecmds, [])
        self.assertEqual(table._bkgrndcmds, [])

    def test_html_tables_get_the_agenda_styling_too(self):
        agenda = self.agenda(self.HTML)[0]
        ordinary = self.tables(self.HTML)[0]
        self.assertEqual(agenda._linecmds, [])
        self.assertEqual(agenda._cellStyles[0][0].leftPadding, 0)
        self.assertEqual(agenda._cellStyles[0][0].topPadding, 0)
        self.assertLess(self.cell_paragraph(agenda).style.fontSize, self.cell_paragraph(ordinary).style.fontSize)

    def test_ordinary_tables_keep_their_size_and_padding(self):
        table = self.tables(self.HABITS)[0]
        self.assertEqual(self.cell_paragraph(table).style.fontSize, main.make_styles()["table_cell"].fontSize)
        self.assertGreater(table._cellStyles[0][0].topPadding, 0)


class HtmlInlineSmall(unittest.TestCase):
    """Raw inline `<small>` prints its text smaller, on the baseline."""

    def assert_small(self, markup, body):
        self.assertRegex(markup, r'<font size="-\d+(\.\d+)?">' + re.escape(body) + r"</font>")
        self.assertNotIn("&lt;small", markup)
        self.assertNotIn("&lt;/small", markup)

    def test_reference_after_a_title(self):
        markup = main.inline_markup("Remove the lint allowlist <small>[ABC-123]</small>")
        self.assertTrue(markup.startswith("Remove the lint allowlist <font "))
        self.assert_small(markup, "[ABC-123]")

    def test_small_text_is_not_raised(self):
        markup = main.inline_markup("a <small>b</small>")
        self.assertNotIn("<super", markup)
        self.assertNotIn("rise=", markup)

    def test_square_brackets_are_not_a_link(self):
        markup = main.inline_markup("Title <small>[ABC-123]</small> and more")
        self.assertNotIn("<a ", markup)
        self.assert_small(markup, "[ABC-123]")

    def test_content_is_inline_markdown(self):
        self.assert_small(main.inline_markup("x <small>*note*</small>"), "<i>note</i>")

    def test_superscript_nests_inside_small(self):
        markup = main.inline_markup("x <small>a<sup>1</sup></small>")
        self.assertRegex(markup, r'<font size="-[\d.]+">a<super [^>]*>1</super></font>')

    def test_tag_inside_a_code_span_stays_literal(self):
        markup = main.inline_markup("`a<small>b</small>`")
        self.assertIn("&lt;small&gt;b&lt;/small&gt;", markup)

    def test_unmatched_tags_stay_literal(self):
        self.assertIn("&lt;small&gt;b", main.inline_markup("a <small>b"))
        self.assertIn("&lt;/small&gt;", main.inline_markup("a</small> b"))

    def test_emphasis_never_crosses_a_small_boundary(self):
        markup = main.inline_markup("*a <small>b*</small>")
        Paragraph(markup, main.make_styles()["body"])

    def test_prints_smaller_than_the_surrounding_text(self):
        style = main.make_styles()["bullet"]
        paragraph = Paragraph(main.inline_markup("Title <small>[ABC-123]</small>"), style)
        sizes = [frag.fontSize for frag in paragraph.frags if getattr(frag, "text", "").strip()]
        self.assertEqual(sizes[0], style.fontSize)
        self.assertLess(sizes[-1], style.fontSize)

    def test_block_region_tags_still_bound_a_region(self):
        story = main.parse_markdown("<small>\n\n- Title <small>[ABC-1]</small>\n\n</small>\n")
        texts = [p.text for flowable in story for p in _paragraphs(flowable)]
        self.assertTrue(any(re.search(r'<font size="-[\d.]+">\[ABC-1\]</font>', t) for t in texts))
        self.assertFalse(any("&lt;small" in t for t in texts))

    def test_table_fitting_measures_the_text_not_its_tags(self):
        self.assertEqual(main._visible_cell_text("Title <small>[ABC-1]</small>"), "Title [ABC-1]")


class HtmlSuperscript(unittest.TestCase):
    """Raw `<sup>` renders as a superscript instead of printing its tags."""

    def assert_superscript(self, markup, body):
        self.assertRegex(markup, r"<super [^>]*>" + re.escape(body) + r"</super>")
        self.assertNotIn("&lt;sup", markup)
        self.assertNotIn("&lt;/sup", markup)

    def test_marker_after_a_word(self):
        markup = main.inline_markup("column ID<sup>G4</sup> is permanent")
        self.assertTrue(markup.startswith("column ID<super "))
        self.assert_superscript(markup, "G4")

    def test_marker_after_a_code_span(self):
        markup = main.inline_markup("`QueryColumn`<sup>G7</sup>")
        self.assertRegex(markup, r"QueryColumn</font><super [^>]*>G7</super>$")

    def test_marker_after_bold_text(self):
        markup = main.inline_markup("**Column ID**<sup>G1</sup> and *more*")
        self.assertIn("<b>Column ID</b><super ", markup)
        self.assert_superscript(markup, "G1")
        self.assertIn("<i>more</i>", markup)

    def test_content_is_inline_markdown(self):
        self.assert_superscript(main.inline_markup("x<sup>*G1*</sup>"), "<i>G1</i>")

    def test_superscript_is_smaller_and_raised_relative_to_its_text(self):
        # Relative sizes keep a marker in proportion inside headings and
        # shrunken table type alike.
        tag = re.search(r"<super ([^>]*)>", main.inline_markup("a<sup>1</sup>")).group(1)
        self.assertRegex(tag, r'size="\d+%"')
        self.assertRegex(tag, r'rise="\d+%"')

    def test_tag_inside_a_code_span_stays_literal(self):
        markup = main.inline_markup("`a<sup>b</sup>`")
        self.assertIn("&lt;sup&gt;b&lt;/sup&gt;", markup)
        self.assertNotIn("<super", markup)

    def test_unmatched_open_tag_stays_literal(self):
        markup = main.inline_markup("x<sup>G1 and more")
        self.assertIn("&lt;sup&gt;G1", markup)
        self.assertNotIn("<super", markup)

    def test_unmatched_close_tag_stays_literal(self):
        markup = main.inline_markup("x</sup> y")
        self.assertIn("&lt;/sup&gt;", markup)
        self.assertNotIn("<super", markup)

    def test_emphasis_never_crosses_a_superscript_boundary(self):
        # `*a<sup>b*</sup>` would otherwise emit <i> inside <super> closing
        # outside it, which ReportLab rejects.
        markup = main.inline_markup("*a<sup>b*</sup>")
        Paragraph(markup, main.make_styles()["body"])
        self.assertNotRegex(markup, r"<super [^>]*>[^<]*</i>")

    def test_marker_inside_a_link_label(self):
        markup = main.inline_markup("[term<sup>G2</sup>](#glossary)")
        self.assertRegex(markup, r"<a [^>]*>term<super [^>]*>G2</super></a>")

    def test_renders_in_paragraphs_headings_lists_and_quotes(self):
        story = main.parse_markdown(
            "## Heading<sup>G1</sup>\n\n"
            "Body word<sup>G2</sup>.\n\n"
            "- item<sup>G3</sup>\n\n"
            "> quoted<sup>G4</sup>\n"
        )
        texts = []
        for flowable in story:
            for paragraph in _paragraphs(flowable):
                texts.append(paragraph.text)
                paragraph.wrap(main.CONTENT_WIDTH, main.CONTENT_HEIGHT)
        joined = "\n".join(texts)
        for marker in ("G1", "G2", "G3", "G4"):
            self.assertRegex(joined, r"<super [^>]*>" + marker + "</super>")
        self.assertNotIn("&lt;sup", joined)

    def test_renders_in_table_header_and_body_cells(self):
        table = main.render_table(
            ["Term<sup>G1</sup>", "Meaning"],
            [["column ID<sup>G4</sup>", "`QueryColumn`<sup>G7</sup> words"]],
            ["LEFT", "LEFT"],
            main.make_styles(),
        )
        cells = [cell.text for row in table._cellvalues for cell in row]
        self.assertRegex(cells[0], r"<super [^>]*>G1</super>")
        self.assertRegex(cells[2], r"<super [^>]*>G4</super>")
        self.assertRegex(cells[3], r"<super [^>]*>G7</super>")
        table.wrap(main.CONTENT_WIDTH, main.CONTENT_HEIGHT)

    def test_table_fitting_measures_the_rendered_marker_not_its_tags(self):
        self.assertEqual(main._visible_cell_text("column ID<sup>G4</sup>"), "column IDG4")
        style = main.make_styles()["table_cell"]
        rendered = Paragraph(main._table_markup("ID<sup>G12</sup>", 10.5), style)
        literal = Paragraph("ID&lt;sup&gt;G12&lt;/sup&gt;", style)
        self.assertLess(rendered.minWidth(), literal.minWidth() / 2)

    def test_fenced_code_keeps_the_tag_literal(self):
        story = main.parse_markdown("```\nx<sup>1</sup>\n```\n")
        self.assertIn("x<sup>1</sup>", story[0]._cellvalues[0][0].lines[0])


def _paragraphs(flowable):
    """Every Paragraph inside a flowable, descending into lists and tables."""
    if isinstance(flowable, Paragraph):
        return [flowable]
    found = []
    for child in getattr(flowable, "_flowables", None) or []:
        found.extend(_paragraphs(child))
    for row in getattr(flowable, "_cellvalues", None) or []:
        for cell in row:
            for child in cell if isinstance(cell, (list, tuple)) else [cell]:
                found.extend(_paragraphs(child))
    return found


class SmallBlock(unittest.TestCase):
    """A `<small>` ... `</small>` region renders its blocks in smaller type."""

    TABLE = (
        "| Term | Meaning |\n"
        "| --- | --- |\n"
        "| **G1** Column ID | A permanent ID the app gives each column. |\n"
    )

    def tables(self, story):
        return [f for f in story if isinstance(f, main._ReadableTable)]

    def cell_size(self, table):
        return table._cellvalues[1][1].style.fontSize

    def test_wrapped_table_starts_one_and_a_half_points_smaller(self):
        story = main.parse_markdown(
            f"{self.TABLE}\n<small>\n\n{self.TABLE}\n</small>\n\n{self.TABLE}"
        )
        normal, small, after = self.tables(story)
        self.assertEqual(self.cell_size(normal), 10.5)
        self.assertEqual(self.cell_size(small), 9.0)
        self.assertEqual(small._cellvalues[0][0].style.fontSize, 9.0)
        self.assertEqual(self.cell_size(after), 10.5)

    def test_tag_lines_without_blank_lines(self):
        story = main.parse_markdown(f"<small>\n{self.TABLE}</small>\nAfter.\n")
        (small,) = self.tables(story)
        self.assertEqual(self.cell_size(small), 9.0)
        self.assertEqual(story[-1].style.fontSize, 10.5)

    def test_tag_lines_never_print(self):
        story = main.parse_markdown(
            "Before.\n<small>\nInside.\n</small>\nAfter.\n\n<SMALL>\n\n- item\n\n</SMALL>\n"
        )
        texts = "\n".join(p.text for f in story for p in _paragraphs(f))
        self.assertNotIn("small", texts.lower())
        for word in ("Before.", "Inside.", "After.", "item"):
            self.assertIn(word, texts)

    def test_paragraphs_and_lists_match_the_small_table_size(self):
        story = main.parse_markdown("<small>\n\nInside.\n\n- item\n\n</small>\n\nAfter.\n")
        inside, items, after = story
        self.assertEqual(inside.style.fontSize, 9.0)
        self.assertEqual(_paragraphs(items)[0].style.fontSize, 9.0)
        self.assertEqual(after.style.fontSize, 10.5)

    STEPS = (
        "Intro paragraph.\n\n"
        "1. First step.\n\n"
        "   ```sh\n   pnpm db:reset\n   ```\n\n"
        "2. Second step.\n\n"
        "   > Literal text\n\n"
        "```sh\npnpm dev\n```\n\n"
        "Closing paragraph.\n"
    )

    def _spacings(self, flowable):
        """(spaceBefore, spaceAfter) of every non-paragraph block, nested ones included."""
        found = []
        if not isinstance(flowable, Paragraph):
            found.append((flowable.getSpaceBefore(), flowable.getSpaceAfter()))
        for child in main._stored_children(flowable):
            found.extend(self._spacings(child))
        return found

    def test_spacing_is_tighter_but_never_removed(self):
        normal = main.parse_markdown(self.STEPS)
        small = main.parse_markdown(f"<small>\n\n{self.STEPS}\n</small>\n")
        self.assertEqual(len(normal), len(small))
        # Paragraph spacing comes from the style.
        self.assertLess(small[0].style.spaceAfter, normal[0].style.spaceAfter)
        self.assertGreater(small[0].style.spaceAfter, 0)
        # Every other block, nested in a list item or not, keeps some space.
        pairs = list(zip(
            [s for f in normal for s in self._spacings(f)],
            [s for f in small for s in self._spacings(f)],
        ))
        self.assertTrue(pairs)
        for (normal_before, normal_after), (small_before, small_after) in pairs:
            self.assertLessEqual(small_before, normal_before)
            self.assertLessEqual(small_after, normal_after)
            self.assertEqual(small_before > 0, normal_before > 0)
            self.assertEqual(small_after > 0, normal_after > 0)
        self.assertTrue(any(s < n for (n, _), (s, _) in pairs) or any(
            s < n for (_, n), (_, s) in pairs))

    def _code_sizes(self, flowable):
        """(fontSize, leading) of every code block, nested ones included."""
        found = []
        if isinstance(flowable, Table) and not isinstance(flowable, main._ReadableTable):
            cell = flowable._cellvalues[0][0]
            if isinstance(cell, (Preformatted, XPreformatted)):
                found.append((cell.style.fontSize, cell.style.leading))
        for child in main._stored_children(flowable):
            found.extend(self._code_sizes(child))
        return found

    def test_code_shrinks_by_the_same_factor_as_prose(self):
        normal = main.parse_markdown(self.STEPS)
        small = main.parse_markdown(f"<small>\n\n{self.STEPS}\n</small>\n\n```\nafter\n```\n")
        factor = small[0].style.fontSize / normal[0].style.fontSize
        normal_code = [s for f in normal for s in self._code_sizes(f)]
        small_code = [s for f in small for s in self._code_sizes(f)]
        # Both fences, the one inside a list item and the top-level one.
        self.assertEqual(len(normal_code), 2)
        for (normal_size, normal_leading), (small_size, small_leading) in zip(normal_code, small_code):
            self.assertAlmostEqual(small_size, normal_size * factor)
            self.assertAlmostEqual(small_leading, normal_leading * factor)
        self.assertEqual(small_code[-1], normal_code[0])

    def test_code_padding_shrinks_with_its_type(self):
        fences = ("```\npnpm dev\n```\n", "```sh {1}\npnpm dev\npnpm db:reset\n```\n")
        for fence in fences:
            with self.subTest(fence=fence):
                (normal,) = main.parse_markdown(fence)
                (small,) = main.parse_markdown(f"<small>\n\n{fence}\n</small>\n")
                factor = small._cellvalues[0][0].style.fontSize / normal._cellvalues[0][0].style.fontSize
                self.assertLess(factor, 1)
                for row in (0, -1):
                    for attribute in ("topPadding", "bottomPadding"):
                        normal_padding = getattr(normal._cellStyles[row][0], attribute)
                        small_padding = getattr(small._cellStyles[row][0], attribute)
                        self.assertAlmostEqual(small_padding, normal_padding * factor)
                self.assertEqual(normal._cellStyles[0][0].topPadding, 8)

    def test_code_keeps_its_readable_floor(self):
        story = main.parse_markdown("<small>\n\n```\npnpm dev\n```\n", font_shrink=2.0)
        ((size, _leading),) = self._code_sizes(story[0])
        self.assertEqual(size, main.MIN_CODE_FONT_SIZE)

    def test_list_numbers_and_bullets_match_their_text(self):
        for marker in ("1.", "-"):
            with self.subTest(marker=marker):
                normal, small = (
                    main.parse_markdown(markdown)[0]
                    for markdown in (f"{marker} item\n", f"<small>\n{marker} item\n</small>\n")
                )
                self.assertEqual(normal._bulletFontSize, 10.5)
                self.assertEqual(small._bulletFontSize, 9.0)

    def test_spacing_outside_the_region_is_unchanged(self):
        story = main.parse_markdown(f"<small>\n\nInside.\n\n</small>\n\n{self.STEPS}")
        self.assertEqual(story[1].style.spaceAfter, 12)

    def test_unclosed_region_runs_to_the_end(self):
        story = main.parse_markdown(f"Before.\n\n<small>\n\nInside.\n\n{self.TABLE}")
        before, inside, table = story
        self.assertEqual(before.style.fontSize, 10.5)
        self.assertEqual(inside.style.fontSize, 9.0)
        self.assertEqual(self.cell_size(table), 9.0)

    def test_wrapped_table_keeps_the_readable_floor(self):
        story = main.parse_markdown(f"<small>\n\n{self.TABLE}\n</small>\n", font_shrink=2.0)
        (small,) = self.tables(story)
        self.assertEqual(self.cell_size(small), main.MIN_TABLE_FONT_SIZE)

    def test_shared_styles_are_not_mutated(self):
        styles = main.make_styles()
        small = main.small_styles(styles)
        self.assertEqual(styles["body"].fontSize, 10.5)
        self.assertEqual(styles["table_cell"].fontSize, 10.5)
        self.assertEqual(small["body"].name, styles["body"].name)


def _list_items(list_flowable):
    """Each ListItem's flowables, in order: the item's text and its blocks.

    ReportLab expands a multi-flowable ListItem into one indenter per
    flowable, and only the first of them carries the bullet.
    """
    items = []
    for indenter in list_flowable._content:
        if indenter._bullet is not None or not items:
            items.append([])
        items[-1].append(indenter._flowable)
    return items


class NestedListContent(unittest.TestCase):
    """Lines indented to an item's text column belong to that item."""

    STEPS = (
        "4. Open **Data Explorer**. Choose the dataset.\n"
        "5. Open the **Visualizations** tab. Set **Series label** to:\n"
        "\n"
        "   > Daily cases\n"
        "\n"
        "   and set **Color** to:\n"
        "\n"
        "   > #123456\n"
        "\n"
        "6. Return to the **Query** tab. Set **daily_new_cases** to **Sum**.\n"
        "   - **Before this change:** the styled series was dropped.\n"
        "   - **Now:** the bars stay `#123456`.\n"
        "7. Reload the page. The chart returns with the same label.\n"
    )

    def test_one_ordered_list_keeps_its_start_number(self):
        story = main.parse_markdown(self.STEPS)
        self.assertEqual([type(f).__name__ for f in story], ["ListFlowable"])
        steps = story[0]
        self.assertEqual(steps._bulletType, "1")
        self.assertEqual(str(steps._start), "4")
        items = _list_items(steps)
        self.assertEqual(len(items), 4)
        self.assertTrue(items[3][0].text.startswith("Reload the page."))

    def test_quotes_and_continuation_paragraph_render_inside_the_item(self):
        item = _list_items(main.parse_markdown(self.STEPS)[0])[1]
        self.assertEqual(
            [type(f).__name__ for f in item], ["Paragraph", "Table", "Paragraph", "Table"]
        )
        self.assertIn("Daily cases", item[1]._cellvalues[0][0].text)
        self.assertEqual(item[2].text, "and set <b>Color</b> to:")
        self.assertIn("#123456", item[3]._cellvalues[0][0].text)

    def test_nested_bullets_render_as_a_nested_list(self):
        item = _list_items(main.parse_markdown(self.STEPS)[0])[2]
        self.assertEqual([type(f).__name__ for f in item], ["Paragraph", "ListFlowable"])
        self.assertEqual(item[0].text, "Return to the <b>Query</b> tab. Set <b>daily_new_cases</b> to <b>Sum</b>.")
        nested = item[1]
        self.assertEqual(nested._bulletType, "bullet")
        self.assertEqual(len(_list_items(nested)), 2)

    def test_fenced_code_after_a_blank_line_renders_inside_the_item(self):
        story = main.parse_markdown(
            "1. Rebuild the database.\n"
            "\n"
            "   ```\n"
            "   pnpm db:reset\n"
            "\n"
            "   pnpm db:seed\n"
            "   ```\n"
            "\n"
            "2. Run `pnpm dev`.\n"
        )
        self.assertEqual([type(f).__name__ for f in story], ["ListFlowable"])
        first, second = _list_items(story[0])
        self.assertEqual([type(f).__name__ for f in first], ["Paragraph", "Table"])
        code = first[1]
        self.assertEqual(code._cellvalues[0][0].lines, ["pnpm db:reset", "", "pnpm db:seed"])
        self.assertTrue(second[0].text.startswith("Run "))

    def test_nested_blocks_are_narrowed_by_the_item_indent(self):
        blocks = "> quoted\n\n```\ncode\n```\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n"
        top_level = main.parse_markdown(blocks)
        nested = "".join(f"   {line}\n" if line else "\n" for line in blocks.splitlines())
        story = main.parse_markdown("1. Step.\n\n" + nested)
        _, *inside = _list_items(story[0])[0]
        self.assertEqual(len(inside), 3)
        for outer, inner in zip(top_level, inside):
            self.assertAlmostEqual(sum(inner._argW), sum(outer._argW) - 18, places=4)

    def test_unindented_text_after_a_blank_line_still_ends_the_list(self):
        story = main.parse_markdown("1. Step.\n\n   > quoted\n\nA new paragraph.\n")
        self.assertEqual([type(f).__name__ for f in story], ["ListFlowable", "Paragraph"])


class PDFDecorations(unittest.TestCase):
    """Real PDF checks catch missing, misplaced, unsafe, or leaking decorations."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "guide.md"
        self.source.write_text("BODYFIRST\n\n<div style=\"page-break-before: always;\"></div>\n\nBODYSECOND\n")
        from PIL import Image
        self.header = self.root / "header.png"
        self.watermark = self.root / "watermark.png"
        Image.new("RGB", (20, 5), "red").save(self.header)
        Image.new("RGB", (10, 20), "blue").save(self.watermark)

    def cli(self, *flags, output="result.pdf"):
        destination = self.root / output
        result = subprocess.run([sys.executable, main.__file__, str(self.source), "--out", str(destination), *map(str, flags)], capture_output=True, text=True)
        return result, destination

    def streams(self, path):
        import base64
        streams = []
        for match in re.finditer(rb"<<(.*?)>>\s*stream\r?\n(.*?)endstream", path.read_bytes(), re.S):
            dictionary, content = match.groups()
            if b"ASCII85Decode" in dictionary:
                content = base64.a85decode(content.strip(), adobe=True)
            if b"FlateDecode" in dictionary:
                content = zlib.decompress(content)
            if b"BT" in content and b" Tm" in content:
                streams.append(content)
        return streams

    def test_title_footer_repeats_the_first_h1_on_every_page(self):
        self.source.write_text("# **DOCUMENTTITLE**\n\n" + self.source.read_text())
        result, pdf = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = self.streams(pdf)
        self.assertEqual(len(pages), 2)
        self.assertEqual([page.count(b"DOCUMENTTITLE") for page in pages], [2, 1])
        for page in pages:
            self.assertRegex(page, rb"1 0 0 1 56\.2 24 Tm [^\n]*\(DOCUMENTTITLE\)")

    def test_title_footer_falls_back_to_input_filename_not_output(self):
        result, pdf = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(b"(guide)" in page for page in self.streams(pdf)))

    def test_title_footer_can_be_disabled_without_disabling_page_numbers(self):
        result, pdf = self.cli("--no-title-footer")
        self.assertEqual(result.returncode, 0, result.stderr)
        for number, page in enumerate(self.streams(pdf), 1):
            self.assertNotIn(b"(guide)", page)
            self.assertIn(f"({number} of 2)".encode(), page)

    def test_single_page_still_has_a_title_footer(self):
        self.source.write_text("# SINGLETITLE\n\nBody.\n")
        result, pdf = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = self.streams(pdf)
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].count(b"SINGLETITLE"), 2)
        self.assertNotIn(b"(1 of 1)", pages[0])
        self.assertNotIn(b"(1) Tj", pages[0])

    def test_custom_footer_replaces_the_default_footer(self):
        result, pdf = self.cli("--footer", "RIGHTSFOOTER")
        self.assertEqual(result.returncode, 0, result.stderr)
        for page in self.streams(pdf):
            self.assertNotIn(b"(guide)", page)
            self.assertNotIn(b"of 2", page)
            self.assertIn(b"RIGHTSFOOTER", page)

    def test_title_ignores_h1_inside_code_and_fits_long_titles(self):
        self.source.write_text("```\n# NOTTITLE\n```\n\n# " + "LONGTITLE " * 100 + "\n")
        result, pdf = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        page = self.streams(pdf)[0]
        footer = page[page.rfind(b"1 0 0 1 56.2 24 Tm"):]
        self.assertIn(b"LONGTITLE", footer)
        self.assertNotIn(b"NOTTITLE", footer)
        self.assertLess(len(footer), 400)

    def test_images_footer_and_callout_are_painted_in_the_pdf(self):
        result, pdf = self.cli(
            "--header", self.header, "--header-x", 235.5, "--header-y", 730,
            "--header-width", 141, "--header-opacity", .55,
            "--watermark", self.watermark, "--watermark-x", 72, "--watermark-y", 72,
            "--watermark-width", 100, "--watermark-opacity", .25,
            "--footer", '<font color="#94A4B8">RIGHTSFOOTER</font>',
            "--footer-x", 77.25, "--footer-y", 20, "--footer-width", 440, "--footer-opacity", .8,
            "--copyright-callout", "**NOTICEFIRST**. All rights reserved.", "--black-text")
        self.assertEqual(result.returncode, 0, result.stderr)
        streams = self.streams(pdf)
        self.assertEqual(len(streams), 2)
        for stream in streams:
            self.assertIn(b"100 0 0 200 72 72 cm", stream)
            self.assertIn(b"141 0 0 35.25 235.5 730 cm", stream)
            self.assertIn(b"77.25 20 cm", stream)
            self.assertIn(b"RIGHTSFOOTER", stream)
            alpha_states = dict(re.findall(rb"/(gRLs\d+)\s*<<\s*/ca ([.0-9]+)", pdf.read_bytes()))
            applied = re.findall(rb"/(gRLs\d+) gs", stream[:stream.index(b"RIGHTSFOOTER")])
            self.assertEqual([alpha_states[s] for s in applied if s in alpha_states][-1], b".8")
            self.assertLess(stream.index(b" Do"), stream.index(b"BODY"))
            self.assertIn(b".580392 .643137 .721569 rg", stream)
        self.assertIn(b"NOTICEFIRST", streams[0])
        self.assertNotIn(b"NOTICEFIRST", streams[1])
        self.assertLess(streams[0].index(b"NOTICEFIRST"), streams[0].index(b"BODYFIRST"))
        self.assertNotIn(b"of 2", streams[0])  # A custom --footer replaces the whole footer.
        self.assertIn(b"/ca .55", pdf.read_bytes())
        self.assertIn(b"/ca .25", pdf.read_bytes())
        self.assertIn(b"/ca .8", pdf.read_bytes())

    def test_default_footer_pairs_title_with_page_count(self):
        self.source.write_text("# Default Doc\n\n" + self.source.read_text())
        result, pdf = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = self.streams(pdf)
        self.assertEqual(len(pages), 2)
        for number, page in enumerate(pages, 1):
            self.assertIn(b"Default Doc", page)
            self.assertIn(f"({number} of 2)".encode(), page)

    def test_templated_footer_reserves_space_for_a_long_title(self):
        self.source.write_text("# " + "WindingTitle " * 20 + "\n\nRESERVEDBODY\n")
        result, pdf = self.cli("--footer", "${left}${title}")
        self.assertEqual(result.returncode, 0, result.stderr)
        page = self.streams(pdf)[0]
        self.assertIn(b"...", page)
        origins = re.findall(rb"1 0 0 1 ([0-9.]+) ([0-9.]+) cm", page)
        # One footer line stays inside the bottom margin, so the body does not move up.
        self.assertEqual(origins[2][1].decode(), "522.7")

    def test_templated_footer_interpolates_pages_title_and_markdown(self):
        self.source.write_text("# My Doc\n\n" + self.source.read_text())
        result, pdf = self.cli(
            "--footer", "${left}**LEFTBOLD** ${title}${center}Middle ${pageNum}${right}${pageNum} of ${totalPages}")
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = self.streams(pdf)
        self.assertEqual(len(pages), 2)
        for number, page in enumerate(pages, 1):
            self.assertIn(b"LEFTBOLD", page)
            self.assertIn(b"My Doc", page)
            self.assertIn(b"Middle", page)
            self.assertIn(f"({number} of 2)".encode(), page)
            self.assertNotIn(b"**", page)
            self.assertNotIn(b"${", page)

    def test_header_text_puts_the_page_count_at_the_top_right(self):
        self.source.write_text("# Placed Title\n\n" + self.source.read_text())
        result, pdf = self.cli(
            "--header-text", "${right}${pageNum} of ${totalPages}",
            "--header-text-x", "66", "--header-text-y", "746", "--header-text-width", "480",
            "--footer", "${left}Copyright${right}${title}")
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = self.streams(pdf)
        self.assertEqual(len(pages), 2)
        for number, page in enumerate(pages, 1):
            self.assertIn(f"({number} of 2)".encode(), page)
            self.assertNotIn(b"pages", page)
            self.assertIn(b"Placed Title", page)
            # The right half of a 480-point band at x=66 starts at 306.
            self.assertIn(b"306 746 cm", page)

    def test_a_right_aligned_title_stays_on_one_line_through_the_footer_midpoint(self):
        title = "Rejecting disposable-address and scripted sign-ups"
        self.source.write_text(f"# {title}\n\nBody\n")
        result, pdf = self.cli(
            "--footer", "${left}Copyright${right}${title}",
            "--footer-x", "66", "--footer-width", "480")
        self.assertEqual(result.returncode, 0, result.stderr)
        page = self.streams(pdf)[0]
        self.assertIn(title.encode(), page)
        self.assertNotIn(b"...", page)

    def test_a_title_past_the_footer_midpoint_is_one_line_with_an_ellipsis(self):
        self.source.write_text("# " + "W" * 80 + "\n\nBody\n")
        result, pdf = self.cli(
            "--footer", "${right}${title}", "--footer-x", "66", "--footer-width", "480")
        self.assertEqual(result.returncode, 0, result.stderr)
        page = self.streams(pdf)[0]
        self.assertIn(b"...", page)
        self.assertNotIn(b"W" * 80, page)
        # One text line: the ellipsis is not followed by another footer line of W's.
        self.assertEqual(page.count(b"..."), 1)

    def test_header_text_controls_require_the_template(self):
        result, _pdf = self.cli("--header-text-y", "746")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("header-text controls require --header-text", result.stderr)

    def test_decorated_output_is_deterministic_and_reserves_image_space(self):
        flags = ["--header", self.header, "--header-y", "700", "--header-width", "120",
            "--watermark", self.watermark, "--watermark-opacity", "0.1",
            "--footer", "Repeated rights notice", "--footer-y", "60", "--deterministic"]
        result, pdf = self.cli(*flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        original = pdf.read_bytes()
        # The header's lower edge is 700; body top is at most 690.
        body_stream = self.streams(pdf)[0]
        body_origin = re.findall(rb"1 0 0 1 ([0-9.]+) ([0-9.]+) cm", body_stream)[-1]
        self.assertLessEqual(float(body_origin[1]) + 16.5, 690)
        pdf.unlink()
        result, pdf = self.cli(*flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pdf.read_bytes(), original)

    def test_footer_opacity_also_applies_to_inline_code_background(self):
        result, pdf = self.cli("--footer", "`CODEFOOTER`", "--footer-opacity", "0.25")
        self.assertEqual(result.returncode, 0, result.stderr)
        stream = self.streams(pdf)[0]
        alpha_states = dict(re.findall(rb"/(gRLs\d+)\s*<<\s*/ca ([.0-9]+)", pdf.read_bytes()))
        applied = re.findall(rb"/(gRLs\d+) gs", stream[:stream.index(b"CODEFOOTER")])
        self.assertTrue(applied)
        self.assertEqual({alpha_states[s] for s in applied if s in alpha_states}, {b".25"})

    def test_html_callout_and_deterministic_output(self):
        flags = ["--copyright-callout", "<p><b>NOTICEHTML</b><br/>Reserved for readers.</p>", "--deterministic"]
        result, pdf = self.cli(*flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        original = pdf.read_bytes()
        pdf.unlink()
        result, pdf = self.cli(*flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pdf.read_bytes(), original)
        self.assertIn(b"NOTICEHTML", self.streams(pdf)[0])
        self.assertNotIn(b"<b>", self.streams(pdf)[0])

    def test_bad_decoration_options_fail_before_creating_output(self):
        bad_image = self.root / "bad.png"
        bad_image.write_text("not an image")
        for flags in [
            ["--header", self.root / "missing.png"], ["--watermark", "https://example.com/logo.png"],
            ["--header", bad_image], ["--header", self.header, "--header-opacity", "nan"],
            ["--header", self.header, "--header-opacity", "1.1"],
            ["--watermark", self.watermark, "--watermark-width", "0"],
            ["--footer", "text", "--footer-x", "-1"],
            ["--footer", "text", "--footer-width", "1000"],
            ["--copyright-callout", '<img src="https://example.com/remote.png"/>'],
            ["--footer", '<font name="Helvetica">bad</font>'],
            ["--footer", "${bogus}"], ["--footer", "${pageNum"], ["--footer", "${}"],
            ["--footer", "text", "--footer-width", "2"],
            ["--copyright-callout", "<script>alert(1)</script>"],
            ["--font-regular", bad_image], ["--font-bold", bad_image],
            ["--margin-left", "600"], ["--margin-top", "nan"],
        ]:
            with self.subTest(flags=flags):
                result, output = self.cli(*flags)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(output.exists())
                self.assertIn("error:", result.stderr.lower())
                self.assertNotIn("unrecognized arguments", result.stderr)

    def test_font_style_changes_do_not_reuse_a_different_family(self):
        import reportlab
        regular = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
        bold = regular.with_name("VeraBd.ttf")
        self.source.write_text("**BOLDMARK** *ITALICMARK*\n")
        main.convert_markdown_to_pdf(self.source, self.root / "first-family.pdf",
            font_regular=regular, font_bold=bold)
        output = main.convert_markdown_to_pdf(self.source, self.root / "second-family.pdf",
            font_regular=regular, font_italic=bold)
        stream = self.streams(output)[0]
        fonts = {name: face for face, name in re.findall(
            rb"/BaseFont /([^ ]+) [^>]*?/Name /([^ ]+)", output.read_bytes())}
        for marker, expected in ((b"BOLDMARK", b"BitstreamVeraSans-Roman"), (b"ITALICMARK", b"BitstreamVeraSans-Bold")):
            selected = re.findall(rb"/(F[^ ]+) [0-9.]+ Tf", stream[:stream.index(marker)])[-1]
            self.assertTrue(fonts[selected].endswith(expected), (marker, fonts[selected]))

    def test_custom_fonts_margins_and_defaults_restore_between_conversions(self):
        # The bundled font makes this test portable and independent of system fonts.
        import reportlab
        regular = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"
        bold = regular.with_name("VeraBd.ttf")
        result, pdf = self.cli("--font-regular", regular, "--font-bold", bold,
            "--font-italic", regular.with_name("VeraIt.ttf"), "--font-bold-italic", regular.with_name("VeraBI.ttf"),
            "--margin-left", 66, "--margin-right", 66, "--margin-top", 72, "--margin-bottom", 54)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"BitstreamVeraSans", pdf.read_bytes())
        self.assertIn(b"1 0 0 1 72 697.5 cm", self.streams(pdf)[0])
        before = (main.BODY_FONT, main.BODY_FONT_BOLD, main.BODY_FONT_ITALIC, main.HEADING_FONT, main.HEADING_FONT_BOLD, main.CONTENT_WIDTH, main.CONTENT_HEIGHT, main.LEFT_MARGIN, main.TOP_MARGIN)
        main.convert_markdown_to_pdf(self.source, self.root / "custom.pdf", font_regular=regular, font_bold=bold,
            margin_left=66, margin_top=72, deterministic=True)
        after = (main.BODY_FONT, main.BODY_FONT_BOLD, main.BODY_FONT_ITALIC, main.HEADING_FONT, main.HEADING_FONT_BOLD, main.CONTENT_WIDTH, main.CONTENT_HEIGHT, main.LEFT_MARGIN, main.TOP_MARGIN)
        self.assertEqual(after, before)
        first = main.convert_markdown_to_pdf(self.source, self.root / "default.pdf", deterministic=True).read_bytes()
        (self.root / "default.pdf").unlink()
        main.convert_markdown_to_pdf(self.source, self.root / "second-custom.pdf", font_regular=regular, margin_left=90)
        second = main.convert_markdown_to_pdf(self.source, self.root / "default.pdf", deterministic=True).read_bytes()
        self.assertEqual(first, second)


class HtmlTables(unittest.TestCase):
    """A raw HTML `<table>` renders as a table, with `colspan` merging cells,
    on its own or inside a callout, so a header can group the columns under
    it. GFM tables cannot span columns."""

    TABLE = (
        '<table>\n'
        '<tr><th colspan="2">Files</th><th colspan="2">Lines</th></tr>\n'
        '<tr><td>Changed</td><td>63</td><td>Added</td><td>8,231</td></tr>\n'
        '</table>'
    )

    @staticmethod
    def spans(table):
        return [cmd[1:3] for cmd in table._spanCmds]

    def test_parses_rows_cells_and_spans(self):
        rows = main.parse_html_table(self.TABLE)
        self.assertEqual(
            [[(c.text, c.colspan, c.header) for c in row] for row in rows],
            [[("Files", 2, True), ("Lines", 2, True)],
             [("Changed", 1, False), ("63", 1, False), ("Added", 1, False), ("8,231", 1, False)]],
        )

    def test_a_table_on_one_line_parses_the_same(self):
        one_line = self.TABLE.replace("\n", "")
        self.assertEqual(main.parse_html_table(one_line), main.parse_html_table(self.TABLE))

    def test_renders_a_table_with_spanned_header_cells(self):
        story = main.parse_markdown(f"Before.\n\n{self.TABLE}\n\nAfter.\n")
        tables = [f for f in story if isinstance(f, Table)]
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0]._argW), 4)
        self.assertEqual(self.spans(tables[0]), [((0, 0), (1, 0)), ((2, 0), (3, 0))])
        self.assertFalse(any("&lt;t" in str(getattr(f, "text", "")) for f in story))

    def test_a_callout_holding_a_table_boxes_its_heading_and_the_table(self):
        quoted = "\n".join(f"> {line}" for line in self.TABLE.splitlines())
        story = main.parse_markdown(f"> **Blast radius**\n>\n{quoted}\n")
        self.assertEqual(len(story), 1)
        box = story[0]
        self.assertIn(("BACKGROUND", (0, 0), (-1, -1), main.CALLOUT_FILL),
                      [cmd[:4] for cmd in box._bkgrndcmds])
        inner = box._cellvalues[0][0]
        self.assertIsInstance(inner[0], Paragraph)
        self.assertIn("Blast radius", inner[0].text)
        self.assertEqual(self.spans(inner[1]), [((0, 0), (1, 0)), ((2, 0), (3, 0))])

    def test_a_callout_holding_only_a_table_boxes_the_table(self):
        quoted = "\n".join(f"> {line}" for line in self.TABLE.splitlines())
        story = main.parse_markdown(f"{quoted}\n")
        self.assertEqual(len(story), 1)
        inner = story[0]._cellvalues[0][0]
        self.assertEqual(len(inner), 1)
        self.assertEqual(self.spans(inner[0]), [((0, 0), (1, 0)), ((2, 0), (3, 0))])

    def test_a_one_line_quoted_table_is_boxed_not_printed_as_markup(self):
        story = main.parse_markdown("> " + self.TABLE.replace("\n", "") + "\n")
        inner = story[0]._cellvalues[0][0]
        self.assertEqual(self.spans(inner[0]), [((0, 0), (1, 0)), ((2, 0), (3, 0))])

    def test_a_callout_table_fits_inside_the_box(self):
        quoted = "\n".join(f"> {line}" for line in self.TABLE.splitlines())
        box = main.parse_markdown(f"> **Blast radius**\n>\n{quoted}\n")[0]
        inner_table = box._cellvalues[0][0][1]
        self.assertLessEqual(sum(inner_table._argW), box._argW[0] - 24 + 0.01)

    def test_a_small_region_shrinks_the_callout_table(self):
        quoted = "\n".join(f"> {line}" for line in self.TABLE.splitlines())
        plain = main.parse_markdown(f"> **Blast radius**\n>\n{quoted}\n")[0]
        small = main.parse_markdown(f"<small>\n\n> **Blast radius**\n>\n{quoted}\n\n</small>\n")[0]
        size = lambda box: box._cellvalues[0][0][1]._cellvalues[1][0].style.fontSize
        self.assertLess(size(small), size(plain))

    def test_a_callout_table_uses_compact_rows(self):
        quoted = "\n".join(f"> {line}" for line in self.TABLE.splitlines())
        inner_table = main.parse_markdown(f"> **Blast radius**\n>\n{quoted}\n")[0]._cellvalues[0][0][1]
        self.assertEqual(inner_table._cellStyles[1][0].topPadding, 1)

    def test_border_zero_draws_no_lines_or_header_fill(self):
        borderless = self.TABLE.replace("<table>", '<table border="0">')
        table = main.parse_markdown(f"> {borderless.replace(chr(10), '')}\n")[0]._cellvalues[0][0][0]
        commands = [cmd[0] for cmd in table._linecmds] + [cmd[0] for cmd in table._bkgrndcmds]
        self.assertNotIn("GRID", commands)
        self.assertNotIn("BACKGROUND", commands)

    def test_a_table_without_border_zero_keeps_its_grid(self):
        table = main.parse_markdown(f"{self.TABLE}\n")[0]
        self.assertIn("GRID", [cmd[0] for cmd in table._linecmds])

    def test_a_prose_callout_is_still_one_paragraph(self):
        box = main.parse_markdown("> one\n> two\n")[0]
        self.assertIsInstance(box._cellvalues[0][0], Paragraph)


def _page_count(markdown: str, **options) -> int:
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "doc.md"
        source.write_text(markdown)
        output = Path(directory) / "doc.pdf"
        with contextlib.redirect_stdout(io.StringIO()):
            main.convert_markdown_to_pdf(source, output, **options)
        return len(re.findall(rb"/Type\s*/Page\b", output.read_bytes()))


def _cell_paddings(table: Table) -> dict[str, float]:
    """The padding ReportLab resolved for a body cell of `table`."""
    cell = table._cellStyles[1][0]
    return {
        "TOPPADDING": cell.topPadding,
        "BOTTOMPADDING": cell.bottomPadding,
        "LEFTPADDING": cell.leftPadding,
        "RIGHTPADDING": cell.rightPadding,
    }


class Density(unittest.TestCase):
    """`--relaxed` keeps the original look; `--compact` uses fewer pages.

    Compact drops body type 1 pt, scales headings by the same ratio, and
    tightens leading, spacing and padding, while keeping enough air to read.
    """

    BODY_STYLES = ("body", "bullet", "table_cell", "table_header", "quote_plain", "callout", "scheduled", "code")
    HEADINGS = ("title", "h2", "h3", "h4", "h5", "h6")

    def setUp(self):
        self.relaxed = main.make_styles(density=main.RELAXED)
        self.compact = main.make_styles(density=main.COMPACT)

    def test_relaxed_is_the_default_and_keeps_the_original_look(self):
        default = main.make_styles()
        for key, style in default.items():
            with self.subTest(style=key):
                other = self.relaxed[key]
                self.assertEqual(
                    (style.fontSize, style.leading, style.spaceBefore, style.spaceAfter),
                    (other.fontSize, other.leading, other.spaceBefore, other.spaceAfter),
                )
        self.assertEqual((self.relaxed["body"].fontSize, self.relaxed["body"].leading), (10.5, 16.5))
        self.assertEqual((self.relaxed["title"].fontSize, self.relaxed["h2"].fontSize), (21, 15))

    def test_compact_body_type_is_one_point_smaller(self):
        for key in self.BODY_STYLES:
            with self.subTest(style=key):
                self.assertAlmostEqual(self.compact[key].fontSize, self.relaxed[key].fontSize - 1)

    def test_compact_headings_shrink_in_proportion_to_the_body(self):
        ratio = self.compact["body"].fontSize / self.relaxed["body"].fontSize
        for key in self.HEADINGS:
            with self.subTest(style=key):
                self.assertAlmostEqual(self.compact[key].fontSize, self.relaxed[key].fontSize * ratio, places=1)
                self.assertAlmostEqual(self.compact[key].leading, self.relaxed[key].leading * ratio, places=1)
        sizes = [self.compact[key].fontSize for key in ("title", "h2", "h3", "h4")]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertGreater(sizes[-1], self.compact["body"].fontSize)

    def test_compact_is_tighter_but_still_breathes(self):
        body, cell = self.compact["body"], self.compact["table_cell"]
        self.assertLess(body.leading, self.relaxed["body"].leading)
        self.assertGreaterEqual(body.leading / body.fontSize, 1.5)
        self.assertGreaterEqual(cell.leading / cell.fontSize, 1.3)
        for key in ("body", "h2", "h3"):
            with self.subTest(style=key):
                for attribute in ("spaceBefore", "spaceAfter"):
                    relaxed = getattr(self.relaxed[key], attribute)
                    compact = getattr(self.compact[key], attribute)
                    self.assertLessEqual(compact, relaxed)
                    self.assertGreaterEqual(compact, relaxed * 0.6)

    def test_compact_tables_use_less_but_real_padding(self):
        header, rows = ["Term", "Meaning"], [["LTV", "What a customer is worth over a set horizon."]]
        paddings = {}
        for name, density in (("relaxed", main.RELAXED), ("compact", main.COMPACT)):
            with main._conversion_layout(margins=main.density_margins(density), fonts=None, density=density):
                table = main.render_table(header, rows, ["LEFT", "LEFT"], main.make_styles())
                paddings[name] = _cell_paddings(table)
                paddings[name]["space"] = table.spaceAfter
        for key in ("TOPPADDING", "LEFTPADDING", "space"):
            with self.subTest(padding=key):
                self.assertLess(paddings["compact"][key], paddings["relaxed"][key])
                self.assertGreaterEqual(paddings["compact"][key], 3)
        self.assertEqual(paddings["relaxed"]["TOPPADDING"], 6)

    def test_compact_keeps_the_line_length_and_trims_vertical_margins(self):
        relaxed, compact = main.density_margins(main.RELAXED), main.density_margins(main.COMPACT)
        self.assertEqual(relaxed, [main.LEFT_MARGIN, main.RIGHT_MARGIN, main.TOP_MARGIN, main.BOTTOM_MARGIN])
        self.assertEqual(compact[:2], relaxed[:2])
        self.assertLess(compact[2], relaxed[2])
        self.assertLessEqual(compact[3], relaxed[3])
        # The page number prints in the bottom margin, under the frame.
        self.assertGreater(compact[3], main.FOOTER_BASELINE + main.FOOTER_FONT_SIZE)

    def test_the_layout_scope_restores_the_density(self):
        with main._conversion_layout(margins=main.density_margins(main.COMPACT), fonts=None, density=main.COMPACT):
            self.assertIs(main._DENSITY, main.COMPACT)
        self.assertIs(main._DENSITY, main.RELAXED)

    def test_compact_documents_use_fewer_pages(self):
        section = (
            "## Section\n\nA paragraph of ordinary prose that wraps across the line a few times, "
            "long enough to show how leading and spacing add up over a page of reading.\n\n"
            "- First point that runs a little long\n- Second point\n- Third point\n\n"
            "| Column | Meaning |\n| --- | --- |\n"
            "| One | A table cell with a sentence of text in it. |\n"
            "| Two | Another table cell with a sentence of text. |\n\n"
        )
        markdown = "# Title\n\n" + section * 30
        relaxed = _page_count(markdown, density="relaxed")
        compact = _page_count(markdown, density="compact")
        # Prose-heavy reports measured 25-35% fewer pages; this sample is half
        # small tables, which save less, so the guard asks for at least 15%.
        self.assertLessEqual(compact, relaxed * 0.85)
        self.assertEqual(_page_count(markdown), relaxed)

    def test_an_unknown_density_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "doc.md"
            source.write_text("Text.\n")
            with self.assertRaisesRegex(ValueError, "density"):
                main.convert_markdown_to_pdf(source, Path(directory) / "doc.pdf", density="tiny")


class DensityFlags(unittest.TestCase):
    def _density(self, *arguments):
        with (
            unittest.mock.patch.object(sys, "argv", ["markdown-to-pdf", "input.md", *arguments]),
            unittest.mock.patch.object(main, "convert_markdown_to_pdf") as convert,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            main.main()
        return convert.call_args.kwargs["density"]

    def test_relaxed_is_the_default(self):
        self.assertEqual(self._density(), "relaxed")
        self.assertEqual(self._density("--relaxed"), "relaxed")

    def test_compact_flag_selects_compact(self):
        self.assertEqual(self._density("--compact"), "compact")

    def test_relaxed_and_compact_are_mutually_exclusive(self):
        with (
            unittest.mock.patch.object(sys, "argv", ["markdown-to-pdf", "input.md", "--relaxed", "--compact"]),
            unittest.mock.patch.object(main, "convert_markdown_to_pdf") as convert,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            self.assertRaises(SystemExit) as error,
        ):
            main.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("not allowed with argument", stderr.getvalue())
        convert.assert_not_called()

    def test_help_documents_both_densities(self):
        out = subprocess.run([sys.executable, main.__file__, "--help"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0)
        self.assertIn("--relaxed", out.stdout)
        self.assertIn("--compact", out.stdout)
        self.assertIn("--compact", out.stdout.split("Examples", 1)[-1])


class TableUrls(unittest.TestCase):
    """A long URL in a table wraps inside its column instead of running off the page."""

    URL = "https://sensortower.com/blog/2025-q4-unified-top-5-music-and-audio-revenue-europe-6013bc4c241bc16eb8396743"

    def test_urls_can_break_after_hyphens_and_dots(self):
        markup = main._table_markup(self.URL, 10)
        self.assertIn('2025-<font size="0"> </font>q4', markup)
        self.assertIn('sensortower.<font size="0"> </font>com', markup)

    def test_hyphenated_prose_is_left_alone(self):
        self.assertNotIn('<font size="0">', main._table_markup("a well-known e.g. term", 10))

    def test_a_spaced_slash_keeps_its_spaces(self):
        # "BIPA / CUBI" rendered as "BIPA /CUBI": the zero-size break after
        # the slash merged with the real space that followed it.
        self.assertNotIn('<font size="0">', main._table_markup("BIPA / CUBI", 10))
        cell = Paragraph(main._table_markup("BIPA / CUBI", 10), main.make_styles()["table_cell"])
        cell.wrap(500, 100)
        self.assertEqual(" ".join(cell.getPlainText().split()), "BIPA / CUBI")

    def test_an_unspaced_slash_still_offers_a_break(self):
        self.assertIn('ads/<font size="0"> </font>search', main._table_markup("ads/search", 10))

    def test_a_long_url_column_does_not_overflow(self):
        header = ["Metric", "Value", "Definition", "Date", "Source type", "URL"]
        rows = [["Europe active users", "~1.3M", "App active users, Europe, end of quarter",
                 "Q4 2025", "Third-party est. (Sensor Tower)", self.URL]]
        table = main.render_table(header, rows, ["LEFT"] * 6, main.make_styles())
        padding = _cell_paddings(table)
        for row in table._cellvalues:
            for cell, width in zip(row, table._colWidths):
                fresh = Paragraph(cell.text, cell.style)
                fresh.wrap(width - padding["LEFTPADDING"] - padding["RIGHTPADDING"], main.PAGE_HEIGHT)
                for line in fresh.blPara.lines:
                    extra = line[0] if fresh.blPara.kind == 0 else line.extraSpace
                    self.assertGreaterEqual(extra, -0.01, cell.text[:40])


if __name__ == "__main__":
    unittest.main(verbosity=2)
