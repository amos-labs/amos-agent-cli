import io
import os
import re
import unittest
from unittest.mock import patch

import terminal


class Screen(io.StringIO):
    def isatty(self):
        return True


class TerminalWrapTest(unittest.TestCase):
    def test_response_wraps_at_words_split_across_provider_chunks(self):
        for color in (False, True):
            screen = Screen()
            with patch.object(terminal, "terminal_columns", return_value=11), \
                 patch.object(terminal, "color_enabled", return_value=color):
                response = terminal.MarkdownOutput(screen)
                for chunk in ("read the ", "sen", "tence", "\nnext line"):
                    response.write(chunk)
                response.finish()
            self.assertEqual(screen.getvalue(), "read the\nsentence\nnext line")

    def test_request_block_reserves_its_margin_and_keeps_explicit_breaks(self):
        with patch.object(terminal, "terminal_columns", return_value=12), \
             patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertEqual(terminal.user_block("first word again\nlast", Screen()),
                             "› You\n│ first word\n│ again\n│ last")

    def test_markdown_styles_and_wide_glyphs_use_display_width(self):
        screen = Screen()
        with patch.object(terminal, "terminal_columns", return_value=8), \
             patch.object(terminal, "color_enabled", return_value=True):
            response = terminal.MarkdownOutput(screen)
            response.write("**四方** abc again\n")
        text = re.sub(r"\033\[[0-9;]*m", "", screen.getvalue())
        self.assertEqual(text, "四方 abc\nagain\n")

    def test_long_identifiers_and_redirected_output_keep_every_character(self):
        identifier = "a_very_long_identifier"
        with patch.object(terminal, "terminal_columns", return_value=7):
            self.assertIn(identifier, terminal.wrap_display(f"open {identifier} again", Screen()))
        pipe = io.StringIO()
        response = terminal.MarkdownOutput(pipe)
        text = f"open **{identifier}** again\n"
        response.write(text)
        response.finish()
        self.assertEqual(pipe.getvalue(), text)
