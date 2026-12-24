"""OCR integration and click-planning regressions; never send mouse input."""

import ctypes
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageFont

import autoplay as app


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(json.dumps(app.DEFAULT_CONFIG))
        self.image = Image.new("RGB", (1200, 800), "#554b40")

    def test_cancel_requires_handcard_context(self):
        boxes = [app.TextBox("取消", 700, 500, 70, 30)]
        planner = app.Planner(self.config)
        self.assertEqual(planner.plan(self.image, boxes), [])
        boxes.append(app.TextBox("是否使用手气卡？", 450, 350, 280, 35))
        self.assertEqual(planner.plan(self.image, boxes)[0].name, "cancel_handcard")

    def test_toolbar_trusteeship_is_only_clicked_once_per_round(self):
        boxes = [app.TextBox("托管", 150, 50, 60, 30)]
        planner = app.Planner(self.config)
        action = planner.plan(self.image, boxes)[0]
        planner.did_click(action)
        for _ in range(10):
            repeated_action = planner.plan(self.image, boxes)[0]
            self.assertEqual(repeated_action, action)
            self.assertIsNone(planner.observe([repeated_action], selection_visible=False))
        planner.trusteeship_enabled = True  # Simulate the visual confirmation.
        self.assertEqual(planner.plan(self.image, boxes), [])
        planner.did_click(app.Action("restart", "重新开始", 500, 600))
        self.assertEqual(planner.plan(self.image, boxes)[0].name, "trusteeship")

    def test_trusteeship_retries_until_blue_glow_confirms_success(self):
        button = app.TextBox("托管", 150, 50, 60, 30)
        boxes = [button]
        planner = app.Planner(self.config)
        action = planner.plan(self.image, boxes)[0]
        planner.did_click(action)
        self.assertFalse(planner.trusteeship_enabled)
        self.assertEqual(planner.plan(self.image, boxes)[0].name, "trusteeship")

        active = self.image.copy()
        draw = ImageDraw.Draw(active)
        draw.rectangle((button.x - 10, button.y - 10,
                        button.x + button.width + 10, button.y + button.height + 10),
                       outline="#0085ff", width=3)
        self.assertTrue(app.has_blue_glow(active, button))
        self.assertEqual(planner.plan(active, boxes), [])
        self.assertTrue(planner.trusteeship_enabled)

    def test_trusteeship_text_marker_confirms_success_without_button(self):
        planner = app.Planner(self.config)
        boxes = [app.TextBox("托管中...", 500, 350, 160, 30)]
        self.assertEqual(planner.plan(self.image, boxes), [])
        self.assertTrue(planner.trusteeship_enabled)

    def test_runner_retries_trusteeship_after_rejected_native_click_until_confirmed(self):
        target = app.GameWindow(123, "无名杀", (100, 200, 1200, 800))
        button = app.TextBox("托管", 150, 50, 60, 30)
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=False, auto_window=True)
        api = Mock(GetAsyncKeyState=Mock(return_value=0), GetForegroundWindow=Mock(return_value=123))
        config = json.loads(json.dumps(self.config))
        config["poll_seconds"] = 0.2
        events = []
        sleep_calls = []

        def record_click(_x, _y, _handle):
            events.append("click")
            return len(events) >= 3

        def record_sleep(_seconds):
            sleep_calls.append(None)
            if len(sleep_calls) >= 4:
                raise KeyboardInterrupt

        with patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "foreground_game", return_value=target), \
             patch.object(app, "capture_region", return_value=self.image), \
             patch.object(app, "windows_api", return_value=api), \
             patch.object(app, "window_at_point", return_value=target.handle), \
             patch.object(app, "click_screen", side_effect=record_click), \
             patch.object(app.pyautogui, "position", return_value=(10, 10)), \
             patch.object(app.time, "sleep", side_effect=record_sleep), \
             patch("builtins.print") as output:
            ocr.return_value.__enter__.return_value.recognize.side_effect = [
                [button], [button], [button],
                [button, app.TextBox("托管中...", 500, 350, 160, 30)],
            ]
            with self.assertRaises(KeyboardInterrupt):
                app.run(args, config)

        self.assertEqual(events, ["click", "click", "click"])
        messages = " ".join(str(call.args[0]) for call in output.call_args_list)
        self.assertIn("点击未送达", messages)
        self.assertIn("托管已确认", messages)

    def test_already_running_trusteeship_is_not_toggled_off(self):
        boxes = [app.TextBox("托管", 150, 50, 60, 30),
                 app.TextBox("托管中...", 500, 350, 150, 30)]
        self.assertEqual(app.Planner(self.config).plan(self.image, boxes), [])

    def test_ordinary_confirmation_is_not_an_ai_popup(self):
        boxes = [app.TextBox("确定", 700, 500, 70, 30)]
        planner = app.Planner(self.config)
        self.assertEqual(planner.plan(self.image, boxes), [])
        boxes.append(app.TextBox("AI 测试提示", 450, 350, 200, 35))
        self.assertEqual(planner.plan(self.image, boxes)[0].name, "ai_window")

    def test_selection_and_handcard_prevent_toolbar_clicks(self):
        toolbar = app.TextBox("托管", 150, 50, 60, 30)
        for text in ("选择武将", "是否使用手气卡？"):
            boxes = [toolbar, app.TextBox(text, 450, 350, 280, 35)]
            self.assertEqual(app.Planner(self.config).plan(self.image, boxes), [])

    def test_selection_heading_tolerates_ocr_prefix_error_only(self):
        for text in ("冼择角色", "洗择角色", "选样武将"):
            with self.subTest(text=text):
                heading = app.TextBox(text, 450, 250, 100, 25)
                self.assertEqual(app.find_selection_heading([heading], self.config["selection_texts"]), heading)
        for text in ("选择身份", "选择座位", "选择卡牌", "托管", "随便角色"):
            with self.subTest(text=text):
                self.assertIsNone(app.find_selection_heading(
                    [app.TextBox(text, 450, 250, 100, 25)], self.config["selection_texts"]))
        self.assertIsNone(app.find_selection_heading(
            [app.TextBox("冼择角色", 450, 250, 100, 25, standalone=False)], self.config["selection_texts"]))

    def test_misread_selection_title_does_not_click_toolbar(self):
        boxes = [app.TextBox("冼择角色", 450, 250, 100, 25),
                 app.TextBox("托管", 150, 50, 60, 30)]
        self.assertEqual(app.Planner(self.config).plan(self.image, boxes), [])

    def test_button_text_is_not_extracted_from_a_sentence(self):
        words = [{"text": char, "x": index * 30, "y": 10, "width": 25, "height": 30}
                 for index, char in enumerate("请点击重新开始")]
        boxes = app.text_boxes([{"words": words}], 1)
        self.assertIsNone(app.find_text(boxes, ["重新开始"]))
        self.assertIsNotNone(app.find_text(boxes, ["重新开始"], contains=True))

    def test_repeat_clicks_wait_for_retry_period(self):
        planner = app.Planner(self.config)
        action = app.Action("restart", "重新开始", 500, 500)
        planner.did_click(action)
        self.assertIsNone(planner.observe([action], selection_visible=False))
        planner.clicked["restart"] -= 10
        self.assertEqual(planner.observe([action], selection_visible=False), action)

    def test_configured_retry_waits_three_seconds(self):
        planner = app.Planner(self.config)
        action = app.Action("restart", "button", 500, 500)
        with patch.object(app.time, "monotonic", side_effect=[100, 102.9, 103]):
            planner.did_click(action)
            self.assertIsNone(planner.observe([action], selection_visible=False))
            self.assertEqual(planner.observe([action], selection_visible=False), action)

    def test_unconfirmed_character_selection_retries_same_card(self):
        anchor = app.TextBox(self.config["selection_texts"][0], 450, 250, 200, 35)
        planner = app.Planner(self.config)
        with patch.object(app, "find_character_cards", return_value=[(450, 350, 100, 200)]):
            first = planner.plan(self.image, [anchor])
            self.assertEqual(first[0].name, "selection_anchor")
            planner.did_click(first[0])
            retry = planner.plan(self.image, [anchor])
        self.assertEqual(retry, first)

    def test_selection_retry_relocates_after_layout_moves_and_waits_if_missing(self):
        anchor = app.TextBox("冼择角色", 450, 250, 100, 25)
        planner = app.Planner(self.config)
        planner.did_click(app.Action("selection_anchor", "随机选择武将", 500, 450))
        with patch.object(app, "find_character_cards", return_value=[(650, 350, 100, 150)]):
            retry = planner.plan(self.image, [anchor])
        self.assertEqual((retry[0].x, retry[0].y), (700, 425))
        with patch.object(app, "find_character_cards", return_value=[]):
            self.assertEqual(planner.plan(self.image, [anchor]), [])

    def test_selection_retry_also_waits_three_seconds(self):
        planner = app.Planner(self.config)
        action = app.Action("selection_anchor", "card", 500, 500)
        with patch.object(app.time, "monotonic", side_effect=[100, 102.9, 103]):
            planner.did_click(action)
            self.assertIsNone(planner.observe([action], selection_visible=True))
            self.assertEqual(planner.observe([action], selection_visible=True), action)

    def test_character_confirmation_prevents_reclicking_selected_card(self):
        anchor = app.TextBox(self.config["selection_texts"][0], 450, 250, 200, 35)
        confirm = app.TextBox(self.config["button_texts"]["selection_confirm"][0], 700, 600, 80, 35)
        planner = app.Planner(self.config)
        card = app.Action("selection_anchor", "card", 500, 500)
        planner.did_click(card)
        actions = planner.plan(self.image, [anchor, confirm])
        self.assertEqual([action.name for action in actions], ["selection_confirm"])
        self.assertTrue(planner.selection_confirm_seen)
        self.assertEqual(planner.plan(self.image, [anchor]), [])

    def test_next_scene_can_start_after_selection_finishes(self):
        planner = app.Planner(self.config)
        planner.did_click(app.Action("selection_anchor", "card", 500, 500))
        restart = app.TextBox(self.config["button_texts"]["restart"][0], 400, 500, 120, 30)
        actions = planner.plan(self.image, [restart])
        self.assertEqual(actions[0].name, "restart")
        self.assertEqual(planner.observe(actions, selection_visible=False), actions[0])

    def test_error_dialog_takes_priority_over_other_actions(self):
        planner = app.Planner(self.config)
        boxes = [
            app.TextBox("\u9519\u8bef\u6587\u4ef6: Error: ENOENT: no such file or directory", 20, 40, 500, 35),
            app.TextBox("\u786e\u5b9a", 700, 600, 80, 35),
            app.TextBox(self.config["button_texts"]["restart"][0], 400, 500, 120, 30),
        ]
        actions = planner.plan(self.image, boxes)
        self.assertEqual([action.name for action in actions], ["error_dialog"])
        self.assertEqual(app.error_popup_info(boxes), ("ENOENT", "ENOENT-no-such-file-or-directory"))

    def test_error_screenshot_uses_sequence_timestamp_and_summary(self):
        saved_names = []
        folder = Path("wrong_logs")

        def existing_files(_directory):
            return [Path(name) for name in saved_names]

        def record_image(_image, path, **_kwargs):
            saved_names.append(Path(path).name)

        with patch.object(app.Path, "mkdir"), \
             patch.object(app.Path, "iterdir", existing_files), \
             patch.object(app.Path, "exists", return_value=False), \
             patch.object(app.Image.Image, "save", record_image), \
             patch.object(app.time, "strftime", return_value="20261125-142215"):
            first = app.save_error_screenshot(self.image, "ENOENT-no-such-file-or-directory", folder)
            second = app.save_error_screenshot(self.image, "ENOENT-no-such-file-or-directory", folder)
        self.assertEqual(first.name, "001-20261125-142215-ENOENT-no-such-file-or-directory.png")
        self.assertEqual(second.name, "002-20261125-142215-ENOENT-no-such-file-or-directory.png")
        self.assertEqual(saved_names, [first.name, second.name])

    def test_error_popup_is_saved_dismissed_and_following_step_runs(self):
        target = app.GameWindow(123, "\u65e0\u540d\u6740", (100, 200, 1200, 800))
        error_boxes = [
            app.TextBox("\u9519\u8bef\u6587\u4ef6: Error: ENOENT: no such file or directory", 20, 40, 500, 35),
            app.TextBox("\u786e\u5b9a", 700, 600, 80, 35),
        ]
        next_step_boxes = [app.TextBox(self.config["button_texts"]["restart"][0], 400, 500, 120, 30)]
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=False, auto_window=True)
        events = []

        def record_save(_screenshot, _summary):
            events.append("save")
            return Path("wrong_logs/001-test-ENOENT.png")

        def record_click(*coordinates):
            events.append(("click", coordinates))
            return True

        def record_screen_click(x, y, _handle):
            events.append(("click", (x, y)))
            return True

        with patch.object(app, "save_error_screenshot", side_effect=record_save) as save, \
             patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "foreground_game", side_effect=[target, target, target, target]), \
             patch.object(app, "capture_region", return_value=self.image), \
             patch.object(app, "windows_api", return_value=Mock(GetAsyncKeyState=Mock(return_value=0), GetForegroundWindow=Mock(return_value=123))), \
             patch.object(app, "window_at_point", return_value=target.handle), \
             patch.object(app.pyautogui, "position"), \
             patch.object(app, "click_screen", side_effect=record_screen_click), \
             patch.object(app.time, "sleep", side_effect=[None, KeyboardInterrupt]), \
             patch("builtins.print"):
            ocr.return_value.__enter__.return_value.recognize.side_effect = [error_boxes, next_step_boxes]
            with self.assertRaises(KeyboardInterrupt):
                app.run(args, self.config)
        save.assert_called_once_with(self.image, "ENOENT-no-such-file-or-directory")
        self.assertEqual(events, ["save", ("click", (840, 817)), ("click", (560, 715))])

    def test_runner_sends_click_at_screen_coordinates(self):
        target = app.GameWindow(123, "无名杀", (100, 200, 1200, 800))
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=True, auto_window=True)
        with patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "foreground_game", return_value=target), \
             patch.object(app, "capture_region", return_value=self.image), \
             patch.object(app, "windows_api", return_value=Mock(GetAsyncKeyState=Mock(return_value=0), GetForegroundWindow=Mock(return_value=123))), \
             patch.object(app, "window_at_point", return_value=target.handle), \
             patch.object(app.pyautogui, "position"), \
             patch.object(app, "click_screen", return_value=True) as click, \
             patch("builtins.print"):
            ocr.return_value.__enter__.return_value.recognize.return_value = [
                app.TextBox("重新开始", 400, 500, 120, 30)]
            app.run(args, self.config)
            click.assert_called_once_with(560, 715, target.handle)

    def test_runner_activates_background_game_and_rescans_before_clicking(self):
        target = app.GameWindow(123, "无名杀", (100, 200, 1200, 800))
        button = app.TextBox("重新开始", 400, 500, 120, 30)
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=True, auto_window=True)
        with patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "foreground_game", side_effect=[None, target, target]), \
             patch.object(app, "visible_game", return_value=target), \
             patch.object(app.ImageGrab, "grab", side_effect=OSError("no background capture")), \
             patch.object(app, "capture_region", return_value=self.image), \
             patch.object(app, "windows_api", return_value=Mock(GetAsyncKeyState=Mock(return_value=0))), \
             patch.object(app, "target_is_foreground", side_effect=[False, True]), \
             patch.object(app, "activate_target", return_value=True) as activate, \
             patch.object(app, "window_at_point", return_value=target.handle), \
             patch.object(app.pyautogui, "position", return_value=(10, 10)), \
             patch.object(app, "click_screen", return_value=True) as click, \
             patch("builtins.print"):
            ocr.return_value.__enter__.return_value.recognize.side_effect = [[button], [button]]
            app.run(args, self.config)

        activate.assert_called_once_with(target.handle)
        self.assertEqual(ocr.return_value.__enter__.return_value.recognize.call_count, 2)
        click.assert_called_once_with(560, 715, target.handle)

    def test_runner_discards_click_after_focus_changes(self):
        target = app.GameWindow(123, "无名杀", (100, 200, 1200, 800))
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=True, auto_window=True)
        with patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "foreground_game", side_effect=[target, None]), \
             patch.object(app, "capture_region", return_value=self.image), \
             patch.object(app, "windows_api", return_value=Mock(GetAsyncKeyState=Mock(return_value=0), GetForegroundWindow=Mock(return_value=123))), \
             patch.object(app.pyautogui, "position"), \
             patch.object(app, "click_screen") as click, \
             patch("builtins.print"):
            ocr.return_value.__enter__.return_value.recognize.return_value = [
                app.TextBox("重新开始", 400, 500, 120, 30)]
            app.run(args, self.config)
            click.assert_not_called()


