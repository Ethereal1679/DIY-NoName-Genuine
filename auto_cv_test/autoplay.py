"""框选任意显示器上的游戏区域，用中文 OCR 自动识别并点击。"""

from __future__ import annotations

import argparse
import base64
import copy
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import io
from pathlib import Path
import queue
import random
import re
import subprocess
import sys
import threading
import time
import unicodedata
from typing import Any

# Screenshot pixels and mouse coordinates must use the same DPI coordinate space.
if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        ctypes.windll.user32.SetProcessDPIAware()

try:
    import cv2
    import numpy as np
    import pyautogui
    from PIL import Image, ImageDraw, ImageGrab
except ImportError as exc:
    raise SystemExit(
        f"缺少依赖 {exc.name}。请运行：python -m pip install -r "
        f'"{Path(__file__).with_name("requirements.txt")}"'
    ) from exc


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG: dict[str, Any] = {
    "window_titles": ["无名杀", "noname"],
    "poll_seconds": 0.8,
    "ocr_scale": 1.5,
    "retry_seconds": 3.0,
    "release_scans": 3,
    "button_texts": {
        "restart": ["重新开始", "再来一局", "再战"],
        "cancel_handcard": ["取消", "不使用", "放弃"],
        "trusteeship": ["托管"],
        "ai_window": ["确定", "确认", "知道了", "我知道了", "关闭"],
        "selection_confirm": ["确定", "确认", "开始游戏"],
    },
    "selection_texts": ["选择武将", "请选择武将", "选择角色", "请选择角色"],
    "ai_context_texts": ["AI", "人工智能"],
}


def load_config() -> dict[str, Any]:
    config = json.loads(json.dumps(DEFAULT_CONFIG, ensure_ascii=False))
    path = ROOT / "config.json"
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"配置文件无法读取：{exc}") from exc
        buttons = saved.pop("button_texts", {})
        config.update(saved)
        config["button_texts"].update(buttons)
    return config


def normalize(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold()
                   if char.isalnum())


@dataclass(frozen=True)
class TextBox:
    text: str
    x: int
    y: int
    width: int
    height: int
    standalone: bool = True

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2


@dataclass(frozen=True)
class Action:
    name: str
    label: str
    x: int
    y: int


def text_boxes(lines: list[dict[str, Any]], scale: float) -> list[TextBox]:
    """Join adjacent OCR words, without merging across separate buttons."""
    boxes: list[TextBox] = []
    seen: set[tuple[str, int, int, int, int]] = set()
    clusters: list[list[dict[str, Any]]] = []
    for line in lines:
        cluster: list[dict[str, Any]] = []
        for word in line.get("words", []):
            if cluster:
                previous = cluster[-1]
                horizontal_gap = word["x"] - previous["x"] - previous["width"]
                vertical_gap = word["y"] - previous["y"] - previous["height"]
                gap_limit = max(10, word["height"] * 0.9)
                if horizontal_gap > gap_limit or vertical_gap > gap_limit:
                    clusters.append(cluster)
                    cluster = []
            cluster.append(word)
        if cluster:
            clusters.append(cluster)
    for words in clusters:
        for start in range(len(words)):
            group: list[dict[str, Any]] = []
            for end, word in enumerate(words[start : start + 12], start=start):
                group.append(word)
                left = min(item["x"] for item in group)
                top = min(item["y"] for item in group)
                right = max(item["x"] + item["width"] for item in group)
                bottom = max(item["y"] + item["height"] for item in group)
                text = "".join(item["text"] for item in group)
                key = (normalize(text), round(left / scale), round(top / scale),
                       max(1, round((right - left) / scale)),
                       max(1, round((bottom - top) / scale)))
                if key not in seen:
                    seen.add(key)
                    boxes.append(TextBox(text, *key[1:], standalone=start == 0 and end == len(words) - 1))
    return boxes


