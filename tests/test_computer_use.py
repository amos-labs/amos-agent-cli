import json
import unittest
from unittest.mock import patch

import computer_use as computer


class ComputerUseTest(unittest.TestCase):
    def setUp(self):
        self.window = {"address": "0x123", "pid": 100, "title": "Example", "size": [300, 200], "at": [-400, 80]}

    def test_inspection_reads_named_private_window_without_focus(self):
        with (patch.object(computer, "private_windows", return_value=[self.window]),
              patch.object(computer, "gui_call", return_value="button Example") as gui):
            self.assertEqual(computer.desktop_inspect("0x123", 4), "button Example")
            gui.assert_called_once_with("inspect", pid=100, title="Example", offset=4)

    def test_no_input_without_a_private_display(self):
        with patch.dict("os.environ", {"SWAYSOCK": "/run/user/1000/host.sock"}), patch.object(computer, "command") as cmd:
            with self.assertRaisesRegex(ValueError, "private app display"):
                computer.desktop_type("0x123", "example input")
            cmd.assert_not_called()

    def test_focus_change_before_click_sends_no_button(self):
        window = dict(self.window, at=[40, 80], focused=True)
        with (patch.object(computer, "private_windows", side_effect=[[window], []]),
              patch.object(computer, "command") as cmd):
            with self.assertRaisesRegex(ValueError, "not focused"):
                computer.desktop_pointer("0x123", 25, 15, "left")
            cmd.assert_called_once_with(["swaymsg", "-r", "seat seat0 cursor set 65 95"])

    def test_personal_browser_is_excluded_from_native_reads(self):
        window = dict(self.window, initialClass="org.mozilla.firefox")
        with patch.object(computer, "private_windows", return_value=[window]):
            with self.assertRaisesRegex(ValueError, "isolated web page"):
                computer.desktop_inspect("0x123")

    def test_native_launcher_never_opens_web_urls(self):
        with patch.object(computer, "gui_call") as gui:
            with self.assertRaisesRegex(ValueError, "browser_open"):
                computer.desktop_open("https://example.org/")
            gui.assert_not_called()