class RegionTests(unittest.TestCase):
    def setUp(self):
        self.bounds = (-1920, -1080, 4480, 2680)
        self.window = app.GameWindow(123, "Custom game title", (-1800, -900, 1200, 800))
        self.selected = app.SelectedRegion(self.window, (100, 100, 900, 600))
        self.user32 = Mock()
        self.user32.GetForegroundWindow.return_value = self.window.handle
        self.user32.GetAncestor.return_value = 0
        self.user32.GetAsyncKeyState.return_value = 0
        self.api_patch = patch.object(app, "windows_api", return_value=self.user32)
        self.api_patch.start()
        self.addCleanup(self.api_patch.stop)

    def test_reverse_drag_across_negative_monitor_coordinates(self):
        self.assertEqual(app.drag_rect((-300, -100), (-1700, -800), self.bounds),
                         (-1700, -800, 1400, 700))
        self.assertEqual(app.drag_rect((-2500, -1300), (-1000, -500), self.bounds),
                         (-1920, -1080, 920, 580))
        self.assertIsNone(app.drag_rect((-100, 20), (-100, 20), self.bounds))

    def test_capture_uses_absolute_negative_bbox_and_all_screens(self):
        with patch.object(app.ImageGrab, "grab", return_value=Image.new("RGB", (900, 600))) as grab:
            screenshot = app.capture_region((-1700, -800, 900, 600))
        grab.assert_called_once_with(bbox=(-1700, -800, -800, -200), all_screens=True)
        self.assertEqual(screenshot.size, (900, 600))

    def test_background_capture_uses_the_game_window_when_available(self):
        target = app.GameWindow(123, self.window.title, (-1700, -800, 900, 600))
        image = Image.new("RGB", (900, 600))
        with patch.object(app.ImageGrab, "grab", return_value=image) as grab:
            screenshot, from_window = app.capture_target(target, background=True)
        self.assertEqual(screenshot.size, image.size)
        self.assertEqual(screenshot.getpixel((0, 0)), image.getpixel((0, 0)))
        self.assertTrue(from_window)
        grab.assert_called_once_with(bbox=(-1700, -800, -800, -200), window=target.handle)

    def test_binding_clips_crop_to_window_and_stores_relative_offset(self):
        with patch.object(app, "window_at_point", return_value=self.window.handle), \
             patch.object(app, "window_info", return_value=self.window):
            selected = app.bind_region((-1900, -1000, 1100, 800))
        self.assertEqual(selected, app.SelectedRegion(self.window, (0, 0, 1000, 700)))

    def test_binding_rejects_desktop_and_small_overlap(self):
        def desktop_class(_handle, buffer, _length):
            buffer.value = "WorkerW"

        with patch.object(app, "window_at_point", return_value=self.window.handle), \
             patch.object(app, "window_info", return_value=self.window):
            with self.assertRaisesRegex(RuntimeError, "太小"):
                app.bind_region((-1750, -850, 100, 100))
            self.user32.GetClassNameW.side_effect = desktop_class
            with self.assertRaisesRegex(RuntimeError, "应用窗口"):
                app.bind_region((-1750, -850, 900, 600))

    def test_selected_crop_follows_window_to_another_monitor(self):
        moved = app.GameWindow(self.window.handle, self.window.title, (300, 200, 1200, 800))
        with patch.object(app, "window_info", return_value=moved), \
             patch.object(app, "desktop_rect", return_value=self.bounds):
            self.assertEqual(app.selected_game(self.selected),
                             app.GameWindow(123, self.window.title, (400, 300, 900, 600)))

    def test_selected_window_pauses_after_focus_resize_or_disappearance(self):
        with patch.object(app, "window_info", return_value=self.window), \
             patch.object(app, "desktop_rect", return_value=self.bounds):
            self.user32.GetForegroundWindow.return_value = 999
            self.assertIsNone(app.selected_game(self.selected))
        self.user32.GetForegroundWindow.return_value = self.window.handle
        for window in (None, app.GameWindow(123, self.window.title, (-1800, -900, 1300, 900)),
                       app.GameWindow(123, self.window.title, (-2600, -900, 1200, 800))):
            with self.subTest(window=window), \
                 patch.object(app, "window_info", return_value=window), \
                 patch.object(app, "desktop_rect", return_value=self.bounds):
                self.assertIsNone(app.selected_game(self.selected))

    def test_owned_game_dialog_is_allowed(self):
        self.user32.GetForegroundWindow.return_value = 456
        self.user32.GetAncestor.return_value = self.window.handle
        with patch.object(app, "window_info", return_value=self.window), \
             patch.object(app, "desktop_rect", return_value=self.bounds):
            self.assertEqual(app.selected_game(self.selected),
                             app.GameWindow(456, self.window.title, (-1700, -800, 900, 600)))

    def test_auto_window_mode_finds_games_on_secondary_monitor(self):
        def game_class(_handle, buffer, _length):
            buffer.value = "Chrome_WidgetWin_1"

        self.user32.GetClassNameW.side_effect = game_class
        window = app.GameWindow(123, "无名杀", self.window.rect)
        with patch.object(app, "window_info", return_value=window), \
             patch.object(app, "desktop_rect", return_value=self.bounds):
            self.assertEqual(app.foreground_game(app.DEFAULT_CONFIG), window)

    def test_visible_game_finds_title_matched_background_window(self):
        target = app.GameWindow(123, "无名杀", self.window.rect)

        def enum_windows(callback, _lparam):
            callback(target.handle, 0)
            return True

        def game_class(_handle, buffer, _length):
            buffer.value = "Chrome_WidgetWin_1"

        self.user32.EnumWindows.side_effect = enum_windows
        self.user32.GetClassNameW.side_effect = game_class
        with patch.object(app, "window_info", return_value=target), \
             patch.object(app, "desktop_rect", return_value=self.bounds):
            self.assertEqual(app.visible_game(app.DEFAULT_CONFIG), target)

    def test_runner_only_captures_selected_crop_and_clicks_negative_coordinates(self):
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=True, auto_window=False)
        image = Image.new("RGB", (900, 600))
        target = app.GameWindow(123, self.window.title, (-1700, -800, 900, 600))
        with patch.object(app, "select_region", return_value=self.selected) as select, \
             patch.object(app, "selected_game", return_value=target), \
             patch.object(app, "foreground_game") as auto_target, \
             patch.object(app, "capture_region", return_value=image) as capture, \
             patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "window_at_point", return_value=123), \
             patch.object(app.pyautogui, "position", return_value=(10, 10)), \
             patch.object(app, "click_screen", return_value=True) as click, \
             patch("builtins.print"):
            ocr.return_value.__enter__.return_value.recognize.return_value = [
                app.TextBox("重新开始", 200, 300, 120, 30)]
            app.run(args, app.DEFAULT_CONFIG)
        select.assert_called_once_with()
        auto_target.assert_not_called()
        capture.assert_called_once_with(target.rect)
        click.assert_called_once_with(-1440, -485, target.handle)

    def test_cancelling_selection_never_starts_ocr_or_clicks(self):
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=True)
        with patch.object(app, "select_region", return_value=None), \
             patch.object(app, "WindowsOcr") as ocr, \
             patch.object(app, "click_screen") as click:
            app.run(args, app.DEFAULT_CONFIG)
        ocr.assert_not_called()
        click.assert_not_called()

    def test_runner_rejects_obscured_or_out_of_crop_clicks(self):
        args = SimpleNamespace(command="run", text=None, dry_run=False, once=True, auto_window=True)
        target = app.GameWindow(123, self.window.title, (-1700, -800, 900, 600))
        for action in (app.Action("restart", "重新开始", 260, 315),
                       app.Action("restart", "重新开始", 901, 315)):
            with self.subTest(action=action), \
                 patch.object(app, "foreground_game", return_value=target), \
                 patch.object(app, "capture_region", return_value=Image.new("RGB", (900, 600))), \
                 patch.object(app, "WindowsOcr"), \
                 patch.object(app.Planner, "plan", return_value=[action]), \
                 patch.object(app, "window_at_point", return_value=999), \
                 patch.object(app.pyautogui, "position", return_value=(10, 10)), \
                 patch.object(app, "click_screen") as click, \
                 patch("builtins.print"):
                app.run(args, app.DEFAULT_CONFIG)
                click.assert_not_called()

    def test_native_mouse_input_handles_negative_monitor_coordinates(self):
        self.user32.SetCursorPos.return_value = True
        self.user32.SendInput.return_value = 1

        def get_cursor(pointer):
            point = ctypes.cast(pointer, ctypes.POINTER(app.wintypes.POINT)).contents
            point.x, point.y = -1440, -485
            return True

        self.user32.GetCursorPos.side_effect = get_cursor
        with patch.object(app, "window_at_point", return_value=123):
            self.assertTrue(app.click_screen(-1440, -485, 123))

        self.user32.SetCursorPos.assert_called_once_with(-1440, -485)
        self.assertEqual(self.user32.SendInput.call_count, 2)
        down, up = [call.args[1]._obj for call in self.user32.SendInput.call_args_list]
        self.assertEqual((down.mi.dwFlags, up.mi.dwFlags), (0x0002, 0x0004))

    def test_native_mouse_input_refuses_moved_cursor_or_other_window(self):
        self.user32.SetCursorPos.return_value = True

        def get_wrong_cursor(pointer):
            point = ctypes.cast(pointer, ctypes.POINTER(app.wintypes.POINT)).contents
            point.x, point.y = -1439, -485
            return True

        self.user32.GetCursorPos.side_effect = get_wrong_cursor
        with patch.object(app, "window_at_point", return_value=123):
            self.assertFalse(app.click_screen(-1440, -485, 123))
        self.user32.SendInput.assert_not_called()

    def test_native_mouse_input_reasserts_cursor_after_a_race(self):
        self.user32.SetCursorPos.return_value = True

        def write_cursor(x, y):
            def get_cursor(pointer):
                point = ctypes.cast(pointer, ctypes.POINTER(app.wintypes.POINT)).contents
                point.x, point.y = x, y
                return True
            return get_cursor

        cursor_reads = iter([
            write_cursor(-1439, -485),
            write_cursor(-1440, -485),
        ])
        self.user32.GetCursorPos.side_effect = lambda pointer: next(cursor_reads)(pointer)
        self.user32.SendInput.return_value = 1
        with patch.object(app, "window_at_point", return_value=123):
            self.assertTrue(app.click_screen(-1440, -485, 123))

        self.assertEqual(self.user32.SetCursorPos.call_count, 2)
        self.assertEqual(self.user32.SendInput.call_count, 2)


class OcrIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = app.WindowsOcr(1.5)
        cls.font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 32)

    @classmethod
    def tearDownClass(cls):
        cls.ocr.close()

    def render_scene(self, caption, buttons):
        image = Image.new("RGB", (1200, 800), "#5a5148")
        draw = ImageDraw.Draw(image)
        draw.text((350, 250), caption, font=self.font, fill="white")
        for label, x, y in buttons:
            draw.rounded_rectangle((x - 15, y - 10, x + 200, y + 55), radius=8, fill="#27231f")
            draw.text((x, y), label, font=self.font, fill="white")
        return image

    def test_real_ocr_scene_detection_and_click_coordinates(self):
        cases = [
            ("游戏结束", [("重新开始", 450, 550)], "restart"),
            ("是否使用手气卡？", [("确定", 350, 550), ("取消", 650, 550)], "cancel_handcard"),
            ("AI 测试提示", [("知道了", 450, 550)], "ai_window"),
            ("游戏进行中", [("托管", 150, 50)], "trusteeship"),
        ]
        for caption, buttons, expected in cases:
            with self.subTest(scene=expected):
                image = self.render_scene(caption, buttons)
                boxes = self.ocr.recognize(image)
                actions = app.Planner(app.DEFAULT_CONFIG).plan(image, boxes)
                self.assertTrue(actions, [box.text for box in boxes if box.standalone])
                self.assertEqual(actions[0].name, expected)
                wanted = next(item for item in buttons if app.normalize(item[0]) == app.normalize(actions[0].label))
                self.assertTrue(wanted[1] <= actions[0].x <= wanted[1] + 200)
                self.assertTrue(wanted[2] <= actions[0].y <= wanted[2] + 55)

    def test_real_game_screenshot_at_different_sizes(self):
        path = Path(__file__).with_name("templates") / "ai_window.png"
        if not path.exists():
            self.skipTest("Existing game screenshot is not present")
        with Image.open(path) as source:
            original = source.convert("RGB")
        for scale in (0.75, 1.0, 1.25):
            with self.subTest(scale=scale):
                image = original.resize(tuple(round(side * scale) for side in original.size))
                boxes = self.ocr.recognize(image)
                self.assertIsNotNone(app.find_text(boxes, ["托管"]))
                anchor = app.find_selection_heading(boxes, app.DEFAULT_CONFIG["selection_texts"])
                self.assertIsNotNone(anchor)
                cards = app.find_character_cards(image, anchor, boxes)
                self.assertEqual(len(cards), 3, cards)
                for x, y, width, height in cards:
                    cx, cy = (x + width / 2) / scale, (y + height / 2) / scale
                    self.assertTrue(607 < cy < 790, (cx, cy))
                    self.assertTrue(any(left < cx < right for left, right in
                                        [(520, 656), (672, 808), (826, 962)]), (cx, cy))
                actions = app.Planner(app.DEFAULT_CONFIG).plan(image, boxes)
                self.assertEqual(actions[0].name, "selection_anchor")

    def test_identity_selection_screenshot_at_different_sizes_and_positions(self):
        path = Path(__file__).with_name("templates") / "identity_selection.png"
        with Image.open(path) as source:
            original = source.convert("RGB")
        portraits = [(left, 356, left + 92, 478) for left in (241, 343, 445, 548, 649)]
        portraits += [(left, 491, left + 92, 613) for left in (292, 394, 496, 598)]
        for scale, offset in ((0.75, (0, 0)), (1.0, (0, 0)), (1.25, (0, 0)), (1.0, (87, 43))):
            with self.subTest(scale=scale, offset=offset):
                resized = original.resize(tuple(round(side * scale) for side in original.size),
                                          Image.Resampling.LANCZOS)
                image = Image.new("RGB", (resized.width + offset[0] + 15,
                                          resized.height + offset[1] + 15), "#554b40")
                image.paste(resized, offset)
                boxes = self.ocr.recognize(image)
                anchor = app.find_selection_heading(boxes, app.DEFAULT_CONFIG["selection_texts"])
                self.assertIsNotNone(anchor, [box.text for box in boxes if box.standalone])
                cards = app.find_character_cards(image, anchor, boxes)
                self.assertEqual(len(cards), 9, cards)
                found = set()
                for x, y, width, height in cards:
                    cx = (x + width / 2 - offset[0]) / scale
                    cy = (y + height / 2 - offset[1]) / scale
                    matches = [index for index, (left, top, right, bottom) in enumerate(portraits)
                               if left + 15 < cx < right - 15 and top + 15 < cy < bottom - 30]
                    self.assertEqual(len(matches), 1, (cx, cy))
                    found.update(matches)
                self.assertEqual(len(found), 9)

                planner = app.Planner(app.DEFAULT_CONFIG)
                for card in cards:
                    with patch.object(app.random, "choice", return_value=card):
                        action = planner.plan(image, boxes)[0]
                    self.assertEqual(action.name, "selection_anchor")
                    self.assertEqual((action.x, action.y), (card[0] + card[2] // 2, card[1] + card[3] // 2))
                planner.did_click(action)
                confirm = app.TextBox("确定", 400, image.height - 70, 70, 25)
                actions = planner.plan(image, boxes + [confirm])
                self.assertEqual([item.name for item in actions], ["selection_confirm"])
                self.assertEqual(planner.plan(image, boxes), [])

    def test_worker_recovers_from_unreadable_image(self):
        self.ocr.process.stdin.write(json.dumps({"png": "invalid png"}) + "\n")
        self.ocr.process.stdin.flush()
        with self.assertRaises(RuntimeError):
            self.ocr._response()
        image = self.render_scene("游戏结束", [("再战", 450, 550)])
        self.assertIsNotNone(app.find_text(self.ocr.recognize(image), ["再战"]))


if __name__ == "__main__":
    unittest.main()