class WindowsOcr:
    """Reuse the installed Windows Chinese OCR engine in one hidden process."""

    def __init__(self, scale: float) -> None:
        if sys.platform != "win32":
            raise RuntimeError("此脚本使用 Windows 自带的中文 OCR，需要在 Windows 上运行。")
        self.scale = scale
        self.responses: queue.Queue[str | None] = queue.Queue()
        self.stderr: list[str] = []
        self.process = subprocess.Popen(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "windows_ocr.ps1")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW,
        )

        def read_stdout() -> None:
            assert self.process.stdout is not None
            for line in self.process.stdout:
                self.responses.put(line)
            self.responses.put(None)

        def read_stderr() -> None:
            assert self.process.stderr is not None
            for line in self.process.stderr:
                self.stderr.append(line.rstrip())
                self.stderr[:] = self.stderr[-20:]

        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()
        try:
            if not self._response().get("ready"):
                raise RuntimeError("Windows 中文 OCR 初始化失败。")
        except BaseException:
            self.close()
            raise

    def _response(self) -> dict[str, Any]:
        try:
            line = self.responses.get(timeout=30)
        except queue.Empty as exc:
            raise RuntimeError("Windows OCR 超过 30 秒未响应，已停止本次操作。") from exc
        if line is None:
            raise RuntimeError("Windows OCR 已退出：" + "\n".join(self.stderr))
        try:
            result = json.loads(line.lstrip("\ufeff"))
        except ValueError as exc:
            raise RuntimeError(f"Windows OCR 返回异常：{line.strip()}") from exc
        if "error" in result:
            raise RuntimeError(result["error"])
        return result

    def recognize(self, screenshot: Image.Image) -> list[TextBox]:
        boxes = self._recognize_at_scale(screenshot, self.scale)
        if abs(self.scale - 1.0) > 0.05:
            # Windows OCR sometimes omits isolated enlarged toolbar labels.
            # A native-size pass complements the enlarged small-text pass.
            boxes.extend(self._recognize_at_scale(screenshot, 1.0))
        # Small or reflowed dialogs can lose half of the heading in both
        # passes. Retry selection scenes at a stable OCR image width.
        if not find_selection_heading(boxes, DEFAULT_CONFIG["selection_texts"]):
            partial_title = find_text(boxes, ["选择身份", "选择座位", "选择", "择角"], contains=True)
            adaptive_scale = min(3.0, 1480 / screenshot.width)
            if partial_title and all(abs(adaptive_scale - scale) > 0.05 for scale in (self.scale, 1.0)):
                boxes.extend(self._recognize_at_scale(screenshot, adaptive_scale))
        return boxes

    def _recognize_at_scale(self, screenshot: Image.Image, scale: float) -> list[TextBox]:
        scale = min(scale, 6000 / max(screenshot.size))
        size = tuple(max(1, round(side * scale)) for side in screenshot.size)
        buffer = io.BytesIO()
        screenshot.convert("RGB").resize(size, Image.Resampling.LANCZOS).save(buffer, format="PNG")
        frame = base64.b64encode(buffer.getvalue()).decode("ascii")
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"png": frame}) + "\n")
        self.process.stdin.flush()
        return text_boxes(self._response().get("lines", []), scale)

    def close(self) -> None:
        if self.process.stdin:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        for stream in (self.process.stdout, self.process.stderr):
            if stream:
                stream.close()

    def __enter__(self) -> WindowsOcr:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def find_text(boxes: list[TextBox], labels: list[str], *, contains: bool = False) -> TextBox | None:
    for label in labels:
        expected = normalize(label)
        matches = [box for box in boxes if expected and (
            expected in normalize(box.text) if contains else box.standalone and expected == normalize(box.text)
        )]
        if matches:
            return min(matches, key=lambda box: (len(normalize(box.text)), box.y, box.x))
    return None


def find_selection_heading(boxes: list[TextBox], labels: list[str]) -> TextBox | None:
    """Tolerate one misread prefix glyph while preserving the type of selection."""
    exact = find_text(boxes, labels, contains=True)
    if exact:
        return exact

    expected = [normalize(label) for label in labels if len(normalize(label)) >= 4]
    matches = []
    for box in boxes:
        actual = normalize(box.text)
        if box.standalone and any(
            len(actual) == len(label) and actual[-2:] == label[-2:]
            and sum(first != second for first, second in zip(actual, label)) == 1
            for label in expected
        ):
            matches.append(box)
    return min(matches, key=lambda box: (len(normalize(box.text)), box.y, box.x)) if matches else None


def has_blue_glow(screenshot: Image.Image, box: TextBox) -> bool:
    """Detect the game's blue .glow state around the trusteeship toolbar button."""
    left = max(0, box.x - 16)
    top = max(0, box.y - 16)
    right = min(screenshot.width, box.x + box.width + 16)
    bottom = min(screenshot.height, box.y + box.height + 16)
    if right <= left or bottom <= top:
        return False
    rgb = np.asarray(screenshot.convert("RGB"))[top:bottom, left:right]
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    # The default game .glow uses rgba(0, 133, 255) blue outer shadows.
    blue = (hsv[:, :, 0] >= 90) & (hsv[:, :, 0] <= 140) & (hsv[:, :, 1] >= 75) & (hsv[:, :, 2] >= 65)
    # Ignore glyph pixels and count only blue outside the OCR text itself.
    blue[box.y - top : min(bottom - top, box.y + box.height - top),
         box.x - left : min(right - left, box.x + box.width - left)] = False
    return int(np.count_nonzero(blue)) >= 5


class MouseInput(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class InputUnion(ctypes.Union):
    _fields_ = [("mi", MouseInput)]


class Input(ctypes.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", wintypes.DWORD), ("data", InputUnion)]


def click_screen(x: int, y: int, target_handle: int) -> bool:
    """Take the cursor to a verified screen point, then click it."""
    user32 = windows_api()
    point = wintypes.POINT()
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    # Reassert the move briefly if the physical cursor is being moved at the
    # same time. This keeps a one-frame cursor race from dropping the click.
    positioned = False
    for _ in range(3):
        if user32.SetCursorPos(x, y) and user32.GetCursorPos(ctypes.byref(point)) \
                and (point.x, point.y) == (x, y):
            positioned = True
            break
    if not positioned or not point_belongs_to_target(x, y, target_handle):
        return False

    down = Input(type=0, mi=MouseInput(dwFlags=0x0002))  # MOUSEEVENTF_LEFTDOWN
    up = Input(type=0, mi=MouseInput(dwFlags=0x0004))  # MOUSEEVENTF_LEFTUP
    down_sent = user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(Input)) == 1
    up_sent = user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(Input)) == 1
    return down_sent and up_sent


def error_popup_info(boxes: list[TextBox]) -> tuple[str, str] | None:
    """Return a stable signature and filename summary for a runtime-error popup."""
    text = " ".join(box.text for box in boxes)
    normalized = normalize(text)
    strong_markers = (
        "\u9519\u8bef\u6587\u4ef6", "\u9519\u8bef\u4fe1\u606f", "ENOENT", "EACCES", "EPERM",
        "ECONNREFUSED", "TypeError", "ReferenceError", "SyntaxError", "RangeError",
    )
    has_strong_marker = any(normalize(marker) in normalized for marker in strong_markers)
    has_event_context = any(normalize(marker) in normalized for marker in (
        "event.name", "event.step", "\u884c\u53f7", "\u5217\u53f7",
    ))
    if not has_strong_marker and not ("error" in normalized and has_event_context):
        return None

    match = re.search(
        r"\b(ENOENT|EACCES|EPERM|ECONNREFUSED|TypeError|ReferenceError|SyntaxError|RangeError)\b",
        text,
        re.IGNORECASE,
    )
    if match:
        code = match.group(1).upper()
        summaries = {
            "ENOENT": "ENOENT-no-such-file-or-directory",
            "EACCES": "EACCES-permission-denied",
            "EPERM": "EPERM-operation-not-permitted",
            "ECONNREFUSED": "ECONNREFUSED-connection-refused",
        }
        return code, summaries.get(code, code)

    signature = normalize(text)[:160] or "runtimeerror"
    summary = " ".join(box.text for box in boxes if any(
        normalize(marker) in normalize(box.text) for marker in strong_markers
    )) or "runtime-error"
    return signature, summary


def save_error_screenshot(screenshot: Image.Image, summary: str, directory: Path | None = None) -> Path:
    """Save one error-popup screenshot with a sequential, timestamped filename."""
    directory = directory or ROOT / "wrong_logs"
    directory.mkdir(parents=True, exist_ok=True)
    sequence = max(
        (int(match.group(1)) for path in directory.iterdir()
         if (match := re.match(r"^(\d+)-", path.name))),
        default=0,
    ) + 1
    safe_summary = re.sub(r"[^\w-]+", "-", summary, flags=re.UNICODE).strip("-_")[:60] or "error"
    while True:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = directory / f"{sequence:03d}-{stamp}-{safe_summary}.png"
        if not path.exists():
            screenshot.save(path)
            return path
        sequence += 1


def find_character_cards(screenshot: Image.Image, anchor: TextBox, boxes: list[TextBox]) -> list[tuple[int, int, int, int]]:
    """Locate portrait rectangles below the selection heading automatically."""
    if screenshot.width != 1480:
        scale = 1480 / screenshot.width

        def scaled(box: TextBox) -> TextBox:
            return TextBox(box.text, round(box.x * scale), round(box.y * scale),
                           round(box.width * scale), round(box.height * scale), box.standalone)

        larger = screenshot.resize((1480, round(screenshot.height * scale)), Image.Resampling.LANCZOS)
        cards = find_character_cards(larger, scaled(anchor), [scaled(box) for box in boxes])
        return [tuple(round(value / scale) for value in card) for card in cards]
    gray = cv2.cvtColor(np.asarray(screenshot.convert("RGB")), cv2.COLOR_RGB2GRAY)
    height, width = gray.shape
    lower_heading = find_text(boxes, ["选择身份", "选择座位"], contains=True)
    top_limit = anchor.y + anchor.height
    bottom_limit = min(height, top_limit + round(height * 0.48))
    if lower_heading and lower_heading.y > top_limit:
        bottom_limit = min(bottom_limit, lower_heading.y)
    if bottom_limit <= top_limit:
        return []

    # Score four sides together instead of pairing unrelated portrait edges.
    # A card is accepted only when every side is strongly supported by Canny
    # edges, which keeps clicks inside portraits in dense, multi-row layouts.
    canny = cv2.Canny(gray, 20, 60)
    canny = cv2.dilate(canny, np.ones((3, 3), np.uint8))
    edges = (canny[top_limit:bottom_limit] > 0).astype(np.float32)
    roi_height = edges.shape[0]
    horizontal = np.pad(np.cumsum(edges, axis=1), ((0, 0), (1, 0)))
    vertical = np.pad(np.cumsum(edges, axis=0), ((1, 0), (0, 0)))
    candidates: list[tuple[float, tuple[int, int, int, int]]] = []
    min_card_width = max(12, round(width * 0.045))
    max_card_width = round(width * 0.17)
    for card_width in range(min_card_width, max_card_width + 1, 2):
        card_height = round(card_width / 0.75)
        if card_height >= roi_height:
            continue
        rows, columns = roi_height - card_height, width - card_width
        margin = max(4, round(card_width * 0.06))
        top = (horizontal[:rows, card_width - margin:card_width - margin + columns]
               - horizontal[:rows, margin:margin + columns]) / (card_width - 2 * margin)
        bottom = (horizontal[card_height:card_height + rows, card_width - margin:card_width - margin + columns]
                  - horizontal[card_height:card_height + rows, margin:margin + columns]) / (card_width - 2 * margin)
        left = (vertical[card_height - margin:card_height - margin + rows, :columns]
                - vertical[margin:margin + rows, :columns]) / (card_height - 2 * margin)
        right = (vertical[card_height - margin:card_height - margin + rows, card_width:card_width + columns]
                 - vertical[margin:margin + rows, card_width:card_width + columns]) / (card_height - 2 * margin)
        mean_strength = (top + bottom + left + right) / 4
        valid = (np.minimum(np.minimum(top, bottom), np.minimum(left, right)) >= 0.62) & (mean_strength >= 0.91)
        mean_strength[~valid] = 0
        local_max = cv2.dilate(mean_strength, np.ones((11, 11), np.uint8))
        ys, xs = np.where(valid & (mean_strength == local_max))
        candidates.extend(
            (float(mean_strength[y, x]), (int(x), int(y) + top_limit, card_width, card_height))
            for x, y in zip(xs, ys)
            if abs(x + card_width / 2 - anchor.center[0]) <= width * 0.40
        )
    unique: list[tuple[int, int, int, int]] = []
    for _, rect in sorted(candidates, key=lambda item: (item[0] + 0.08 * item[1][2] / max_card_width,
                                                         item[1][2]), reverse=True):
        x, y, card_w, card_h = rect
        if any(max(0, min(x + card_w, a + c) - max(x, a)) *
               max(0, min(y + card_h, b + d) - max(y, b)) >
               0.25 * min(card_w * card_h, c * d) for a, b, c, d in unique):
            continue
        unique.append(rect)
    if not unique:
        return []
    # Use the repeated card size across rows, including an incomplete last row.
    # Smaller rectangles within artwork must not outvote the real portraits.
    groups = [[other for other in unique if
               0.92 <= other[2] / rect[2] <= 1.08 and
               0.92 <= other[3] / rect[3] <= 1.08] for rect in unique]
    group = min(groups, key=lambda items: (-len(items), -min(item[2] for item in items),
                                          min(item[1] for item in items)))
    aligned = [rect for rect in group if any(other != rect and abs(other[1] - rect[1]) < rect[3] * 0.12
                                             for other in group)]
    if aligned:
        group = aligned
    return sorted(group, key=lambda item: (item[1], item[0]))


class Planner:
    def __init__(self, config: dict[str, Any], texts: list[str] | None = None) -> None:
        self.config = config
        self.texts = texts
        self.clicked: dict[str, float] = {}
        self.absent: dict[str, int] = {}
        self.trusteeship_enabled = False
        self.selection_clicked = False
        self.selection_confirm_seen = False
        self.selection_action: Action | None = None

    def plan(self, screenshot: Image.Image, boxes: list[TextBox]) -> list[Action]:
        actions: list[Action] = []

        def add(name: str, box: TextBox | None) -> None:
            if box:
                actions.append(Action(name, box.text, *box.center))

        if error_popup_info(boxes):
            add("error_dialog", find_text(boxes, ["\u786e\u5b9a", "\u786e\u8ba4"]))
            return actions

        if self.texts:
            for text in self.texts:
                add("text:" + normalize(text), find_text(boxes, [text]))
            return actions

        labels = self.config["button_texts"]
        anchor = find_selection_heading(boxes, self.config["selection_texts"])
        handcard = find_text(boxes, ["手气卡"], contains=True)
        ai_context = find_text(boxes, self.config["ai_context_texts"], contains=True)
        if ai_context and not anchor and not handcard:
            add("ai_window", find_text(boxes, labels["ai_window"]))
        add("restart", find_text(boxes, labels["restart"]))
        if anchor:
            if self.selection_clicked:
                confirm = find_text(boxes, labels["selection_confirm"])
                if confirm:
                    self.selection_confirm_seen = True
                    add("selection_confirm", confirm)
                elif not self.selection_confirm_seen and self.selection_action:
                    # Recheck the current layout before retrying. Never reuse
                    # a stale point when the dialog has moved or reflowed.
                    cards = find_character_cards(screenshot, anchor, boxes)
                    if cards:
                        previous = self.selection_action
                        if any(x + width * 0.2 <= previous.x <= x + width * 0.8 and
                               y + height * 0.2 <= previous.y <= y + height * 0.8
                               for x, y, width, height in cards):
                            actions.append(previous)
                        else:
                            x, y, width, height = min(cards, key=lambda rect:
                                (rect[0] + rect[2] / 2 - previous.x) ** 2 +
                                (rect[1] + rect[3] / 2 - previous.y) ** 2)
                            actions.append(Action(previous.name, previous.label,
                                                  x + width // 2, y + height // 2))
            else:
                cards = find_character_cards(screenshot, anchor, boxes)
                if cards:
                    x, y, width, height = random.choice(cards)
                    actions.append(Action("selection_anchor", "随机选择武将", x + width // 2, y + height // 2))
            return actions
        if handcard:
            add("cancel_handcard", find_text(boxes, labels["cancel_handcard"]))
            return actions
        toolbar = [box for box in boxes if box.center[1] < screenshot.height * 0.22]
        trusteeship_button = find_text(toolbar, labels["trusteeship"])
        active_marker = find_text(boxes, ["取消托管", "停止托管", "托管中", "取消自动"], contains=True)
        if active_marker or (trusteeship_button and has_blue_glow(screenshot, trusteeship_button)):
            self.trusteeship_enabled = True
        if not self.trusteeship_enabled:
            add("trusteeship", trusteeship_button)
        return actions

    def observe(self, actions: list[Action], *, selection_visible: bool) -> Action | None:
        present = {action.name for action in actions}
        for name in list(self.clicked):
            self.absent[name] = 0 if name in present else self.absent.get(name, 0) + 1
            if self.absent[name] >= int(self.config["release_scans"]):
                del self.clicked[name]
                self.absent.pop(name, None)
        self.absent["selection_scene"] = 0 if selection_visible else self.absent.get("selection_scene", 0) + 1
        if self.absent["selection_scene"] >= int(self.config["release_scans"]):
            self.selection_clicked = False
            self.selection_confirm_seen = False
            self.selection_action = None
        now = time.monotonic()
        return next((action for action in actions if
                     now - self.clicked.get(action.name, float("-inf")) >= float(self.config["retry_seconds"])), None)

    def did_click(self, action: Action) -> None:
        self.clicked[action.name] = time.monotonic()
        self.absent[action.name] = 0
        if action.name == "trusteeship":
            # Stay pending until OCR or the button's blue glow confirms the state.
            pass
        elif action.name in ("restart", "selection_anchor"):
            self.trusteeship_enabled = False
            self.clicked.pop("trusteeship", None)
            self.selection_clicked = action.name == "selection_anchor"
            self.selection_confirm_seen = False
            self.selection_action = action if action.name == "selection_anchor" else None


@dataclass(frozen=True)
class GameWindow:
    handle: int
    title: str
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class SelectedRegion:
    window: GameWindow
    # Physical pixels relative to the selected window, including its frame.
    rect: tuple[int, int, int, int]


def windows_api() -> Any:
    if sys.platform != "win32":
        raise RuntimeError("自动点击和框选需要 Windows。")
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    return user32


def desktop_rect() -> tuple[int, int, int, int]:
    """Virtual desktop bounds, including monitors left of/above the primary."""
    user32 = windows_api()
    return tuple(user32.GetSystemMetrics(index) for index in (76, 77, 78, 79))


def intersect_rect(first: tuple[int, int, int, int],
                   second: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    left, top = max(first[0], second[0]), max(first[1], second[1])
    right = min(first[0] + first[2], second[0] + second[2])
    bottom = min(first[1] + first[3], second[1] + second[3])
    return (left, top, right - left, bottom - top) if right > left and bottom > top else None


def drag_rect(start: tuple[int, int], end: tuple[int, int],
              bounds: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    rect = (min(start[0], end[0]), min(start[1], end[1]),
            abs(end[0] - start[0]), abs(end[1] - start[1]))
    return intersect_rect(rect, bounds)


def capture_region(rect: tuple[int, int, int, int]) -> Image.Image:
    left, top, width, height = rect
    return ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True).convert("RGB")


def capture_target(target: GameWindow, *, background: bool) -> tuple[Image.Image, bool]:
    """Capture a background game window when Pillow supports native window capture."""
    if background:
        left, top, width, height = target.rect
        try:
            screenshot = ImageGrab.grab(
                bbox=(left, top, left + width, top + height), window=target.handle
            ).convert("RGB")
            if screenshot.size == (width, height):
                return screenshot, True
        except (OSError, ValueError, TypeError):
            pass
    return capture_region(target.rect), False


def window_info(handle: int) -> GameWindow | None:
    user32 = windows_api()
    if not handle or not user32.IsWindowVisible(handle) or user32.IsIconic(handle):
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(handle, ctypes.byref(rect)):
        return None
    title = ctypes.create_unicode_buffer(1024)
    user32.GetWindowTextW(handle, title, len(title))
    return GameWindow(int(handle), title.value,
                      (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top))


def window_at_point(x: int, y: int) -> int:
    user32 = windows_api()
    handle = user32.WindowFromPoint(wintypes.POINT(x, y))
    return int(user32.GetAncestor(handle, 2) or 0)  # GA_ROOT: ignore child controls.


def bind_region(rect: tuple[int, int, int, int]) -> SelectedRegion:
    left, top, width, height = rect
    handle = window_at_point(left + width // 2, top + height // 2)
    window = window_info(handle)
    window_class = ctypes.create_unicode_buffer(256)
    windows_api().GetClassNameW(handle, window_class, len(window_class))
    if window is None or window_class.value in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}:
        raise RuntimeError("框选中心未落在应用窗口内，请重新运行并框选游戏窗口。")
    clipped = intersect_rect(rect, window.rect)
    if clipped is None or clipped[2] < 320 or clipped[3] < 240:
        raise RuntimeError("框选区域与窗口的重合部分太小，请至少选择 320 × 240 像素。")
    return SelectedRegion(window, (clipped[0] - window.rect[0], clipped[1] - window.rect[1],
                                   clipped[2], clipped[3]))


def select_region() -> SelectedRegion | None:
    """Draw on one physical-pixel canvas spanning the entire virtual desktop."""
    try:
        import tkinter as tk
        from PIL import ImageEnhance, ImageTk
    except ImportError as exc:
        raise RuntimeError("鼠标框选需要 Python 的 tkinter 组件，请安装含 Tcl/Tk 的 Python。") from exc

    bounds = desktop_rect()
    left, top, width, height = bounds
    background = ImageEnhance.Brightness(capture_region(bounds)).enhance(0.55)
    result: tuple[int, int, int, int] | None = None
    start: tuple[int, int] | None = None
    print("请在任意显示器上按住鼠标左键框选游戏区域，松开确认；Esc 或右键取消。", flush=True)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise RuntimeError(f"无法打开框选界面：{exc}") from exc
    try:
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.geometry(f"{width}x{height}+0+0")
        canvas = tk.Canvas(root, highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        photo = ImageTk.PhotoImage(background, master=root)
        canvas.create_image(0, 0, image=photo, anchor="nw")
        rectangle = canvas.create_rectangle(0, 0, 0, 0, outline="#38d9ff", width=3, state="hidden")
        hint = canvas.create_text(32 - left, 32 - top, anchor="nw", fill="white",
                                  font=("Microsoft YaHei UI", 16),
                                  text="按住左键框选游戏区域，松开确认\nEsc / 右键取消（至少 320 × 240 像素）")
        size_label = canvas.create_text(0, 0, anchor="nw", fill="#38d9ff",
                                        font=("Microsoft YaHei UI", 12), state="hidden")

        def cancel(_event: Any = None) -> None:
            root.quit()

        def press(_event: Any) -> None:
            nonlocal start
            start = tuple(pyautogui.position())

        def drag(_event: Any = None) -> tuple[int, int, int, int] | None:
            if start is None:
                return None
            rect = drag_rect(start, tuple(pyautogui.position()), bounds)
            if rect:
                x, y, w, h = rect
                canvas.coords(rectangle, x - left, y - top, x - left + w, y - top + h)
                canvas.itemconfigure(rectangle, state="normal")
                canvas.coords(size_label, x - left + 8, y - top + 8)
                canvas.itemconfigure(size_label, state="normal", text=f"{w} × {h}")
            return rect

        def release(_event: Any) -> None:
            nonlocal result, start
            rect = drag()
            start = None
            if rect is None or rect[2] < 320 or rect[3] < 240:
                canvas.itemconfigure(hint, text="区域太小，请重新拖动框选至少 320 × 240 像素\nEsc / 右键取消")
                return
            result = rect
            root.quit()

        canvas.bind("<ButtonPress-1>", press)
        canvas.bind("<B1-Motion>", drag)
        canvas.bind("<ButtonRelease-1>", release)
        root.bind("<Escape>", cancel)
        root.bind("<Button-3>", cancel)
        root.protocol("WM_DELETE_WINDOW", cancel)
        root.deiconify()
        root.update_idletasks()
        user32 = windows_api()
        handle = user32.GetAncestor(root.winfo_id(), 2)
        # Tk geometry's negative offsets are relative to the right/bottom edge.
        # Use native positioning so virtual-desktop negative origins stay exact.
        if not user32.SetWindowPos(handle, wintypes.HWND(-1), left, top, width, height, 0x0040):
            raise RuntimeError("无法将框选界面覆盖到所有显示器。")
        root.focus_force()
        root.mainloop()
    except tk.TclError as exc:
        raise RuntimeError(f"框选界面出错：{exc}") from exc
    finally:
        root.destroy()

    if result is None:
        print("已取消框选，自动测试未启动。", flush=True)
        return None
    # Let the overlay disappear before resolving the application underneath it.
    time.sleep(0.2)
    selected = bind_region(result)
    windows_api().SetForegroundWindow(selected.window.handle)
    print(f"已选择：{selected.window.title}；窗口内区域 {selected.rect}", flush=True)
    return selected


def selected_game(selected: SelectedRegion, *, require_foreground: bool = True) -> GameWindow | None:
    user32 = windows_api()
    window = window_info(selected.window.handle)
    # Movement is supported; resizing can change the crop's meaning, so pause.
    if window is None or window.rect[2:] != selected.window.rect[2:]:
        return None
    active = user32.GetForegroundWindow()
    if require_foreground and active != window.handle and user32.GetAncestor(active, 3) != window.handle:
        return None
    x, y, width, height = selected.rect
    rect = (window.rect[0] + x, window.rect[1] + y, width, height)
    # Never OCR a partial crop after the window moves partly off the desktop.
    if intersect_rect(rect, desktop_rect()) != rect:
        return None
    return GameWindow(int(active if require_foreground else window.handle), window.title, rect)


def foreground_game(config: dict[str, Any]) -> GameWindow | None:
    """Find the foreground game on any monitor, including native alert dialogs."""
    user32 = windows_api()
    handle = user32.GetForegroundWindow()
    window = window_info(handle)
    if window is None:
        return None
    window_class = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(handle, window_class, len(window_class))
    # Chromium's JavaScript alert may be surfaced as a standard Windows
    # dialog; the title filter below still ties it to the game window.
    if window_class.value not in {"Chrome_WidgetWin_1", "#32770"}:
        return None
    if not any(normalize(hint) in normalize(window.title) for hint in config["window_titles"]):
        return None
    rect = intersect_rect(window.rect, desktop_rect())
    if rect is None or rect[2] < 320 or rect[3] < 240:
        return None
    return GameWindow(window.handle, window.title, rect)


def visible_game(config: dict[str, Any]) -> GameWindow | None:
    """Find a visible game window even while another application is foreground."""
    user32 = windows_api()
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    candidates: list[GameWindow] = []

    def collect(handle: int, _lparam: int) -> bool:
        window = window_info(int(handle))
        if window is None:
            return True
        class_name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(handle, class_name, len(class_name))
        if class_name.value != "Chrome_WidgetWin_1":
            return True
        if not any(normalize(hint) in normalize(window.title) for hint in config["window_titles"]):
            return True
        rect = intersect_rect(window.rect, desktop_rect())
        if rect is not None and rect[2] >= 320 and rect[3] >= 240:
            candidates.append(GameWindow(window.handle, window.title, rect))
        return True

    callback = callback_type(collect)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumWindows(callback, 0)
    return max(candidates, key=lambda item: item.rect[2] * item.rect[3], default=None)


def target_is_foreground(target_handle: int) -> bool:
    user32 = windows_api()
    active = int(user32.GetForegroundWindow() or 0)
    return active == target_handle or bool(active and user32.GetAncestor(active, 3) == target_handle)


def activate_target(target_handle: int) -> bool:
    """Request foreground focus and wait briefly for Windows to apply it."""
    user32 = windows_api()
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    ctypes.windll.kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.SetForegroundWindow(target_handle)
    if not target_is_foreground(target_handle):
        foreground = user32.GetForegroundWindow()
        process_id = wintypes.DWORD()
        target_thread = user32.GetWindowThreadProcessId(target_handle, ctypes.byref(process_id))
        foreground_thread = user32.GetWindowThreadProcessId(foreground, ctypes.byref(process_id)) if foreground else 0
        current_thread = ctypes.windll.kernel32.GetCurrentThreadId()
        attached_target = bool(target_thread and current_thread and
                               user32.AttachThreadInput(current_thread, target_thread, True))
        attached_foreground = bool(foreground_thread and current_thread and foreground_thread != target_thread and
                                   user32.AttachThreadInput(current_thread, foreground_thread, True))
        try:
            user32.BringWindowToTop(target_handle)
            user32.SetForegroundWindow(target_handle)
        finally:
            if attached_foreground:
                user32.AttachThreadInput(current_thread, foreground_thread, False)
            if attached_target:
                user32.AttachThreadInput(current_thread, target_thread, False)
    for _ in range(10):
        if target_is_foreground(target_handle):
            return True
        time.sleep(0.05)
    return target_is_foreground(target_handle)


def point_belongs_to_target(x: int, y: int, target_handle: int) -> bool:
    handle = window_at_point(x, y)
    if handle == target_handle:
        return True
    user32 = windows_api()
    target_root = int(user32.GetAncestor(target_handle, 2) or target_handle)
    if handle == target_root:
        return True
    return bool(handle and user32.GetAncestor(handle, 3) == target_root)


def discover_target(selected: SelectedRegion | None, config: dict[str, Any]) -> GameWindow | None:
    if selected:
        return selected_game(selected, require_foreground=False)
    return visible_game(config)


def annotate(screenshot: Image.Image, boxes: list[TextBox], actions: list[Action], path: str) -> None:
    preview = screenshot.convert("RGB")
    draw = ImageDraw.Draw(preview)
    for index, box in enumerate(box for box in boxes if box.standalone):
        draw.rectangle((box.x, box.y, box.x + box.width, box.y + box.height), outline="yellow", width=1)
        draw.text((box.x, box.y), str(index), fill="red")
    for action in actions:
        x, y = action.x, action.y
        draw.ellipse((x - 9, y - 9, x + 9, y + 9), outline="lime", width=3)
    preview.save(path)


def run(args: argparse.Namespace, config: dict[str, Any]) -> None:
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.08
    selected = None
    if not (args.command == "inspect" and getattr(args, "image", None)) and not getattr(args, "auto_window", False):
        selected = select_region()
        if selected is None:
            return

    def current_target() -> GameWindow | None:
        return selected_game(selected) if selected else foreground_game(config)

    planner = Planner(config, args.text)
    with WindowsOcr(float(config["ocr_scale"])) as ocr:
        if args.command == "inspect":
            if args.image:
                with Image.open(args.image) as source:
                    screenshot = source.convert("RGB")
            else:
                target = current_target()
                if target is None:
                    raise RuntimeError("请让目标游戏窗口处于前台并保持原大小，或用 --image 指定已有截图。")
                screenshot = capture_region(target.rect)
            boxes = ocr.recognize(screenshot)
            actions = planner.plan(screenshot, boxes)
            print(json.dumps({"texts": [vars(box) for box in boxes if box.standalone], "actions": [vars(action) for action in actions]}, ensure_ascii=False, indent=2))
            if args.output:
                annotate(screenshot, boxes, actions, args.output)
            return

        print("自动文字识别已启动。" + ("只在框选区域内识别和点击。" if selected else "自动查找前台无名杀窗口。"), flush=True)
        print("检测到游戏按钮时会自动切回游戏并接管鼠标；Esc、Ctrl+C 或鼠标移到主屏幕左上角停止。", flush=True)
        last_report = 0.0
        active_error_signature: str | None = None
        error_absent_scans = 0
        while True:
            if pyautogui.position() == (0, 0):
                raise pyautogui.FailSafeException
            if windows_api().GetAsyncKeyState(0x1B) & 0x8000:
                print("已按 Esc，自动测试已停止。", flush=True)
                return
            target = current_target()
            if target is None:
                target = discover_target(selected, config)
                if target is None:
                    if args.once:
                        raise RuntimeError("未找到可见的目标游戏窗口，未执行点击。")
                    if time.monotonic() - last_report >= 15:
                        print("等待目标游戏窗口出现；若调整了窗口大小，请恢复原大小或重新启动框选。", flush=True)
                        last_report = time.monotonic()
                    time.sleep(float(config["poll_seconds"]))
                    continue
            target_focused = target_is_foreground(target.handle)
            screenshot, background_capture = capture_target(target, background=not target_focused)
            boxes = ocr.recognize(screenshot)
            if not target_focused:
                if not args.dry_run:
                    # Do not let text from an unrelated foreground window
                    # mutate game state or trigger focus stealing. Probe a
                    # copy, and activate only when the candidate point still
                    # belongs to the visible game window.
                    probe = copy.deepcopy(planner)
                    probe_actions = probe.plan(screenshot, boxes)
                    probe_selection = find_selection_heading(boxes, config["selection_texts"]) is not None
                    candidate = probe.observe(probe_actions, selection_visible=probe_selection)
                    if candidate is not None and 0 <= candidate.x < target.rect[2] \
                            and 0 <= candidate.y < target.rect[3]:
                        candidate_x = target.rect[0] + candidate.x
                        candidate_y = target.rect[1] + candidate.y
                        if background_capture or point_belongs_to_target(candidate_x, candidate_y, target.handle):
                            print("[切回游戏] 识别到目标按钮，正在激活游戏窗口。", flush=True)
                            if activate_target(target.handle):
                                continue
                            print("[窗口激活失败] 将继续识别并重试。", flush=True)
                if args.once:
                    return
                if time.monotonic() - last_report >= 15:
                    print("目标游戏不在前台；识别到待点击按钮时会自动切回。", flush=True)
                    last_report = time.monotonic()
                time.sleep(float(config["poll_seconds"]))
                continue
            error_info = error_popup_info(boxes)
            if error_info:
                signature, summary = error_info
                if signature != active_error_signature:
                    try:
                        path = save_error_screenshot(screenshot, summary)
                        print(f"[错误截图] {path}", flush=True)
                    except OSError as exc:
                        print(f"[错误截图保存失败] {exc}", flush=True)
                    active_error_signature = signature
                error_absent_scans = 0
            else:
                error_absent_scans += 1
                if error_absent_scans >= int(config["release_scans"]):
                    active_error_signature = None
            trusteeship_was_enabled = planner.trusteeship_enabled
            actions = planner.plan(screenshot, boxes)
            if not trusteeship_was_enabled and planner.trusteeship_enabled:
                print("[托管已确认] 已识别到游戏托管状态。", flush=True)
            selection_visible = find_selection_heading(boxes, config["selection_texts"]) is not None
            action = planner.observe(actions, selection_visible=selection_visible)
            if action:
                fresh = current_target()
                if fresh != target:
                    print("识别期间窗口发生变化，丢弃本次坐标并重新识别。", flush=True)
                    if args.once:
                        return
                    continue
                x, y = target.rect[0] + action.x, target.rect[1] + action.y
                if not (0 <= action.x < target.rect[2] and 0 <= action.y < target.rect[3]):
                    print("候选点击点超出目标区域，已丢弃。", flush=True)
                    if args.once:
                        return
                    time.sleep(float(config["poll_seconds"]))
                    continue
                if not point_belongs_to_target(x, y, target.handle):
                    print("候选点击点被其他窗口遮挡，等待目标窗口恢复。", flush=True)
                    if args.once:
                        return
                    time.sleep(float(config["poll_seconds"]))
                    continue
                print(f'{"[预览]" if args.dry_run else "[点击]"} {action.label} ({x}, {y})', flush=True)
                if not args.dry_run:
                    if click_screen(x, y, target.handle):
                        planner.did_click(action)
                    else:
                        print("[点击未送达] 将继续识别并重试，不设重试上限。", flush=True)
                        if args.once:
                            return
                        time.sleep(float(config["poll_seconds"]))
                        continue
            elif time.monotonic() - last_report >= 15:
                print("等待匹配的按钮文字；当前 OCR：" + " / ".join(box.text for box in boxes if box.standalone and len(normalize(box.text)) >= 2)[:240], flush=True)
                last_report = time.monotonic()
            if args.once:
                return
            time.sleep(float(config["poll_seconds"]))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command")
    run_parser = subparsers.add_parser("run", help="自动识别文字并点击（默认命令）")
    run_parser.add_argument("--dry-run", action="store_true", help="只打印识别结果，不点击")
    run_parser.add_argument("--once", action="store_true", help="只扫描一次")
    run_parser.add_argument("--text", action="append", help="只点击此文字；可以多次指定")
    run_parser.add_argument("--auto-window", action="store_true", help="跳过鼠标框选，按标题自动查找前台游戏窗口")
    inspect_parser = subparsers.add_parser("inspect", help="查看 OCR 和候选点击位置，不执行点击")
    inspect_parser.add_argument("--image", help="识别已有截图，不需要打开游戏")
    inspect_parser.add_argument("--output", help="保存带有文字框和候选点击点的截图")
    inspect_parser.add_argument("--text", action="append", help="查看指定文字的点击位置")
    inspect_parser.add_argument("--auto-window", action="store_true", help="跳过鼠标框选，检查前台游戏窗口")
    return parser.parse_args(sys.argv[1:] or ["run"])


def main() -> None:
    try:
        args = parse_args()
        config = load_config()
        if not 0.25 <= float(config["ocr_scale"]) <= 4:
            raise ValueError("ocr_scale 应在 0.25 到 4 之间。")
        config["poll_seconds"] = max(0.2, float(config["poll_seconds"]))
        config["retry_seconds"] = max(1.0, float(config["retry_seconds"]))
        config["release_scans"] = max(1, int(config["release_scans"]))
        run(args, config)
    except KeyboardInterrupt:
        print("自动测试已停止。")
    except pyautogui.FailSafeException:
        print("触发鼠标左上角保护，自动测试已停止。")
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        print(f"自动测试已停止：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
