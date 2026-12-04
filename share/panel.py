#!/usr/bin/env python3
"""轻格分窗 - 统一面板（PyQt5 整窗版）。

五个标签页：窗口排列 / 布局管理 / 自动布局 / 功能设置 / 主题颜色。
与 Rust 的通信仍走 stdin/stdout 逐行协议（US 分字段、RS 分记录），后端无需改动。

整窗 Qt 的好处：QLineEdit 原生接 fcitx5 输入法，中文输入不再需要浮层/焦点接管的
各种补丁；单一事件循环，不再有 Tk 循环与 Qt processEvents 之间的竞态。
"""
import sys
import os
import json
import time
import queue
import threading
import ctypes
import ctypes.util
import subprocess

from PyQt5.QtCore import Qt, QTimer, QRect
from PyQt5.QtGui import (QFont, QFontInfo, QFontMetrics, QImage, QPixmap, QIcon, QColor,
                         QPainter, QPen, QCursor)
from PyQt5.QtWidgets import (
    QApplication, QWidget, QFrame, QLabel, QPushButton, QLineEdit, QComboBox,
    QStackedWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QScrollArea,
    QMenu, QAbstractItemView, QButtonGroup, QDialog)

US = "\x1f"
RS = "\x1e"

_HERE = os.path.dirname(os.path.abspath(__file__))
_VENDOR = os.path.join(_HERE, "vendor")
if os.path.isdir(_VENDOR):
    sys.path.insert(0, _VENDOR)
from PIL import Image, ImageDraw, ImageFont, ImageGrab

# ---------- 系统字体（沿用原缓存，避免冷启动 fork 多次） ----------
def _fc(pattern, field):
    try:
        return subprocess.check_output(
            ["fc-match", "-f", "%{" + field + "}", pattern],
            text=True, timeout=2).strip()
    except Exception:
        return ""


def _gsettings(schema, key):
    try:
        return subprocess.check_output(
            ["gsettings", "get", schema, key], text=True, timeout=2).strip()
    except Exception:
        return ""


def _gsettings_str(schema, key):
    raw = _gsettings(schema, key)
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        return raw[1:-1]
    return raw


def _gsettings_num(schema, key, default):
    try:
        value = float(_gsettings(schema, key))
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


_FONT_CACHE_PATH = os.path.join(os.path.expanduser("~/.config/lithezones"), "font-cache.json")
_DCONF_DB = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "dconf", "user")


def _dconf_stamp():
    try:
        return os.stat(_DCONF_DB).st_mtime_ns
    except OSError:
        return 0


def _query_font_config():
    family = (
        _gsettings_str("com.deepin.dde.appearance", "font-standard")
        or _gsettings_str("com.deepin.xsettings", "qt-font-name")
        or _fc("sans-serif:lang=zh-cn", "family[0]")
        or "Sans"
    )
    size = _gsettings_num("com.deepin.dde.appearance", "font-size", 10.5)
    compact = _gsettings_num("com.deepin.dde.appearance", "compact-font-size", 9.0)
    regular = _fc("sans-serif:lang=zh-cn", "file") or _fc(f"{family}:lang=zh-cn", "file")
    bold = _fc("sans-serif:lang=zh-cn:style=Bold", "file") or regular
    # QSS 字体族判定一并进缓存：它原本每次启动都要单独跑一次 fc-match（实测约
    # 240ms），是点托盘到面板出现之间最大的固定开销。字体改动由 dconf stamp
    # 触发重算，结果不会陈旧。
    cjk_bold = _fc("Noto Sans CJK SC:style=Bold:lang=zh-cn", "file")
    qss_family = ("Noto Sans CJK SC"
                  if cjk_bold and os.path.isfile(cjk_bold) and "Bold" in cjk_bold
                  else family)
    return {"dconf": _dconf_stamp(), "ts": time.time(), "family": family,
            "qss_family": qss_family, "size": size, "compact": compact,
            "regular": regular, "bold": bold}


def _font_config():
    if os.environ.get("LITHEZONES_FONT_REFRESH") != "1":
        try:
            with open(_FONT_CACHE_PATH, encoding="utf-8") as f:
                c = json.load(f)
            if (c.get("dconf") == _dconf_stamp()
                    and c.get("qss_family")  # 旧缓存缺此字段时重算一次
                    and time.time() - float(c.get("ts", 0)) < 7 * 86400):
                return c
        except Exception:
            pass
    c = _query_font_config()
    try:
        os.makedirs(os.path.dirname(_FONT_CACHE_PATH), exist_ok=True)
        tmp = "%s.%d.tmp" % (_FONT_CACHE_PATH, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f)
        os.replace(tmp, _FONT_CACHE_PATH)
    except Exception:
        pass
    return c


_FCFG = _font_config()
if "--warm-fonts" in sys.argv:
    sys.exit(0)

RESAMPLE = getattr(Image, "LANCZOS", getattr(Image, "ANTIALIAS", 3))
FONT_FAMILY = _FCFG.get("family") or "Sans"


# QSS 的 font-family 会覆盖 setFont，决定最终渲染字体。系统默认 family
# （Noto Sans）是拉丁字体族，中文 fallback 到思源黑体 Regular，没有真 Bold
# 字形 → Qt 软件合成粗体、笔画发虚。Noto Sans CJK SC 自带 NotoSansCJK-Bold.ttc，
# 粗体是原生字形、字宽与默认一致。判定已在 _query_font_config 里随字体缓存
# 一次算好，这里直接取，避免每次启动再跑一次 fc-match。
QSS_FONT_FAMILY = _FCFG.get("qss_family") or FONT_FAMILY
SYS_FONT_SIZE = float(_FCFG.get("size") or 10.5)
SYS_COMPACT_SIZE = float(_FCFG.get("compact") or 9.0)
FONT_SCALE = SYS_FONT_SIZE / 10.5
FONT_FILE = _FCFG.get("regular") or ""
FONT_BOLD_FILE = _FCFG.get("bold") or FONT_FILE
_PIL_FONTS = {}
# 屏幕尺寸默认值；主窗口初始化后改写为真实 availableGeometry。
SW, SH = 1920, 1080


def _system_size(legacy):
    # 页内所有说明/标签统一用「栏目描述」字号（约 10px）；
    # 页签与栏目标题单独用大号，形成清晰层级。
    if legacy <= 9:
        return max(10.0, SYS_COMPACT_SIZE * FONT_SCALE + 1)
    return SYS_FONT_SIZE + (legacy - 10) + 1


def _px_size(legacy, scale=1):
    return max(1, int(_system_size(legacy) * scale + 0.5))


def qf(size, bold=False):
    f = QFont(FONT_FAMILY, _px_size(size))
    f.setBold(bold)
    return f


def title_font_px(size=10):
    """栏目标题（QFont 点号渲染）对应的像素号，供 QSS 按钮字号对齐。"""
    return QFontInfo(qf(size, True)).pixelSize()


def pf(size, bold=False, scale=1):
    px = _px_size(size, scale)
    key = (px, bold)
    if key not in _PIL_FONTS:
        path = FONT_BOLD_FILE if bold else FONT_FILE
        try:
            _PIL_FONTS[key] = ImageFont.truetype(path, px) if path else ImageFont.load_default()
        except Exception:
            _PIL_FONTS[key] = ImageFont.load_default()
    return _PIL_FONTS[key]


def fit_text(draw, text, font, max_width):
    if draw.textlength(text, font=font) <= max_width:
        return text
    out = text
    while out and draw.textlength(out + "…", font=font) > max_width:
        out = out[:-1]
    return out + "…"


def qpix(im):
    """PIL Image -> QPixmap（RGBA/RGB 都支持）。"""
    if im is None:
        return QPixmap()
    im = im.convert("RGBA") if im.mode not in ("RGB", "RGBA") else im
    fmt = QImage.Format_RGBA8888 if im.mode == "RGBA" else QImage.Format_RGB888
    return QPixmap.fromImage(QImage(im.tobytes(), im.width, im.height, fmt))


# ---------- 主题配色 ----------
THEMES = {
    "light": dict(bg="#f4f6f9", panel="#ffffff", text="#1f2329", sub="#4e555f",
                  border="#e3e7ee", accent="#2d7ff9", accent_hover="#1b66d9",
                  soft="#edf4ff", muted="#f0f2f6",
                  tile_shape="#cdd6e3", shadow="#c9cdd4", scroll="#b6bfcc",
                  on="#ffffff", warn="#d93026", tile="#f8faff"),
    "dark": dict(bg="#1b1d20", panel="#26292e", text="#e8eaed", sub="#b8bec6",
                 border="#3b4046", accent="#5b9bff", accent_hover="#7ab0ff",
                 soft="#263b5c", muted="#33373d",
                 tile_shape="#545c66", shadow="#121417", scroll="#6b7280",
                 on="#ffffff", warn="#ff6b61", tile="#2c3036"),
}
ACCENTS = {
    "blue": ("蔚蓝", "#2d7ff9", "#1b66d9"),
    "green": ("青绿", "#00a870", "#008f5f"),
    "purple": ("紫罗兰", "#8e5cf7", "#7645d8"),
    "orange": ("暖橙", "#f5a623", "#d88c12"),
    "red": ("朱红", "#e54545", "#c93636"),
    "cyan": ("青蓝", "#00a0b0", "#008a99"),
    "indigo": ("靛青", "#4457c9", "#3546a8"),
    "pine": ("松绿", "#2e7d5b", "#23674a"),
    "rose": ("玫红", "#d81b60", "#b81550"),
    "amber": ("琥珀", "#b7791f", "#9c6415"),
    "slate": ("石墨", "#5b6573", "#4a535f"),
}
# 当前色调用实心圆点标记，比勾号更正式、也更贴合色板语义。
ACCENT_MARK = "●"


def _hex_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _blend_hex(a, b, ratio):
    ar, ag, ab = _hex_rgb(a)
    br, bg, bb = _hex_rgb(b)
    return "#%02x%02x%02x" % tuple(
        round(x + (y - x) * ratio) for x, y in ((ar, br), (ag, bg), (ab, bb)))


def palette_for(base_name, accent_key):
    base = dict(THEMES.get(base_name, THEMES["light"]))
    label, accent, hover = ACCENTS.get(accent_key, ACCENTS["blue"])
    base["accent"] = accent
    base["accent_hover"] = hover
    base["soft"] = _blend_hex(base["panel"], accent, 0.12 if base_name != "dark" else 0.22)
    base["tile_shape"] = _blend_hex(base["border"], accent, 0.45)
    base["tile"] = _blend_hex(base["panel"], accent, 0.04 if base_name != "dark" else 0.08)
    base["accent_label"] = label
    return base


LAYOUTS = [
    ("quarter", "四分网格"), ("top_bottom", "上下对半"), ("left_right", "左右对半"),
    ("left1_right2", "左1右2"), ("top1_bottom2", "上1下2"),
    ("left2_right1", "左2右1"), ("top2_bottom1", "上2下1"), ("top3_bottom3", "上3下3"),
    ("vertical_thirds", "竖向三分屏"), ("horizontal_thirds", "横向三分屏"),
    ("free", "自由排列"), ("center_float", "居中浮动"),
]
SLOTS = {
    "quarter": [(0, 0, .5, .5), (.5, 0, .5, .5), (0, .5, .5, .5), (.5, .5, .5, .5)],
    "top_bottom": [(0, 0, 1, .5), (0, .5, 1, .5)],
    "left_right": [(0, 0, .5, 1), (.5, 0, .5, 1)],
    "left1_right2": [(0, 0, 1 / 3, 1), (1 / 3, 0, 2 / 3, .5), (1 / 3, .5, 2 / 3, .5)],
    "top1_bottom2": [(0, 0, 1, .5), (0, .5, .5, .5), (.5, .5, .5, .5)],
    "left2_right1": [(0, 0, .5, .5), (0, .5, .5, .5), (.5, 0, .5, 1)],
    "top2_bottom1": [(0, 0, .5, .5), (.5, 0, .5, .5), (0, .5, 1, .5)],
    "top3_bottom3": [
        (0, 0, 1 / 3, .5), (1 / 3, 0, 1 / 3, .5), (2 / 3, 0, 1 / 3, .5),
        (0, .5, 1 / 3, .5), (1 / 3, .5, 1 / 3, .5), (2 / 3, .5, 1 / 3, .5)],
    "vertical_thirds": [(0, 0, 1 / 3, 1), (1 / 3, 0, 1 / 3, 1), (2 / 3, 0, 1 / 3, 1)],
    "horizontal_thirds": [(0, 0, 1, 1 / 3), (0, 1 / 3, 1, 1 / 3), (0, 2 / 3, 1, 1 / 3)],
    "free": [(0, 0, .5, .5), (.5, 0, .5, .5), (0, .5, .5, .5), (.5, .5, .5, .5)],
    "center_float": [(0.18, 0.14, 0.64, 0.72)],
}
LAYOUT_NAMES = dict(LAYOUTS)


def slot_fractions(slug, count, free_rects=None):
    count = max(1, count)
    if slug == "center_float":
        return SLOTS[slug]
    if slug == "vertical_thirds":
        count = min(3, count)
        return [(i / count, 0, 1 / count, 1) for i in range(count)]
    if slug == "horizontal_thirds":
        count = min(3, count)
        return [(0, i / count, 1, 1 / count) for i in range(count)]
    if slug == "free":
        if free_rects:
            return list(free_rects)[:count]
        return [(0, 0, 1, 1)] * count
    if slug == "left_right":
        return [(i / count, 0, 1 / count, 1) for i in range(count)]
    if slug == "top_bottom":
        return [(0, i / count, 1, 1 / count) for i in range(count)]
    if slug == "quarter":
        if count == 1:
            return [(0, 0, 1, 1)]
        if count == 2:
            return [(0, 0, .5, 1), (.5, 0, .5, 1)]
        if count == 3:
            return [(0, 0, .5, 1), (.5, 0, .5, .5), (.5, .5, .5, .5)]
        return SLOTS[slug]
    if slug == "left1_right2":
        if count == 1:
            return [(0, 0, 1, 1)]
        if count == 2:
            return [(0, 0, 1 / 3, 1), (1 / 3, 0, 2 / 3, 1)]
        if count == 3:
            return SLOTS[slug]
        return [(0, 0, 1 / 3, 1)] + [
            (1 / 3, i / (count - 1), 2 / 3, 1 / (count - 1)) for i in range(count - 1)]
    if slug == "top1_bottom2":
        if count == 1:
            return [(0, 0, 1, 1)]
        if count == 2:
            return [(0, 0, 1, .5), (0, .5, 1, .5)]
        if count == 3:
            return SLOTS[slug]
        return [(0, 0, 1, .5)] + [
            (i / (count - 1), .5, 1 / (count - 1), .5) for i in range(count - 1)]
    if slug == "left2_right1":
        if count == 1:
            return [(0, 0, 1, 1)]
        if count == 2:
            return [(0, 0, .5, 1), (.5, 0, .5, 1)]
        if count == 3:
            return SLOTS[slug]
        return [(0, 0, .5, .5), (0, .5, .5, .5)] + [
            (.5, i / (count - 2), .5, 1 / (count - 2)) for i in range(count - 2)]
    if slug == "top2_bottom1":
        if count == 1:
            return [(0, 0, 1, 1)]
        if count == 2:
            return [(0, 0, 1, .5), (0, .5, 1, .5)]
        if count == 3:
            return SLOTS[slug]
        return [(0, 0, .5, .5), (.5, 0, .5, .5)] + [
            (i / (count - 2), .5, 1 / (count - 2), .5) for i in range(count - 2)]
    if slug == "top3_bottom3":
        count = min(6, count)
        if count <= 3:
            return [(i / count, 0, 1 / count, 1) for i in range(count)]
        top = [(i / 3, 0, 1 / 3, .5) for i in range(3)]
        bottom = [(i / (count - 3), .5, 1 / (count - 3), .5) for i in range(count - 3)]
        return top + bottom
    return SLOTS.get(slug, SLOTS["quarter"])


def nslots(slug):
    if slug == "free":
        return 12
    return len(SLOTS.get(slug, SLOTS["quarter"]))


# ---------- 面板偏好 ----------
_PANEL_PREFS_PATH = os.path.join(os.path.expanduser("~/.config/lithezones"), "panel-prefs.json")


def _read_panel_prefs():
    try:
        with open(_PANEL_PREFS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_prefs = _read_panel_prefs()


def _pref_grid(key, default):
    try:
        return max(1, min(10, int(_prefs.get(key, default))))
    except (TypeError, ValueError):
        return default


# ---------- 命令行参数 ----------
initial_tab = "window"
layout_slug = "quarter"
theme_name = "light"
accent_name = _prefs.get("accent", "blue")
if accent_name not in ACCENTS:
    accent_name = "blue"
version = "0.6.00"
grid_rows = _pref_grid("grid_rows", 4)
grid_cols = _pref_grid("grid_cols", 5)
sort_mode = "default"
list_mode = bool(_prefs.get("list_mode", False))
REFRESH_INTERVAL = 1.5
current_count = 0
current_rects = ""
entries = []
items = []

for arg in sys.argv[1:]:
    if arg.startswith("--tab="):
        _t = arg.split("=", 1)[1]
        initial_tab = _t if _t in ("window", "layout", "rules", "hotkeys", "theme") else "window"
    elif arg.startswith("--layout="):
        layout_slug = arg.split("=", 1)[1]
    elif arg.startswith("--theme="):
        theme_name = arg.split("=", 1)[1]
    elif arg.startswith("--accent="):
        _a = arg.split("=", 1)[1]
        accent_name = _a if _a in ACCENTS else accent_name
    elif arg.startswith("--version="):
        version = arg.split("=", 1)[1]
    elif arg.startswith("--rows="):
        try:
            grid_rows = max(1, min(10, int(arg.split("=", 1)[1])))
        except ValueError:
            pass
    elif arg.startswith("--cols="):
        try:
            grid_cols = max(1, min(10, int(arg.split("=", 1)[1])))
        except ValueError:
            pass
    elif arg.startswith("--sort="):
        sort_mode = arg.split("=", 1)[1]
    elif arg.startswith("--count="):
        try:
            current_count = max(0, int(arg.split("=", 1)[1]))
        except ValueError:
            pass
    elif arg.startswith("--current-rects="):
        current_rects = arg.split("=", 1)[1]
    elif arg.startswith("--item="):
        fields = arg.split("=", 1)[1].split(US)
        while len(fields) < 4:
            fields.append("")
        try:
            count = int(fields[2])
        except ValueError:
            count = 0
        items.append(dict(name=fields[0], created=fields[1], count=count, rects=fields[3]))
    else:
        parts = arg.split("|", 6)
        if len(parts) == 6:
            parts.append("0")
        if len(parts) != 7:
            continue
        wid, xs, ys, ws, hs, name, hidden = parts
        try:
            entries.append((wid, int(xs), int(ys), int(ws), int(hs), name, hidden == "1"))
        except ValueError:
            pass

T = palette_for(theme_name, accent_name)
if layout_slug not in SLOTS:
    layout_slug = "quarter"
sel_idx = 0 if items else -1


# ---------- 与 Rust 的通信 ----------
def token(s):
    return str(s).replace("\t", " ").replace("\n", " ").replace("\r", " ")


_pending = threading.Lock()
_reply_q = queue.Queue()
_ctrl_q = queue.Queue()
_refresh_q = queue.Queue()
_refresh_busy = [False]
_closing = [False]
_entries_sig = ""
_minimize_gen = [0]


def _stdin_loop():
    for line in sys.stdin:
        line = line.rstrip("\r\n")
        if line.startswith("tab\t"):
            _ctrl_q.put(line.split("\t", 1)[1])
        elif _pending.locked():
            _reply_q.put(line)


def send(*fields):
    with _pending:
        print("\t".join(token(f) for f in fields), flush=True)
        try:
            reply = _reply_q.get(timeout=30)
        except queue.Empty:
            return False, "与后台程序通信中断"
    parts = reply.split("\t", 1)
    return parts[0] == "ok", parts[1] if len(parts) > 1 else ""


def save_panel_prefs():
    data = _read_panel_prefs()
    data.update({"list_mode": bool(list_mode), "grid_rows": grid_rows,
                 "grid_cols": grid_cols, "accent": accent_name})
    try:
        os.makedirs(os.path.dirname(_PANEL_PREFS_PATH), exist_ok=True)
        tmp = "%s.%d.%d.tmp" % (_PANEL_PREFS_PATH, os.getpid(), time.time_ns())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _PANEL_PREFS_PATH)
    except Exception:
        pass


# ---------- XComposite 抓窗口自身像素 ----------
class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int), ("format", ctypes.c_int),
        ("data", ctypes.c_void_p), ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int), ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int), ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int), ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong), ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong), ("obdata", ctypes.c_void_p),
        ("f", ctypes.c_void_p)]


_xcomp = None
_error_handler = None


def _init_xcomp():
    global _xcomp, _error_handler
    if _xcomp is not None:
        return _xcomp
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xc = ctypes.CDLL(ctypes.util.find_library("Xcomposite") or "libXcomposite.so.1")
        CMP = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        x11.XSetErrorHandler.argtypes = [CMP]
        _error_handler = CMP(lambda d, e: 0)
        x11.XSetErrorHandler(_error_handler)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XGetImage.restype = ctypes.POINTER(_XImage)
        x11.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
                                  ctypes.c_ulong, ctypes.c_int]
        x11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
        x11.XFreePixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        xc.XCompositeRedirectWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        xc.XCompositeUnredirectWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int]
        xc.XCompositeNameWindowPixmap.restype = ctypes.c_ulong
        xc.XCompositeNameWindowPixmap.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return False
        _xcomp = (x11, xc, dpy)
        return True
    except Exception:
        return False


def grab_window_pixmap(wid, w, h):
    if not _init_xcomp():
        return None
    x11, xc, dpy = _xcomp
    try:
        xc.XCompositeRedirectWindow(dpy, wid, 0)
        x11.XSync(dpy, 0)
        pm = xc.XCompositeNameWindowPixmap(dpy, wid)
        x11.XSync(dpy, 0)
        im = None
        if pm:
            xi = x11.XGetImage(dpy, pm, 0, 0, max(1, w), max(1, h), 0x00FFFFFF, 2)
            if xi:
                i = xi.contents
                data = ctypes.string_at(i.data, i.bytes_per_line * i.height)
                im = Image.frombuffer("RGBA", (i.width, i.height), data, "raw",
                                      "BGRA", i.bytes_per_line, 1).convert("RGB")
                x11.XDestroyImage(xi)
            x11.XFreePixmap(dpy, pm)
        xc.XCompositeUnredirectWindow(dpy, wid, 0)
        x11.XSync(dpy, 0)
        return im
    except Exception:
        return None


CARD_GAP = 12


def choose_grid(n, cols, rows, avail_w=728, avail_h=470):
    cols = max(1, min(10, cols))
    rows = max(1, min(10, rows))
    # 卡片宽度预留一个固定间距，保证每行 cols 张卡片按固定 gap 靠左排仍放得下。
    cell_w = max(74, int(avail_w / cols))
    cell_h = max(86, int(avail_h / rows))
    card_w = max(62, cell_w - CARD_GAP)
    card_h = max(86, cell_h - 12)
    tw = max(50, card_w - 14)
    th = max(40, min(int(tw * 0.55), card_h - 54))
    return cols, tw, th, card_w, th + 54


N = len(entries)
COLS, TW, TH, CARD_W, CARD_H = choose_grid(N, grid_cols, grid_rows)
RAW_TW, RAW_TH = 320, 180
_SCREEN_SHOT = None


def _grab_screen_once():
    global _SCREEN_SHOT
    if _SCREEN_SHOT is None:
        try:
            shot = ImageGrab.grab()
            _SCREEN_SHOT = shot if shot.mode == "RGB" else shot.convert("RGB")
        except Exception:
            _SCREEN_SHOT = False
    return _SCREEN_SHOT


def grab_thumb(wid, x, y, w, h, live=False):
    im = None
    if live:
        im = grab_window_pixmap(int(wid, 16),
                                max(1, min(RAW_TW, w)), max(1, min(RAW_TH, h)))
        if im is None:
            return None
    else:
        screen = _grab_screen_once()
        if screen:
            try:
                im = screen.crop((max(0, x), max(0, y),
                                  min(screen.width, max(1, x + w)),
                                  min(screen.height, max(1, y + h))))
            except Exception:
                im = None
        if im is None:
            im = grab_window_pixmap(int(wid, 16),
                                    max(1, min(RAW_TW, w)), max(1, min(RAW_TH, h)))
        if im is None:
            im = Image.new("RGB", (RAW_TW, RAW_TH), T["muted"])
    return im.resize((RAW_TW, RAW_TH), Image.BILINEAR) if im.size != (RAW_TW, RAW_TH) else im


def entries_signature(seq):
    return RS.join("|".join(str(x) for x in e) for e in seq)


def parse_windows_reply(msg):
    result = []
    for rec in (msg or "").split(RS):
        fields = rec.split(US)
        if len(fields) < 6:
            continue
        try:
            wid = fields[0]
            x, y, w, h = (int(fields[1]), int(fields[2]), int(fields[3]), int(fields[4]))
        except ValueError:
            continue
        hidden = len(fields) > 6 and fields[6] == "1"
        result.append((wid, x, y, w, h, fields[5], hidden))
    return result


def grab_live_thumbs(entries_snapshot):
    out = {}
    for e in entries_snapshot:
        try:
            out[e[0]] = grab_thumb(e[0], e[1], e[2], e[3], e[4], live=True)
        except Exception:
            out[e[0]] = None
    return out


def display_order():
    if sort_mode == "title":
        return sorted(range(len(entries)), key=lambda i: entries[i][5].casefold())
    return list(range(len(entries)))


view_order = display_order()


def rounded(d, box, r, fill=None, outline=None, width=1):
    d.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


CARD_SS = 3


def render_card(thumb, selected, number, title):
    s = CARD_SS
    W, H = CARD_W * s, CARD_H * s
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    px = lambda v: int(v * s)
    d.rectangle((px(3), px(5), W - px(1), H - px(1)), fill=T["shadow"])
    d.rectangle((px(1), px(1), W - px(3), H - px(3)),
                fill=T["panel"], outline=T["accent"] if selected else T["border"],
                width=px(2) if selected else px(1))
    tw, th = px(TW), px(TH)
    big_thumb = thumb.convert("RGB").resize((tw, th), RESAMPLE)
    mask = Image.new("L", (tw, th), 0)
    ImageDraw.Draw(mask).rectangle((0, 0, tw - 1, th - 1), fill=255)
    im.paste(big_thumb, (px(7), px(7)), mask)
    if selected and number:
        r = 13
        cx0, cy0 = 7 + r, 7 + r
        d.ellipse((px(cx0 - r), px(cy0 - r), px(cx0 + r), px(cy0 + r)),
                  fill=T["accent"], outline=T["on"], width=px(2))
        num_font = pf(14, True, s)
        num = str(number)
        ink = d.textbbox((0, 0), num, font=num_font, anchor="mm")
        dy = round((ink[1] + ink[3]) / 2)
        d.text((px(cx0), px(cy0) - dy), num, font=num_font, fill=T["on"], anchor="mm")
    cx, cy = CARD_W - 24, 7 + 13
    rad = 12
    d.ellipse((px(cx - rad), px(cy - rad), px(cx + rad), px(cy + rad)),
              fill=T["accent"] if selected else T["muted"],
              outline=T["on"] if selected else T["border"], width=px(2))
    if selected:
        d.line((px(cx - 6), px(cy), px(cx - 1), px(cy + 5), px(cx + 7), px(cy - 6)),
               fill=T["on"], width=px(3), joint="curve")
    ftitle = pf(11, selected, s)
    d.text((px(10), px(TH + 10)),
           fit_text(d, title, ftitle, (CARD_W - 20) * s),
           font=ftitle, fill=T["text"] if selected else T["sub"], anchor="lt")
    sub = f"第 {number} 位 · 点击取消" if selected else "点击选择"
    d.text((px(10), px(TH + 28)), sub, font=pf(9, False, s),
           fill=T["accent"] if selected else T["sub"], anchor="lt")
    return im.resize((CARD_W, CARD_H), RESAMPLE)


TILE_W = 88


def tile_size():
    """缩略图按当前屏幕宽高比绘制，不再使用固定 88×56。"""
    return TILE_W, max(30, int(TILE_W * SH / max(1, SW)))


def render_tile(slug, active):
    s = 3
    tw, th = tile_size()
    W, H = tw * s, th * s
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    p = lambda v: int(v * s)
    d.rectangle((p(1), p(1), W - p(2), H - p(2)),
                fill=T["soft"] if active else T["tile"],
                outline=T["accent"] if active else T["border"],
                width=p(2) if active else p(1))
    x0, y0, x1, y1 = p(10), p(8), W - p(10), H - p(8)
    for x, y, w, h in SLOTS[slug]:
        d.rectangle((x0 + x * (x1 - x0) + p(1), y0 + y * (y1 - y0) + p(1),
                     x0 + (x + w) * (x1 - x0) - p(1), y0 + (y + h) * (y1 - y0) - p(1)),
                    fill=T["accent"] if active else T["tile_shape"])
    return im.resize((tw, th), RESAMPLE)


def render_logo():
    im = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for x, y in ((2, 2), (18, 2), (2, 18), (18, 18)):
        rounded(d, (x, y, x + 12, y + 12), 3, fill=T["accent"])
    return im


base = [grab_thumb(e[0], e[1], e[2], e[3], e[4]) for e in entries]


# ---------- 统一样式表 ----------
# 五个页面共用同一套 QSS：卡片、按钮、输入框、tab 全部在此定义，
# 换主题时只需重新 setStyleSheet，无需逐控件改色，界面风格天然一致。
def build_qss(t):
    r = _px_size(9)
    btn = _px_size(10)   # 按钮与正文同号，不被 QSS 压到描述字号
    # 页签与「① 选择布局」这类栏目标题同号：两者都用 qf(10)，
    # 直接按 QFontInfo 得出的实际像素算，避免 QSS 的 px 与 QFont 的 pt 换算不一致。
    body = title_font_px(10)
    return """
QWidget#root {{ background:{panel}; color:{text}; }}
QLabel {{ color:{text}; font-family:'{fam}'; }}
QFrame#card {{ background:{panel}; border:1px solid {border}; border-radius:0; }}
QFrame#panelcard {{ background:{panel}; border:0; }}
QFrame#softcard {{ background:{soft}; border:1px solid {border}; border-radius:0; }}
QFrame#divider {{ background:{border}; border:0; }}
QPushButton {{ font-family:'{fam}'; font-size:{btn}px; border:1px solid transparent;
  border-radius:0; padding:6px 14px; background:{muted}; color:{sub}; }}
QPushButton:hover {{ background:{border}; }}
QPushButton#primary {{ background:{accent}; color:{on}; font-weight:bold; }}
QPushButton#primary:hover {{ background:{accent_hover}; }}
QPushButton#ghost {{ background:transparent; color:{sub}; border:1px solid {border}; }}
QPushButton#ghost:hover {{ background:{soft}; color:{accent}; }}
QPushButton#on {{ background:{accent}; color:{on}; }}
QPushButton#on:hover {{ background:{accent_hover}; }}
QPushButton#tab {{ background:transparent; color:{sub}; border:0; border-bottom:2px solid transparent;
  border-radius:0; padding:8px 4px 8px 4px; outline:none; font-size:{body}px; font-weight:bold; }}
QPushButton#tab:hover {{ color:{accent}; }}
QPushButton#tab:checked {{ color:{accent}; border-bottom:2px solid {accent}; }}
QPushButton#chip {{ background:{muted}; color:{sub}; border:1px solid {border};
  border-radius:0; padding:4px 8px; font-size:{small}px; }}
QPushButton#chip:hover {{ background:{border}; }}
QPushButton#chip:checked {{ background:{soft}; color:{accent}; border-color:{accent}; }}
QPushButton#colorbtn {{ border:1px solid {border}; border-radius:0; padding:9px 10px;
  font-weight:bold; text-align:left; }}
QLineEdit {{ background:{tile}; border:1px solid {border}; border-radius:0;
  padding:0 10px; min-height:26px; color:{text}; font-family:'{fam}'; font-size:{r}px;
  selection-background-color:{accent}; selection-color:{on}; }}
QLineEdit:focus {{ border-color:{accent}; }}
QComboBox {{ background:{tile}; border:1px solid {border}; border-radius:0;
  padding:0 10px; min-height:26px; color:{text}; font-family:'{fam}'; font-size:{r}px; }}
QComboBox::drop-down {{ border:0; }}
QComboBox QAbstractItemView {{ background:{panel}; color:{text};
  selection-background-color:{accent}; selection-color:{on}; border:1px solid {border}; }}
QScrollArea {{ background:transparent; border:0; }}
QScrollBar:vertical {{ background:transparent; width:10px; margin:0; }}
QScrollBar::handle:vertical {{ background:{scroll}; border-radius:0; min-height:28px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background:transparent; }}
QToolTip {{ background:{panel}; color:{text}; border:1px solid {border}; padding:4px; }}
""".format(bg=t["bg"], panel=t["panel"], text=t["text"], sub=t["sub"],
           border=t["border"], accent=t["accent"], accent_hover=t["accent_hover"],
           soft=t["soft"], muted=t["muted"], tile=t["tile"], on=t["on"],
           scroll=t["scroll"], fam=QSS_FONT_FAMILY, r=r, btn=btn, body=body,
           small=max(8, r - 1))


def mk_frame(parent, name="card", layout=None):
    f = QFrame(parent)
    f.setObjectName(name)
    if layout == "v":
        l = QVBoxLayout(f)
    elif layout == "h":
        l = QHBoxLayout(f)
    else:
        l = None
    if l is not None:
        l.setContentsMargins(12, 12, 12, 12)
        l.setSpacing(8)
    return f


def mk_label(text, size=9, bold=False, color=None, wrap=False):
    lbl = QLabel(text)
    lbl.setFont(qf(size, bold))
    if color:
        lbl.setStyleSheet("color:%s;" % color)
    if wrap:
        lbl.setWordWrap(True)
    return lbl


def mk_btn(text, slot=None, primary=False, ghost=False, size=10, checkable=False,
           bold=None):
    b = QPushButton(text)
    # bold=None 时沿用旧规则（primary 加粗）；显式传 False 用于卡片内按钮去粗。
    b.setFont(qf(size, primary if bold is None else bold))
    b.setCursor(QCursor(Qt.PointingHandCursor))
    if primary:
        b.setObjectName("primary")
    elif ghost:
        b.setObjectName("ghost")
    b.setCheckable(checkable)
    if slot:
        b.clicked.connect(slot)
    return b


# 让每个页面都能显示状态栏消息：主窗口统一维护一个 status 标签，
# 各页只调用 window().set_status(...) 即可。
def set_status(text, warn=False):
    w = QApplication.activeWindow()
    if w and hasattr(w, "set_status"):
        w.set_status(text, warn)


def replace_inline_colors(widget, mapping):
    """换主题时把控件内联样式里残留的旧色替换成新色。

    全局 QSS 管不到带内联 styleSheet 的控件（列表卡片、开关、按钮等），
    以前只重设 QSS 会出现"点了颜色只变一部分"的现象，这里统一兜底。
    """
    for w in [widget] + widget.findChildren(QWidget):
        ss = w.styleSheet()
        if not ss:
            continue
        out = ss
        for old, new in mapping.items():
            out = out.replace(old, new)
        if out != ss:
            w.setStyleSheet(out)


# ---------- 主窗口 ----------
class PanelWindow(QWidget):
    TAB_LABELS = [("window", "窗口排列"), ("layout", "布局管理"),
                  ("rules", "自动布局"), ("hotkeys", "功能设置"),
                  ("theme", "主题颜色")]

    def __init__(self):
        super().__init__()
        self.setObjectName("root")
        self.setWindowTitle("LitheZones管理面板")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowMaximizeButtonHint)
        icon_path = os.path.join(_HERE, "lithezones-panel.png")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        sw, sh = QApplication.primaryScreen().availableGeometry().getRect()[2:]
        global SW, SH
        SW, SH = sw, sh
        self.win_w = min(1120, max(560, sw - 40), sw)
        self.win_h = min(min(max(sh - 80, 360), 700), sh)
        self.setGeometry(max(0, (sw - self.win_w) // 2),
                         max(0, (sh - self.win_h) // 2), self.win_w, self.win_h)
        self.setFixedSize(self.win_w, self.win_h)
        self.active_tab = None
        # 规则页预设值容器：必须在 build_rules_page 之前就绪。
        self.preset_var = QVar("bottom_right")
        self.custom_vars = {k: QVar(str(v)) for k, v in RULE_DEFAULTS["custom"].items()}
        # 自由排列：窗口 XID -> 百分比矩形（x, y, width, height）。
        self.free_rects = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        # 顶部：logo + tab + 版本
        hdr = QFrame(self)
        hdr.setObjectName("panelcard")
        hdr.setFixedHeight(60)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(16, 0, 16, 0)
        hl.setSpacing(10)
        self.logo_lbl = QLabel()
        self.logo_lbl.setPixmap(qpix(render_logo()))
        hl.addWidget(self.logo_lbl)
        tabbox = QVBoxLayout()
        tabbox.setSpacing(0)
        self.tab_group = QButtonGroup(self)
        self.tab_group.setExclusive(True)
        self.tab_btns = {}
        tabrow = QHBoxLayout()
        tabrow.setSpacing(10)
        for key, label in self.TAB_LABELS:
            b = mk_btn(label, lambda _=False, k=key: self.switch_tab(k), size=10, checkable=True)
            b.setObjectName("tab")
            b.setCursor(QCursor(Qt.PointingHandCursor))
            b.setMinimumWidth(_px_size(56))
            self.tab_group.addButton(b)
            self.tab_btns[key] = b
            tabrow.addWidget(b)
        tabbox.addStretch(1)
        tabbox.addLayout(tabrow)
        tabbox.addStretch(1)
        hl.addLayout(tabbox)
        hl.addStretch(1)
        ver = mk_label("LitheZones v%s" % version, 9, color=T["sub"])
        hl.addWidget(ver)
        root.addWidget(hdr)

        # 内容区：五个页面
        self.stack = QStackedWidget(self)
        self.pages = {}
        for key, _ in self.TAB_LABELS:
            page = QWidget(self.stack)
            self.stack.addWidget(page)
            self.pages[key] = page
        root.addWidget(self.stack, 1)

        # 底部：每页独立状态 + 按钮（统一高度 58）
        footer = QFrame(self)
        footer.setObjectName("panelcard")
        footer.setFixedHeight(58)
        fl = QHBoxLayout(footer)
        fl.setContentsMargins(20, 0, 20, 0)
        fl.setSpacing(8)
        self.status_lbl = mk_label("", 9, color=T["sub"])
        fl.addWidget(self.status_lbl, 1)
        # 底栏按钮：每个 tab 一个独立 QWidget 容器，切换时只显示当前页那组。
        self.footer_btns = {}
        for key, _ in self.TAB_LABELS:
            box_w = QWidget()
            box = QHBoxLayout(box_w)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(8)
            self.footer_btns[key] = (box_w, box)
            fl.addWidget(box_w)
            box_w.hide()
        root.addWidget(footer)

        # 先建底栏按钮（窗口排列页 build 时会重新绑定 apply_btn 的命令）
        self._add_footer_buttons()
        # 构建各页（实现函数在 _bind 时注入到类上）
        self.build_window_page(self.pages["window"])
        self.build_layout_page(self.pages["layout"])
        self.build_rules_page(self.pages["rules"])
        self.build_hotkeys_page(self.pages["hotkeys"])
        self.build_theme_page(self.pages["theme"])

        self.switch_tab(initial_tab)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.timeout.connect(self._poll_refresh)
        self._refresh_timer.start(200)
        self._ctrl_timer = QTimer(self)
        self._ctrl_timer.timeout.connect(self._poll_ctrl)
        self._ctrl_timer.start(120)
        self._refresher = threading.Thread(target=self._refresh_worker, daemon=True)

    # ---- 通用 ----
    def set_status(self, text, warn=False):
        self.status_lbl.setText(text)
        self.status_lbl.setStyleSheet("color:%s;" % (T["warn"] if warn else T["sub"]))

    def _footer_button(self, tab, text, slot, primary=False):
        b = mk_btn(text, slot, primary=primary, size=10)
        # QSS 的 QPushButton font-size 会覆盖 setFont；按钮专属内联样式把字号
        # 对齐到栏目标题的实际像素大小，其它外观仍走 QSS。
        b.setStyleSheet("font-size:%dpx;" % title_font_px(10))
        b.setFixedHeight(36)
        self.footer_btns[tab][1].addWidget(b)
        return b

    def _clear_footer(self, tab):
        box = self.footer_btns[tab][1]
        while box.count():
            item = box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _add_footer_buttons(self):
        # 各页底部按钮：状态在左，按钮在右；最右按钮距窗口右缘 20px。
        self._clear_footer("window")
        self.apply_btn = self._footer_button("window", "应用布局", lambda: None, True)
        self._footer_button("window", "清空", lambda: self.set_all(False))
        self._footer_button("window", "全选", lambda: self.set_all(True))
        self._footer_button("window", "取消", self.close_panel)

        self._clear_footer("layout")
        self._footer_button("layout", "关闭", self.close_panel)

        self._clear_footer("rules")
        self._footer_button("rules", "关闭", self.close_panel)

        self._clear_footer("hotkeys")
        self._footer_button("hotkeys", "恢复默认", self.restore_hotkeys)
        self._footer_button("hotkeys", "关闭", self.close_panel)

        self._clear_footer("theme")
        self._footer_button("theme", "恢复默认", self.restore_accent)
        self._footer_button("theme", "关闭", self.close_panel)

    def switch_tab(self, key):
        if key not in self.pages:
            return
        # 离开快捷键页时若正在捕获，先取消。
        if key != "hotkeys" and getattr(self, "capturing", [None]) and self.capturing[0] is not None:
            self._finish_capture(self.capturing[0], None, True)
        self.active_tab = key
        self.stack.setCurrentWidget(self.pages[key])
        for k, (box_w, _) in self.footer_btns.items():
            box_w.setVisible(k == key)
        for k, b in self.tab_btns.items():
            b.setChecked(k == key)
        # 首次构造时窗口尚未 show，send() 会阻塞在等应答导致窗口不出现；
        # 把这些需要通信的刷新延后到事件循环（窗口已 map）再执行。
        if key == "rules":
            QTimer.singleShot(0, self.refresh_rules)
        elif key == "hotkeys":
            QTimer.singleShot(0, self.refresh_hotkeys)
            QTimer.singleShot(0, self.refresh_auto_open_panel)
        elif key == "layout":
            self.refresh_preview()

    # ---- 主题切换：换 QSS 后重绘所有用 PIL 烘死的图片 ----
    def apply_accent(self, key):
        global accent_name, T
        old = dict(T)
        accent_name = key
        T = palette_for(theme_name, key)
        mapping = {v: T[k] for k, v in old.items()
                   if isinstance(v, str) and v.startswith("#") and T.get(k) != v}
        QApplication.instance().setStyleSheet(build_qss(T))
        replace_inline_colors(self, mapping)
        for cache in ("_card_cache", "_tile_cache", "_preview_cache"):
            if hasattr(self, cache):
                getattr(self, cache).clear()
        self.redraw_logo()
        self.redraw_accents()
        for fn in ("refresh_win", "refresh_list", "render_rule_cards",
                   "paint_rules_switch", "refresh_hotkeys", "paint_auto_open_switch"):
            f = getattr(self, fn, None)
            if f:
                try:
                    f()
                except Exception:
                    pass
        preset = getattr(self, "preset_var", None)
        if preset is not None:
            try:
                self.rv_choose_preset(preset.get())
            except Exception:
                pass
        save_panel_prefs()
        self.set_status("当前主题颜色：%s" % ACCENTS[accent_name][0])

    def redraw_logo(self):
        if hasattr(self, "logo_lbl"):
            self.logo_lbl.setPixmap(qpix(render_logo()))

    def redraw_accents(self):
        for k, b in getattr(self, "accent_btns", {}).items():
            b.setText((ACCENT_MARK + " " if k == accent_name else "") + ACCENTS[k][0])
            b.setStyleSheet("background:%s;color:%s;" % (ACCENTS[k][1], T["on"]))

    def restore_accent(self):
        self.apply_accent("blue")
        self.set_status("已恢复默认主题颜色：蔚蓝")

    # ---- 生命周期 ----
    def close_panel(self):
        _closing[0] = True
        try:
            print("close", flush=True)
        except Exception:
            pass
        self.close()

    def minimize_panel(self):
        try:
            send("minimize")
        except Exception:
            pass

    def _schedule_minimize(self):
        _minimize_gen[0] += 1
        gen = _minimize_gen[0]
        QTimer.singleShot(150, lambda: self._delayed_minimize(gen))

    def _delayed_minimize(self, gen):
        if _closing[0] or gen != _minimize_gen[0]:
            return
        if not self.isVisible() or self.isMinimized():
            return
        self.minimize_panel()

    def keyPressEvent(self, ev):
        # 快捷键捕获模式：把按键转成 Rust 认识的组合串。
        if getattr(self, "capturing", [None]) and self.capturing[0] is not None:
            self._on_capture_key(ev)
            return
        if ev.key() == Qt.Key_Escape:
            self.close_panel()
            return
        if ev.key() == Qt.Key_Return and self.active_tab == "window":
            self.do_apply()
            return
        super().keyPressEvent(ev)

    def closeEvent(self, ev):
        _closing[0] = True
        try:
            print("close", flush=True)
        except Exception:
            pass
        ev.accept()

    # ---- 定时轮询 ----
    def _poll_refresh(self):
        while True:
            try:
                item = _refresh_q.get_nowait()
            except queue.Empty:
                break
            try:
                self.apply_live_refresh(*item)
            except Exception:
                pass

    def _poll_ctrl(self):
        target = None
        while True:
            try:
                key = _ctrl_q.get_nowait()
            except queue.Empty:
                break
            if key in ("window", "layout"):
                target = key
        if target:
            _minimize_gen[0] += 1
            self.showNormal()
            self.raise_()
            self.activateWindow()
            self.switch_tab(target)

    def _refresh_worker(self):
        while not _closing[0]:
            time.sleep(REFRESH_INTERVAL)
            if _closing[0] or _refresh_busy[0]:
                continue
            _refresh_busy[0] = True
            try:
                ok, msg = send("windows")
                if not ok:
                    continue
                new_entries = parse_windows_reply(msg)
                if not new_entries:
                    continue
                sig = entries_signature(new_entries)
                thumbs = grab_live_thumbs(new_entries)
                _refresh_q.put((new_entries, thumbs, sig != _entries_sig))
            except Exception:
                pass
            finally:
                _refresh_busy[0] = False

    # 各页面构建函数由模块底部的 _bind(PanelWindow) 注入。


# ---------- 页面一：窗口排列 ----------
class ClickableLabel(QLabel):
    def __init__(self, slot=None):
        super().__init__()
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self._slot = slot

    def mousePressEvent(self, ev):
        if self._slot:
            self._slot()
        # 必须 accept：否则事件继续传播给父容器，若父容器也绑了同一回调会被触发两次。
        ev.accept()


def _section(title, top=12):
    box = QVBoxLayout()
    box.setContentsMargins(0, top, 0, 4)
    h = QHBoxLayout()
    lbl = mk_label(title, 10, True, color=T["accent"])
    h.addWidget(lbl)
    box.addLayout(h)
    return box


def build_window_page(self, page):
    global COLS, TW, TH, CARD_W, CARD_H
    lay = QHBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(14)
    left = mk_frame(page, "card")
    left.setFixedWidth(320)
    lay.addWidget(left)
    right = mk_frame(page, "card")
    lay.addWidget(right, 1)
    lv = QVBoxLayout(left)
    lv.setContentsMargins(14, 12, 14, 12)
    lv.setSpacing(6)

    lv.addLayout(_section("① 选择布局", 0))
    grid = QGridLayout()
    grid.setSpacing(6)
    self.tile_labels = {}
    self._tile_cache = {}
    tw, th = tile_size()
    # 名称用 qf(9)（QFont 点号，实际渲染约 17px），此前按 px_size(9)+4=14px
    # 设高度把中文下缘裁掉了。按字体实际行高给足空间，居中多行不裁切。
    cap_font = qf(9)
    cap_h = QFontMetrics(cap_font).height() + 4
    for i, (slug, name) in enumerate(LAYOUTS):
        cell = QVBoxLayout()
        cell.setSpacing(2)
        imgl = ClickableLabel(lambda s=slug: self.set_layout(s))
        # 固定尺寸：防止左栏内容较多时 Qt 压缩行高，把缩略图裁成扁条。
        imgl.setFixedSize(tw, th)
        imgl.setAlignment(Qt.AlignCenter)
        cap = ClickableLabel(lambda s=slug: self.set_layout(s))
        cap.setText(name)
        cap.setFont(cap_font)
        cap.setFixedHeight(cap_h)
        cap.setAlignment(Qt.AlignCenter)
        cell.addWidget(imgl)
        cell.addWidget(cap)
        grid.addLayout(cell, i // 3, i % 3)
        grid.setRowMinimumHeight(i // 3, th + cap_h + 4)
        self.tile_labels[slug] = (imgl, cap)
    lv.addLayout(grid)
    lv.addLayout(_section("② 排列预览", 8))
    # 静态预览与自由画布放进同一固定尺寸的容器：切换布局时版面不位移。
    # 自由排列画布与静态预览同宽、同按桌面比例，切换页签时大小一致。
    pv_w, fc_w = 284, 284
    pv_h = max(100, int(pv_w * SH / max(1, SW)))
    fc_h = max(100, int(fc_w * SH / max(1, SW)))
    self.preview_stack = QStackedWidget()
    self.preview_stack.setFixedSize(pv_w + 20, max(pv_h, fc_h) + 34)
    static_page = QWidget()
    sv = QVBoxLayout(static_page)
    sv.setContentsMargins(10, 0, 10, 0)
    sv.setSpacing(4)
    self.pv = QLabel()
    self.pv.setAlignment(Qt.AlignCenter)
    self.pv.setFixedSize(pv_w, pv_h)
    self._preview_cache = {}
    sv.addWidget(self.pv)
    self.preview_hint = mk_label("", 8, color=T["sub"], wrap=True)
    sv.addWidget(self.preview_hint)
    sv.addStretch(1)
    self.preview_stack.addWidget(static_page)
    free_page = QWidget()
    fv = QVBoxLayout(free_page)
    fv.setContentsMargins(10, 0, 10, 6)
    fv.setSpacing(4)
    self.free_canvas = FreeCanvas(free_page, self)
    self.free_canvas.setFixedSize(fc_w, fc_h)
    canvas_row = QHBoxLayout()
    canvas_row.addStretch(1)
    canvas_row.addWidget(self.free_canvas)
    canvas_row.addStretch(1)
    fv.addLayout(canvas_row)
    fv.addStretch(1)
    self.free_hint = mk_label("右侧选择窗口，预览中可拖动排列", 8, color=T["sub"])
    self.free_hint.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
    self.free_hint.setFixedHeight(_px_size(9) + 6)
    fv.addWidget(self.free_hint)
    self.free_box = free_page
    self.preview_stack.addWidget(self.free_box)
    lv.addWidget(self.preview_stack)
    lv.addStretch(1)

    rv = QVBoxLayout(right)
    rv.setContentsMargins(16, 12, 16, 12)
    rv.setSpacing(8)
    head = QHBoxLayout()
    ctrl = QHBoxLayout()
    ctrl.setSpacing(4)
    ctrl.addWidget(mk_label("列", 9, color=T["sub"]))
    self.col_minus = mk_btn("−", lambda: self.change_grid(dcols=-1), size=9)
    self.cols_lbl = mk_label(str(grid_cols), 9, True, color=T["accent"])
    self.col_plus = mk_btn("+", lambda: self.change_grid(dcols=1), size=9)
    for w in (self.col_minus, self.cols_lbl, self.col_plus):
        ctrl.addWidget(w)
    ctrl.addSpacing(8)
    ctrl.addWidget(mk_label("行", 9, color=T["sub"]))
    self.row_minus = mk_btn("−", lambda: self.change_grid(drows=-1), size=9)
    self.rows_lbl = mk_label(str(grid_rows), 9, True, color=T["accent"])
    self.row_plus = mk_btn("+", lambda: self.change_grid(drows=1), size=9)
    for w in (self.row_minus, self.rows_lbl, self.row_plus):
        ctrl.addWidget(w)
    ctrl.addSpacing(10)
    self.sort_btn = mk_btn("排序：默认", self.cycle_sort, size=9)
    ctrl.addWidget(self.sort_btn)
    ctrl.addSpacing(10)
    self.mode_btn = mk_btn("列表模式" if not list_mode else "微缩图模式",
                           self.toggle_list_mode, size=9)
    ctrl.addWidget(self.mode_btn)
    head.addLayout(ctrl)
    head.addStretch(1)
    head.addWidget(mk_label("选择窗口", 10, True, color=T["accent"]))
    self.counter = mk_label("", 9, True, color=T["accent"])
    head.addWidget(self.counter)
    rv.addLayout(head)
    self.hint_text = mk_label("点击卡片勾选", 9, color=T["sub"])
    rv.addWidget(self.hint_text)

    self.win_scroll = QScrollArea()
    self.win_scroll.setWidgetResizable(True)
    self.win_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    self.win_inner = QWidget()
    # 窗口区与左侧布局选择保持同一底色，不另铺灰底。
    self.win_inner.setStyleSheet("background:%s;" % T["panel"])
    self.win_grid = QVBoxLayout(self.win_inner)
    self.win_grid.setContentsMargins(2, 2, 8, 2)
    self.win_grid.setSpacing(10)
    self.win_scroll.setWidget(self.win_inner)
    self.win_scroll.viewport().setStyleSheet("background:%s;" % T["panel"])
    rv.addWidget(self.win_scroll, 1)

    self.sel = [False] * len(entries)
    self.pick_order = []
    self.cards = []
    self._card_cache = {}
    self.sort_btn.setText("排序：标题" if sort_mode == "title" else "排序：默认")
    self.mode_btn.setText("微缩图模式" if list_mode else "列表模式")
    self.set_grid_enabled(not list_mode)
    self.render_tiles()
    self.render_win_cards()
    self.draw_preview()
    self.refresh_free_ui()

    # 应用布局按钮在 do_apply 定义后绑定
    try:
        self.apply_btn.clicked.disconnect()
    except Exception:
        pass
    self.apply_btn.clicked.connect(self.do_apply)


def render_tiles(self):
    for slug, (imgl, cap) in self.tile_labels.items():
        active = slug == layout_slug
        key = (slug, active)
        if key not in self._tile_cache:
            self._tile_cache[key] = qpix(render_tile(slug, active))
        imgl.setPixmap(self._tile_cache[key])
        cap.setStyleSheet("color:%s;" % (T["accent"] if active else T["sub"]))
        cap.setFont(qf(9, active))


def render_win_cards(self):
    global COLS, TW, TH, CARD_W, CARD_H
    aw = max(600, self.win_scroll.viewport().width())
    COLS, TW, TH, CARD_W, CARD_H = choose_grid(len(entries), grid_cols, grid_rows, aw - 8, 470)
    self._card_cache.clear()
    # 旧卡片挂在嵌套行布局里，逐层释放，避免残留影响排版。
    while self.win_grid.count():
        item = self.win_grid.takeAt(0)
        lay = item.layout()
        if lay:
            while lay.count():
                sub = lay.takeAt(0)
                w = sub.widget()
                if w:
                    w.deleteLater()
        w = item.widget()
        if w:
            w.deleteLater()
    self.cards = []
    if list_mode:
        for eidx in view_order:
            row = mk_frame(self.win_inner, "card")
            hl = QHBoxLayout(row)
            hl.setContentsMargins(12, 4, 12, 4)
            lbl = mk_label("", 9)
            hl.addWidget(lbl, 1)
            row.mousePressEvent = lambda ev, i=eidx: self.toggle(i)
            self.win_grid.addWidget(row)
            self.cards.append((row, lbl, eidx))
    else:
        # 卡片靠左紧凑排列：卡片之间固定间距，行尾空白统一吸收；
        # 最后一行不足时不补位也不拉开，保持与上面各行同样的间距。
        gap = CARD_GAP
        for start in range(0, len(view_order), COLS):
            chunk = view_order[start:start + COLS]
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(gap)
            for eidx in chunk:
                cell = QWidget()
                cell.setFixedSize(CARD_W, CARD_H)
                cell.setCursor(QCursor(Qt.PointingHandCursor))
                imgl = ClickableLabel(lambda i=eidx: self.toggle(i))
                # 图片铺满整张卡片：整卡任意位置都能点，且只由图片这一个回调触发 toggle。
                # （父 cell 不再绑 mousePressEvent，避免事件传播造成双触发=选中又取消。）
                imgl.setFixedSize(CARD_W, CARD_H)
                imgl.setAlignment(Qt.AlignLeft | Qt.AlignTop)
                v = QVBoxLayout(cell)
                v.setContentsMargins(0, 0, 0, 0)
                v.addWidget(imgl)
                row.addWidget(cell)
                self.cards.append((cell, imgl, eidx))
            row.addStretch(1)
            self.win_grid.addLayout(row)
    self.win_grid.addStretch(1)
    self.refresh_win()


def refresh_win(self):
    order = {idx: k + 1 for k, idx in enumerate(self.chosen_indices())}
    self.render_tiles()
    if list_mode:
        for row, lbl, eidx in self.cards:
            on = self.sel[eidx]
            number = order.get(eidx, 0) if on else 0
            title = entries[eidx][5]
            lbl.setText(("%d. %s" % (number, title)) if on else title)
            lbl.setStyleSheet("color:%s;" % (T["accent"] if on else T["sub"]))
            row.setStyleSheet(("QFrame#card{background:%s;border:1px solid %s;border-radius:0;}" %
                               (T["soft"] if on else T["panel"],
                                T["accent"] if on else T["border"])))
    else:
        for _, imgl, eidx in self.cards:
            on = self.sel[eidx]
            number = order.get(eidx, 0) if on else 0
            key = (eidx, on, number)
            if key not in self._card_cache:
                self._card_cache[key] = qpix(render_card(
                    base[eidx], on, number, entries[eidx][5]))
            imgl.setPixmap(self._card_cache[key])
    self.draw_preview(len(order))
    self.refresh_free_ui()
    # 自由排列自动全选会改变勾选，这里按实时勾选数显示，避免计数器滞后。
    self.counter.setText("%d / %d" % (len(self.chosen_indices()), nslots(layout_slug)))
    self.hint_text.setText("点击列表项勾选" if list_mode else "点击卡片勾选")


def draw_preview(self, count=0):
    if layout_slug == "free":
        rects = self.free_fractions()
        key = ("free", count, tuple(rects))
    else:
        rects = None
        key = (layout_slug, count)
    if key in self._preview_cache:
        self.pv.setPixmap(self._preview_cache[key])
        return
    s = 3
    PV_W = 284
    PV_H = max(100, int(PV_W * SH / max(1, SW)))
    im = Image.new("RGBA", (PV_W * s, PV_H * s), T["panel"])
    d = ImageDraw.Draw(im)
    p = lambda v: int(v * s)
    # 与自由排列画布同款：内缩 10px、无灰色外框，两页预览视觉大小一致。
    pad = 10
    bx0, by0, bx1, by1 = p(pad), p(pad), p(PV_W - pad), p(PV_H - pad)
    d.rectangle((bx0, by0, bx1, by1), fill=T["tile"])
    bw, bh = bx1 - bx0, by1 - by0
    gap = p(3)
    if layout_slug == "free":
        slots = rects if rects else [(0, 0, 1, 1)]
    else:
        slots = SLOTS[layout_slug] if count <= 0 else slot_fractions(layout_slug, count)
    for k, (x, y, w, h) in enumerate(slots):
        x0, y0 = bx0 + int(x * bw) + gap, by0 + int(y * bh) + gap
        x1, y1 = bx0 + int((x + w) * bw) - gap, by0 + int((y + h) * bh) - gap
        on = k < count
        d.rectangle((x0, y0, x1, y1),
                    fill=T["accent"] if on else T["muted"],
                    outline=T["accent"] if on else T["border"], width=p(2) if on else p(1))
        d.text(((x0 + x1) / 2, (y0 + y1) / 2), str(k + 1),
               font=pf(10, True, s), fill=T["on"] if on else T["sub"], anchor="mm")
    self._preview_cache[key] = qpix(im.resize((PV_W, PV_H), RESAMPLE))
    self.pv.setPixmap(self._preview_cache[key])
    self.preview_hint.setText("已选 %d 个窗口，按序号依次落入对应区块。" % count)


def chosen_indices(self):
    picked = [i for i in self.pick_order if i < len(self.sel) and self.sel[i]]
    seen = set(picked)
    for i in view_order:
        if i < len(self.sel) and self.sel[i] and i not in seen:
            picked.append(i)
    return picked


def ensure_free_rects(self):
    """为每个勾选窗口准备矩形；新勾选的进空闲网格，用户拖过的保持不动。"""
    picked = self.chosen_indices()
    alive = {entries[i][0] for i in picked}
    for wid in list(self.free_rects):
        if wid not in alive:
            del self.free_rects[wid]
    if not picked:
        return
    # 3×3 参考网格，按屏幕比例切分；只给"新勾选"的窗口分配空格。
    cells = [(int(c * 100 / 3), int(r * 100 / 3), int(100 / 3), int(100 / 3))
             for r in range(3) for c in range(3)]

    def occupied(cell):
        cx, cy = cell[0] + cell[2] / 2, cell[1] + cell[3] / 2
        return any(x <= cx <= x + w and y <= cy <= y + h
                   for x, y, w, h in self.free_rects.values())

    for i in picked:
        wid = entries[i][0]
        if wid in self.free_rects:
            continue
        cell = next((c for c in cells if not occupied(c)), None)
        self.free_rects[wid] = cell or (0, 0, 50, 50)


def free_fractions(self):
    picked = self.chosen_indices()
    self.ensure_free_rects()
    return [self.free_rects[entries[i][0]] for i in picked]


def refresh_free_ui(self):
    if not hasattr(self, "free_box"):
        return
    picked = self.chosen_indices()
    self.ensure_free_rects()
    visible = layout_slug == "free"
    # 两个页面在同一固定容器里切换，容器和后续版面都不会移动。
    self.preview_stack.setCurrentIndex(1 if visible else 0)
    if not visible:
        return
    # 顶部不再放说明文字；画布下方保留固定文案，换行问题由不换行 + 固定高度根治。
    self.free_hint.setText("右侧选择窗口，预览中可拖动排列")
    self.free_canvas.update()


def set_layout(self, slug):
    global layout_slug
    prev_slug = layout_slug
    limit = nslots(slug)
    chosen = self.chosen_indices()
    if slug == "free" and prev_slug != "free":
        self.set_status("已切换到「自由排列」：点右侧窗口，预览中依次出现可拖动编号矩形")
    elif len(chosen) > limit:
        for i in chosen[limit:]:
            self.sel[i] = False
            if i in self.pick_order:
                self.pick_order.remove(i)
        self.set_status("已切换到「%s」，超出区块数，保留前 %d 个窗口" %
                        (LAYOUT_NAMES[slug], limit), True)
    else:
        self.set_status("已切换到「%s」，窗口按新布局自动排列" % LAYOUT_NAMES[slug])
    layout_slug = slug
    self.refresh_win()


def toggle(self, i):
    if self.sel[i]:
        self.sel[i] = False
        if i in self.pick_order:
            self.pick_order.remove(i)
        self.set_status("")
    elif nslots(layout_slug) == 1:
        self.sel = [False] * len(self.sel)
        self.pick_order = [i]
        self.sel[i] = True
        self.set_status("")
    elif len(self.chosen_indices()) >= nslots(layout_slug):
        self.set_status("「%s」只有 %d 个区块，请先取消一个窗口" %
                        (LAYOUT_NAMES[layout_slug], nslots(layout_slug)), True)
        return
    else:
        self.sel[i] = True
        self.pick_order.append(i)
        self.set_status("")
    self.refresh_win()


def set_all(self, on):
    limit = nslots(layout_slug)
    self.sel = [False] * len(self.sel)
    self.pick_order = []
    if on:
        for i in view_order[:limit]:
            self.sel[i] = True
            self.pick_order.append(i)
        self.set_status("该布局最多 %d 个窗口，已选中前 %d 个" %
                        (limit, min(limit, len(entries))), len(entries) > limit)
    else:
        self.set_status("")
    self.refresh_win()


def change_grid(self, dcols=0, drows=0):
    global grid_cols, grid_rows
    if list_mode:
        return
    if dcols:
        grid_cols = max(1, min(10, grid_cols + dcols))
    if drows:
        grid_rows = max(1, min(10, grid_rows + drows))
    self.cols_lbl.setText(str(grid_cols))
    self.rows_lbl.setText(str(grid_rows))
    save_panel_prefs()
    self.render_win_cards()
    self.set_status("卡片网格已调整为 %d 行 × %d 列" % (grid_rows, grid_cols))


def cycle_sort(self):
    global sort_mode, view_order
    sort_mode = "title" if sort_mode == "default" else "default"
    self.sort_btn.setText("排序：标题" if sort_mode == "title" else "排序：默认")
    view_order = display_order()
    self.render_win_cards()
    self.set_status("已按窗口标题排序，编号保持点击顺序不变" if sort_mode == "title"
                    else "已恢复默认窗口顺序")


def set_grid_enabled(self, enabled):
    for b in (self.col_minus, self.col_plus, self.row_minus, self.row_plus):
        b.setEnabled(enabled)


def toggle_list_mode(self):
    global list_mode
    list_mode = not list_mode
    self.mode_btn.setText("微缩图模式" if list_mode else "列表模式")
    self.set_grid_enabled(not list_mode)
    save_panel_prefs()
    self.render_win_cards()
    self.set_status("已切换到列表模式，行列设置暂不可用" if list_mode
                    else "已恢复微缩图模式，行列设置可用")


def do_apply(self):
    chosen = self.chosen_indices()
    if not chosen:
        self.set_status("请先勾选至少一个窗口", True)
        return
    if layout_slug == "free":
        rects = self.free_fractions()
        payload = [{"id": entries[i][0], "x": r[0], "y": r[1],
                    "width": r[2], "height": r[3]}
                   for i, r in zip(chosen, rects)]
        ok, msg = send("apply", "free", *(entries[i][0] for i in chosen),
                       json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    else:
        ok, msg = send("apply", layout_slug, *(entries[i][0] for i in chosen))
    if ok:
        self.set_status((msg or "布局已应用") + " · 面板将最小化")
        self._schedule_minimize()
    else:
        self.set_status(msg or "应用失败", True)


def apply_live_refresh(self, new_entries, thumbs, entries_changed):
    global entries, N, base, view_order, _entries_sig
    if entries_changed:
        old_thumbs = {entries[i][0]: base[i] for i in range(len(entries))}
        old_pick = [entries[i][0] for i in self.pick_order
                    if i < len(self.sel) and self.sel[i]]
        entries = new_entries
        N = len(entries)
        # 窗口列表换了，允许自由排列重新按当前列表自动全选一次。
        self._free_auto_done = False
        id_to_idx = {w[0]: i for i, w in enumerate(entries)}
        self.sel = [False] * len(entries)
        self.pick_order = []
        for wid in old_pick:
            i = id_to_idx.get(wid)
            if i is not None and not self.sel[i]:
                self.sel[i] = True
                self.pick_order.append(i)
        base = [thumbs.get(w[0]) or old_thumbs.get(w[0])
                or Image.new("RGB", (RAW_TW, RAW_TH), T["muted"]) for w in entries]
        view_order = display_order()
        _entries_sig = entries_signature(entries)
        self.render_win_cards()
    else:
        touched = False
        for i, w in enumerate(entries):
            im = thumbs.get(w[0])
            if im is not None:
                base[i] = im
                touched = True
        if touched:
            self._card_cache.clear()
            self.refresh_win()


# ---------- 页面二：布局管理 ----------
def build_layout_page(self, page):
    lay = QHBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(14)
    left = mk_frame(page, "card")
    left.setFixedWidth(320)
    lay.addWidget(left)
    right = mk_frame(page, "card")
    lay.addWidget(right, 1)
    lv = QVBoxLayout(left)
    lv.setContentsMargins(14, 12, 14, 12)
    lv.setSpacing(6)
    head = QHBoxLayout()
    head.addWidget(mk_label("① 布局列表", 10, True, color=T["accent"]))
    self.count_badge = mk_label("", 9, True, color=T["accent"])
    head.addWidget(self.count_badge)
    head.addStretch(1)
    lv.addLayout(head)
    self.layout_scroll = QScrollArea()
    self.layout_scroll.setWidgetResizable(True)
    self.layout_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    self.layout_scroll.viewport().setStyleSheet("background:%s;" % T["panel"])
    self.layout_inner = QWidget()
    self.layout_inner.setStyleSheet("background:%s;" % T["panel"])
    self.layout_list = QVBoxLayout(self.layout_inner)
    self.layout_list.setContentsMargins(2, 2, 6, 2)
    self.layout_list.setSpacing(6)
    self.layout_list.addStretch(1)
    self.layout_scroll.setWidget(self.layout_inner)
    lv.addWidget(self.layout_scroll, 1)

    rv = QVBoxLayout(right)
    rv.setContentsMargins(16, 12, 16, 12)
    rv.setSpacing(6)
    rv.addLayout(_section("② 保存当前布局", 0))
    rv.addWidget(mk_label("当前有 %d 个可管理窗口，保存后可随时一键恢复" % current_count,
                          9, color=T["sub"]))
    row = QHBoxLayout()
    row.setSpacing(8)
    self.name_edit = QLineEdit("布局 %d" % (len(items) + 1))
    # 输入框与规则表单同宽，不再铺满整行。
    self.name_edit.setFixedWidth(208)
    row.addWidget(self.name_edit)
    # 与卡片内「加载布局」同款：small 号青底白字、不加粗。
    save_b = mk_btn("保存", lambda: self.do_save(), size=8, bold=False)
    save_b.setObjectName("on")
    row.addWidget(save_b)
    row.addStretch(1)
    rv.addLayout(row)
    # 布局操作移到左侧每张布局卡片内（删除 / 重命名 / 加载布局），右侧不再单列一块。
    rv.addLayout(_section("③ 布局预览", 8))
    self.preview_lbl = QLabel()
    self.preview_lbl.setAlignment(Qt.AlignCenter)
    rv.addWidget(self.preview_lbl)
    rv.addStretch(1)
    tip = mk_frame(right, "card")
    tv = QVBoxLayout(tip)
    tv.setContentsMargins(12, 10, 12, 10)
    tv.addWidget(mk_label("操作提示", 10, True, color=T["accent"]))
    tv.addWidget(mk_label(
        "· 保存：记录当前所有窗口的位置与大小\n"
        "· 加载：按当前屏幕比例恢复窗口落位\n"
        "· 删除：需连续点击两次确认，避免误删", 9, color=T["sub"], wrap=True))
    rv.addWidget(tip)
    self.del_armed = [False, -1]
    self.del_timer = QTimer(self)
    self.del_timer.setSingleShot(True)
    self.del_timer.timeout.connect(self.disarm_delete)
    self.del_btns = {}
    self.refresh_list(with_preview=True)


def refresh_list(self, with_preview=True):
    while self.layout_list.count():
        item = self.layout_list.takeAt(0)
        w = item.widget()
        if w:
            w.deleteLater()
    self.layout_list.addStretch(1)
    self.count_badge.setText("%d 个" % len(items))
    self.del_btns.clear()
    for i, item in enumerate(items):
        on = i == sel_idx
        card = mk_frame(self.layout_inner, "card")
        # 与自动布局规则列表同款：白底、细边框，选中只用强调色边框标识，不铺灰底。
        # 注意：Qt 中控件自带内联样式会屏蔽全局 QSS 对子控件（按钮）的作用，
        # 因此这里把卡片内按钮的样式一并写进内联样式，避免 primary 按钮白底白字。
        card.setStyleSheet(
            "QFrame#card{background:%s;border:1px solid %s;border-radius:0;}"
            "QPushButton{background:%s;color:%s;border:0;border-radius:0;"
            "padding:6px 14px;font-size:%dpx;font-weight:normal;}"
            "QPushButton#primary{background:%s;color:%s;font-weight:normal;}"
            "QPushButton#ghost{background:transparent;color:%s;border:1px solid %s;}"
            "QPushButton#ghost:hover{background:%s;color:%s;}" %
            (T["panel"], T["accent"] if on else T["border"],
             T["muted"], T["sub"], _px_size(10),
             T["accent"], T["on"],
             T["sub"], T["border"], T["soft"], T["accent"]))
        v = QVBoxLayout(card)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(6)
        head = QHBoxLayout()
        bar = QFrame()
        bar.setFixedWidth(3)
        bar.setStyleSheet("background:%s;border-radius:0;" %
                          (T["accent"] if on else "transparent"))
        head.addWidget(bar)
        txt = QVBoxLayout()
        txt.setSpacing(2)
        txt.addWidget(mk_label(item["name"], 10, True,
                               color=T["accent"] if on else T["sub"]))
        txt.addWidget(mk_label('%s  ·  %d 个窗口' % (item["created"], item["count"]),
                               9, color=T["sub"]))
        head.addLayout(txt, 1)
        v.addLayout(head)
        ops = QHBoxLayout()
        ops.addStretch(1)
        b_del = mk_btn("删除", lambda _=False, k=i: self.do_delete(k), size=8)
        # 与功能设置「修改」同款 ghost 样式（透明底 + 细边框）。
        b_ren = mk_btn("重命名", lambda _=False, k=i: self.do_rename(k),
                       size=8, ghost=True)
        b_load = mk_btn("加载布局", lambda _=False, k=i: self.do_load(k),
                        size=8, primary=True, bold=False)
        self.del_btns[i] = b_del
        for b in (b_del, b_ren, b_load):
            ops.addWidget(b)
        v.addLayout(ops)
        card.mousePressEvent = lambda ev, k=i: self.select(k)
        card.mouseDoubleClickEvent = lambda ev, k=i: self.do_load(k)
        # 插回到 stretch 之前
        self.layout_list.insertWidget(self.layout_list.count() - 1, card)
    if not items:
        empty = mk_label("暂无保存的布局\n在右侧输入名称，点击「保存」即可记录当前布局",
                         9, color=T["sub"], wrap=True)
        empty.setAlignment(Qt.AlignLeft)
        self.layout_list.insertWidget(self.layout_list.count() - 1, empty)
    if with_preview:
        self.refresh_preview()


def render_preview_img(item):
    s = 3
    PV2_W, PV2_H = 380, 196
    im = Image.new("RGBA", (PV2_W * s, PV2_H * s), T["panel"])
    d = ImageDraw.Draw(im)
    p = lambda v: int(v * s)
    bx0, by0, bx1, by1 = p(12), p(10), p(PV2_W - 12), p(PV2_H - 10)
    rounded(d, (bx0, by0, bx1, by1), p(10), fill=T["tile"], outline=T["border"], width=p(1))
    if not item or not item.get("rects"):
        d.text(((bx0 + bx1) / 2, (by0 + by1) / 2), "暂无几何预览",
               font=pf(12, False, s), fill=T["sub"], anchor="mm")
    else:
        bw, bh = bx1 - bx0, by1 - by0
        gap = p(3)
        for k, chunk in enumerate(item["rects"].split(";")):
            nums = chunk.split(",")
            if len(nums) != 4:
                continue
            try:
                x, y, w, h = (int(v) for v in nums)
            except ValueError:
                continue
            x, y = min(10000, max(0, x)), min(10000, max(0, y))
            w, h = min(10000 - x, max(0, w)), min(10000 - y, max(0, h))
            if w <= 0 or h <= 0:
                continue
            x0, y0 = bx0 + int(x / 10000 * bw) + gap, by0 + int(y / 10000 * bh) + gap
            x1, y1 = bx0 + int((x + w) / 10000 * bw) - gap, by0 + int((y + h) / 10000 * bh) - gap
            if x1 <= x0 or y1 <= y0:
                continue
            rounded(d, (x0, y0, x1, y1), p(6), fill=T["accent"], outline=T["accent"], width=p(2))
            d.text(((x0 + x1) / 2, (y0 + y1) / 2), str(k + 1),
                   font=pf(11, True, s), fill=T["on"], anchor="mm")
    return im.resize((PV2_W, PV2_H), RESAMPLE)


def refresh_preview(self):
    item = items[sel_idx] if 0 <= sel_idx < len(items) else None
    self.preview_lbl.setPixmap(qpix(render_preview_img(item)))


def select(self, idx):
    global sel_idx
    sel_idx = idx
    self.refresh_list()


def do_save(self):
    name = self.name_edit.text().strip()
    if not name:
        self.set_status("请先输入布局名称", True)
        return
    ok, msg = send("save", name)
    if ok:
        parts = msg.split("\t", 2)
        shown = parts[0] if parts and parts[0] else "已保存"
        count, rects = current_count, current_rects
        if len(parts) >= 2:
            try:
                count = int(parts[1])
            except ValueError:
                pass
        if len(parts) >= 3:
            rects = parts[2]
        items.append(dict(name=name, created="刚刚", count=count, rects=rects))
        select(self, len(items) - 1)
        self.name_edit.setText("布局 %d" % (len(items) + 1))
    else:
        self.refresh_list()
    self.set_status(msg.split("\t", 1)[0] if msg else "", not ok)


def do_load(self, idx=None):
    global sel_idx
    k = sel_idx if idx is None else idx
    if not (0 <= k < len(items)):
        return
    sel_idx = k
    ok, msg = send("load", str(k))
    self.set_status(msg, not ok)
    if ok:
        self._schedule_minimize()


def do_rename(self, idx=None):
    global sel_idx
    k = sel_idx if idx is None else idx
    if not (0 <= k < len(items)):
        return
    sel_idx = k
    result = ask_name(self, "重命名布局", items[k]["name"])
    if result is None:
        return
    result = result.strip()
    if not result or result == items[k]["name"]:
        return
    ok, msg = send("rename", str(k), result)
    if ok:
        items[k]["name"] = result
        self.refresh_list()
    self.set_status(msg, not ok)


def disarm_delete(self):
    self.del_armed = [False, -1]
    for b in getattr(self, "del_btns", {}).values():
        try:
            b.setText("删除")
        except RuntimeError:
            pass


def do_delete(self, idx=None):
    global sel_idx
    k = sel_idx if idx is None else idx
    if not (0 <= k < len(items)):
        return
    if not self.del_armed[0] or self.del_armed[1] != k:
        self.disarm_delete()
        self.del_armed = [True, k]
        b = self.del_btns.get(k)
        if b:
            b.setText("再点确认")
        self.set_status("再点一次「删除」确认删除「%s」，4 秒内有效" % items[k]["name"], True)
        self.del_timer.start(4000)
        return
    name = items[k]["name"]
    ok, msg = send("delete", str(k))
    self.disarm_delete()
    if ok:
        items.pop(k)
        sel_idx = min(k, len(items) - 1)
        self.refresh_list()
        self.name_edit.setText("布局 %d" % (len(items) + 1))
    else:
        self.refresh_list()
    self.set_status(msg or "已删除「%s」" % name, not ok)


def ask_name(self, title, initial):
    dlg = QDialog(self)
    dlg.setWindowTitle("轻格分窗 - " + title)
    dlg.setFixedSize(440, 160)
    dlg.setWindowModality(Qt.ApplicationModal)
    v = QVBoxLayout(dlg)
    v.setContentsMargins(20, 18, 20, 16)
    v.setSpacing(10)
    v.addWidget(mk_label(title, 11, True))
    edit = QLineEdit(initial)
    v.addWidget(edit)
    btns = QHBoxLayout()
    btns.addStretch(1)
    cancel = mk_btn("取消", lambda: dlg.reject(), size=9)
    ok = mk_btn("确定", lambda: dlg.accept(), primary=True, size=9)
    btns.addWidget(cancel)
    btns.addWidget(ok)
    v.addLayout(btns)
    edit.returnPressed.connect(lambda: dlg.accept())
    edit.selectAll()
    if dlg.exec_() == QDialog.Accepted:
        return edit.text().strip()
    return None


# ---------- 页面三：自动布局（窗口规则） ----------
RULE_FIELDS = (("title", "窗口标题"), ("class", "窗口类名"), ("process", "进程名"))
RULE_MODES = (("fuzzy", "模糊（包含）"), ("exact", "精确（完全相同）"))
RULE_PRESETS = (
    ("whole", "整个屏幕"), ("left_half", "左半屏"), ("right_half", "右半屏"),
    ("top_half", "上半屏"), ("bottom_half", "下半屏"),
    ("left_two_thirds", "左 2/3"), ("right_two_thirds", "右 2/3"),
    ("top_left", "左上四分之一"), ("top_right", "右上四分之一"),
    ("bottom_left", "左下四分之一"), ("bottom_right", "右下四分之一"),
    ("center", "居中半屏"), ("custom", "自定义比例…"))
RULE_DEFAULTS = {
    "enabled": True, "name": "", "field": "title", "mode": "fuzzy",
    "pattern": "", "preset": "bottom_right",
    "custom": {"x": 0, "y": 50, "width": 50, "height": 50}}
RULE_PRESET_PCT = {
    "whole": (0, 0, 100, 100), "left_half": (0, 0, 50, 100),
    "right_half": (50, 0, 50, 100), "top_half": (0, 0, 100, 50),
    "bottom_half": (0, 50, 100, 50), "left_two_thirds": (0, 0, 67, 100),
    "right_two_thirds": (33, 0, 67, 100), "top_left": (0, 0, 50, 50),
    "top_right": (50, 0, 50, 50), "bottom_left": (0, 50, 50, 50),
    "bottom_right": (50, 50, 50, 50), "center": (25, 25, 50, 50)}
RULE_PRESET_SHORT = {
    "whole": "整屏", "left_half": "左半", "right_half": "右半",
    "top_half": "上半", "bottom_half": "下半", "left_two_thirds": "左⅔",
    "right_two_thirds": "右⅔", "top_left": "左上", "top_right": "右上",
    "bottom_left": "左下", "bottom_right": "右下", "center": "居中"}
_PICK_LABELS = {"title": "选窗口标题", "class": "选窗口类名", "process": "选进程名"}


def build_rules_page(self, page):
    global rules_on, rule_list, editing_idx
    rules_on = [False]
    rule_list = []
    editing_idx = [None]
    lay = QHBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(14)
    left = mk_frame(page, "card")
    left.setFixedWidth(320)
    lay.addWidget(left)
    right = mk_frame(page, "card")
    lay.addWidget(right, 1)
    lv = QVBoxLayout(left)
    lv.setContentsMargins(14, 12, 14, 12)
    lv.setSpacing(6)
    lv.addLayout(_section("① 自动布局", 0))
    sc = mk_frame(left, "card")
    hl = QHBoxLayout(sc)
    hl.setContentsMargins(12, 10, 12, 10)
    hl.addWidget(mk_label("开启后，新窗口出现时按规则自动落位", 9, color=T["sub"], wrap=True), 1)
    self.rules_switch_btn = mk_btn("已关闭", lambda: self.toggle_rules_switch(), size=9)
    hl.addWidget(self.rules_switch_btn)
    lv.addWidget(sc)
    lv.addLayout(_section("② 规则列表", 6))
    self.rule_scroll = QScrollArea()
    self.rule_scroll.setWidgetResizable(True)
    self.rule_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    self.rule_scroll.viewport().setStyleSheet("background:%s;" % T["panel"])
    self.rule_inner = QWidget()
    self.rule_inner.setStyleSheet("background:%s;" % T["panel"])
    self.rule_list_box = QVBoxLayout(self.rule_inner)
    self.rule_list_box.setContentsMargins(0, 0, 4, 0)
    self.rule_list_box.setSpacing(6)
    self.rule_list_box.addStretch(1)
    self.rule_scroll.setWidget(self.rule_inner)
    lv.addWidget(self.rule_scroll, 1)
    self.paint_rules_switch()

    rv = QVBoxLayout(right)
    rv.setContentsMargins(16, 12, 16, 12)
    rv.setSpacing(6)
    rv.addLayout(_section("③ 编辑规则", 0))
    formrow = QHBoxLayout()
    formrow.setSpacing(18)
    form = QGridLayout()
    form.setVerticalSpacing(6)
    form.setHorizontalSpacing(10)
    form_h = 28
    r = 0
    self.rule_name_edit = QLineEdit()
    form.addWidget(mk_label("规则名称", 9, color=T["sub"]), r, 0)
    self.rule_name_edit.setFixedSize(208, form_h)
    form.addWidget(self.rule_name_edit, r, 1); r += 1
    self.field_combo = QComboBox()
    self.field_combo.addItem("窗口标题", "title")
    self.field_combo.addItem("窗口类名", "class")
    self.field_combo.addItem("进程名", "process")
    self.field_combo.setFixedSize(208, form_h)
    form.addWidget(mk_label("匹配字段", 9, color=T["sub"]), r, 0)
    form.addWidget(self.field_combo, r, 1); r += 1
    self.mode_combo = QComboBox()
    self.mode_combo.addItem("模糊（包含）", "fuzzy")
    self.mode_combo.addItem("精确（完全相同）", "exact")
    self.mode_combo.setFixedSize(208, form_h)
    form.addWidget(mk_label("匹配模式", 9, color=T["sub"]), r, 0)
    form.addWidget(self.mode_combo, r, 1); r += 1
    self.pattern_edit = QLineEdit()
    self.pattern_edit.setFixedSize(208, form_h)
    form.addWidget(mk_label("匹配文本", 9, color=T["sub"]), r, 0)
    form.addWidget(self.pattern_edit, r, 1); r += 1
    self.pick_combo = QPushButton("选窗口标题 ▾")
    self.pick_combo.setFixedSize(208, form_h)
    self.pick_combo.clicked.connect(self.pick_pattern)
    self.pick_combo.setStyleSheet(
        "QPushButton{background:%s;color:%s;border:1px solid %s;border-radius:0;"
        "text-align:left;padding:0 10px;}" % (T["tile"], T["text"], T["border"]))
    form.addWidget(mk_label("手动选择", 9, color=T["sub"]), r, 0)
    form.addWidget(self.pick_combo, r, 1); r += 1
    # 与规则卡片「已启用」同款：small 号青底白字、不加粗、靠右、更短。
    save_rule = mk_btn("保存规则", lambda: self.save_rule_form(), size=8, bold=False)
    save_rule.setObjectName("on")
    save_rule.setFixedSize(78, form_h)
    form.addWidget(save_rule, r, 1, Qt.AlignRight)
    self.field_combo.currentIndexChanged.connect(self._paint_pick_combo)
    formrow.addLayout(form)

    # 目标区域可视化
    target = mk_frame(page, "card")
    tv = QVBoxLayout(target)
    tv.setContentsMargins(12, 10, 12, 10)
    tv.setSpacing(6)
    tv.addWidget(mk_label("目标区域 · 点选预设或在下方拖动调整", 10, True, color=T["accent"]))
    self.rv_canvas = RegionCanvas(target, self)
    rv_w = 340
    self.rv_canvas.setFixedSize(rv_w, max(120, int(round(rv_w * SH / max(1, SW)))))
    # 按屏幕比例绘制后水平居中，不再贴左。
    canvas_row = QHBoxLayout()
    canvas_row.addStretch(1)
    canvas_row.addWidget(self.rv_canvas)
    canvas_row.addStretch(1)
    tv.addLayout(canvas_row)
    self.rv_hint = mk_label("", 8, color=T["sub"], wrap=True)
    tv.addWidget(self.rv_hint)
    presets = QGridLayout()
    presets.setSpacing(3)
    self.rv_preset_btns = {}
    for i, (slug, name) in enumerate(RULE_PRESETS):
        if slug == "custom":
            continue
        b = mk_btn(RULE_PRESET_SHORT.get(slug, name),
                   lambda _=False, s=slug: self.rv_choose_preset(s), size=8)
        b.setObjectName("chip")
        b.setCheckable(True)
        presets.addWidget(b, i // 6, i % 6)
        self.rv_preset_btns[slug] = b
    tv.addLayout(presets)
    formrow.addWidget(target, 1)
    rv.addLayout(formrow, 1)
    rv.addLayout(_section("④ 说明", 8))
    rv.addWidget(mk_label(
        "· 按列表从上到下匹配，第一条命中的生效；按住卡片拖动调优先级。\n"
        "· 字段：窗口标题 / 类名 / 进程名（读不到进程名时用类名）。\n"
        "· 匹配文本可直接打字；或点「手动选择」按当前字段从现有窗口挑选。\n"
        "· 新窗口或最小化恢复时触发；全屏跳过，最小化 / 最大化照常落位。\n"
        "· Alt+4 手动把当前窗口按规则复位。\n"
        "· 目标区域可点预设，也可在预览框内拖动调整。",
        9, color=T["sub"], wrap=True))
    self.rv_choose_preset("bottom_right")


HANDLE = 9          # 四角拉伸把手命中半径（像素）
HANDLE_BOX = 10     # 把手绘制边长


def _corner_mode(pos, x0, y0, x1, y1, radius=HANDLE):
    """命中四角返回拉伸模式（nw/ne/sw/se），否则 None。"""
    for name, cx, cy in (("nw", x0, y0), ("ne", x1, y0),
                         ("sw", x0, y1), ("se", x1, y1)):
        if abs(pos.x() - cx) <= radius and abs(pos.y() - cy) <= radius:
            return name
    return None


def _resize_box(mode, ox0, oy0, ox1, oy1, px, py):
    """按四角拉伸模式与当前鼠标位置算新矩形，保证左上角不大于右下角。"""
    if mode == "nw":
        return (min(px, ox1 - 12), min(py, oy1 - 12), ox1, oy1)
    if mode == "ne":
        return (ox0, min(py, oy1 - 12), max(px, ox0 + 12), oy1)
    if mode == "sw":
        return (min(px, ox1 - 12), oy0, ox1, max(py, oy0 + 12))
    return (ox0, oy0, max(px, ox0 + 12), max(py, oy0 + 12))  # se


def _draw_handles(p, x0, y0, x1, y1, color):
    """只在矩形四角画小方块（拉伸把手）。"""
    p.fillRect(QRect(int(x0) - HANDLE_BOX // 2, int(y0) - HANDLE_BOX // 2,
                     HANDLE_BOX, HANDLE_BOX), color)
    p.fillRect(QRect(int(x1) - HANDLE_BOX // 2, int(y0) - HANDLE_BOX // 2,
                     HANDLE_BOX, HANDLE_BOX), color)
    p.fillRect(QRect(int(x0) - HANDLE_BOX // 2, int(y1) - HANDLE_BOX // 2,
                     HANDLE_BOX, HANDLE_BOX), color)
    p.fillRect(QRect(int(x1) - HANDLE_BOX // 2, int(y1) - HANDLE_BOX // 2,
                     HANDLE_BOX, HANDLE_BOX), color)


class RegionCanvas(QFrame):
    """目标区域可视化：点选预设 / 空白处拖出矩形 / 拖动内部移动 / 拖四角缩放。"""
    def __init__(self, parent, win):
        super().__init__(parent)
        self.win = win
        # 无控件边框：与静态排列预览同款（只有内缩的浅蓝区 + 虚线参考线）。
        self.setObjectName("panelcard")
        self.setCursor(QCursor(Qt.CrossCursor))
        self.setMouseTracking(True)   # 悬停到四角才显示把手
        self.pad = 10
        self.hover_corner = None
        self.drag = {"mode": None, "start": None, "origin": None, "rect": None}

    def bw(self):
        return self.width() - 2 * self.pad

    def bh(self):
        return self.height() - 2 * self.pad

    def pct_to_px(self, pct):
        x, y, w, h = pct
        return (self.pad + x * self.bw() / 100, self.pad + y * self.bh() / 100,
                self.pad + (x + w) * self.bw() / 100,
                self.pad + (y + h) * self.bh() / 100)

    def px_to_pct(self, box):
        x0, y0, x1, y1 = box
        x = max(0, min(100, round((x0 - self.pad) / self.bw() * 100)))
        y = max(0, min(100, round((y0 - self.pad) / self.bh() * 100)))
        w = max(1, min(100 - x, round((x1 - x0) / self.bw() * 100)))
        h = max(1, min(100 - y, round((y1 - y0) / self.bh() * 100)))
        return (x, y, w, h)

    def current_pct(self):
        if self.win.preset_var.get() == "custom":
            try:
                return tuple(int(self.win.custom_vars[k].get())
                             for k in ("x", "y", "width", "height"))
            except ValueError:
                return (0, 0, 100, 100)
        return RULE_PRESET_PCT.get(self.win.preset_var.get(), (0, 0, 100, 100))

    def clamp(self, box):
        x0, y0, x1, y1 = box
        x0 = max(self.pad, min(self.width() - self.pad, x0))
        x1 = max(self.pad, min(self.width() - self.pad, x1))
        y0 = max(self.pad, min(self.height() - self.pad, y0))
        y1 = max(self.pad, min(self.height() - self.pad, y1))
        if x1 - x0 < 12:
            x1 = min(self.width() - self.pad, x0 + 12)
            x0 = max(self.pad, x1 - 12)
        if y1 - y0 < 12:
            y1 = min(self.height() - self.pad, y0 + 12)
            y0 = max(self.pad, y1 - 12)
        return (x0, y0, x1, y1)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        box = QRect(self.pad, self.pad, self.bw(), self.bh())
        p.fillRect(box, QColor(T["tile"]))
        # 不画预览外框：只保留填充底色与三等分虚线。
        p.setPen(QPen(QColor(T["border"]), 1, Qt.DashLine))
        for i in (1, 2):
            gx = self.pad + self.bw() * i / 3
            gy = self.pad + self.bh() * i / 3
            p.drawLine(int(gx), self.pad, int(gx), self.height() - self.pad)
            p.drawLine(self.pad, int(gy), self.width() - self.pad, int(gy))
        rect = self.drag["rect"] or self.pct_to_px(self.current_pct())
        x0, y0, x1, y1 = rect
        p.fillRect(QRect(int(x0), int(y0), int(x1 - x0), int(y1 - y0)), QColor(T["soft"]))
        p.setPen(QPen(QColor(T["accent"]), 2))
        p.drawRect(QRect(int(x0), int(y0), int(x1 - x0), int(y1 - y0)))
        # 四角把手：拖拽中或鼠标悬停在可拉伸角时才显现。
        if self.drag["mode"] and self.drag["mode"] in ("nw", "ne", "sw", "se"):
            _draw_handles(p, x0, y0, x1, y1, QColor(T["accent"]))
        elif self.hover_corner:
            _draw_handles(p, x0, y0, x1, y1, QColor(T["accent"]))
        p.setPen(QPen(QColor(T["accent"])))
        p.setFont(qf(9, True))
        p.drawText(QRect(int(x0), int(y0), int(x1 - x0), int(y1 - y0)),
                   Qt.AlignCenter,
                   "自定义" if self.win.preset_var.get() == "custom"
                   else _preset_label(self.win.preset_var.get()))
        p.end()

    def mousePressEvent(self, ev):
        pos = ev.pos()
        x0, y0, x1, y1 = self.pct_to_px(self.current_pct())
        corner = _corner_mode(pos, x0, y0, x1, y1)
        if corner:
            self.drag["mode"] = corner
        elif x0 <= pos.x() <= x1 and y0 <= pos.y() <= y1:
            self.drag["mode"] = "move"
        else:
            self.drag["mode"] = "draw"
        self.drag["start"] = (pos.x(), pos.y())
        self.drag["origin"] = (x0, y0, x1, y1)
        self.drag["rect"] = (x0, y0, x1, y1)

    def leaveEvent(self, ev):
        if self.hover_corner:
            self.hover_corner = None
            self.setCursor(QCursor(Qt.CrossCursor))
            self.update()

    def mouseMoveEvent(self, ev):
        pos = ev.pos()
        if not self.drag["mode"]:
            # 悬停命中四角时显示把手并换成角尺寸光标。
            x0, y0, x1, y1 = self.pct_to_px(self.current_pct())
            corner = _corner_mode(pos, x0, y0, x1, y1)
            if corner != self.hover_corner:
                self.hover_corner = corner
                self.setCursor(QCursor(Qt.SizeFDiagCursor if corner in ("nw", "se")
                                       else Qt.SizeBDiagCursor if corner else Qt.CrossCursor))
                self.update()
            return
        sx, sy = self.drag["start"]
        ox0, oy0, ox1, oy1 = self.drag["origin"]
        mode = self.drag["mode"]
        if mode == "draw":
            box = self.clamp((min(sx, pos.x()), min(sy, pos.y()),
                              max(sx, pos.x()), max(sy, pos.y())))
        elif mode == "move":
            dx, dy = pos.x() - sx, pos.y() - sy
            box = self.clamp((ox0 + dx, oy0 + dy, ox1 + dx, oy1 + dy))
        else:
            box = self.clamp(_resize_box(mode, ox0, oy0, ox1, oy1, pos.x(), pos.y()))
        self.drag["rect"] = box
        self.update()

    def mouseReleaseEvent(self, ev):
        if not self.drag["mode"]:
            return
        box = self.drag["rect"]
        self.drag["mode"] = None
        self.drag["rect"] = None
        # 松手后按新位置重算悬停角，把手只在鼠标仍停在可拉伸角时继续显示。
        x0, y0, x1, y1 = self.pct_to_px(self.current_pct())
        self.hover_corner = _corner_mode(ev.pos(), x0, y0, x1, y1)
        if box:
            pct = self.px_to_pct(box)
            self.win.preset_var.set("custom")
            for k, v in zip(("x", "y", "width", "height"), pct):
                self.win.custom_vars[k].set(str(v))
            for b in self.win.rv_preset_btns.values():
                b.setChecked(False)
                b.setStyleSheet("background:%s;color:%s;border:1px solid %s;" %
                                (T["muted"], T["sub"], T["border"]))
        self.update()


class FreeCanvas(RegionCanvas):
    """自由排列画布：每个勾选窗口一个独立编号矩形，可分别拖动/缩放。"""
    def _rect_order(self):
        """按右侧勾选顺序返回 [(wid, 序号)]，画布编号与卡片编号一一对应。"""
        return [(entries[i][0], k + 1)
                for k, i in enumerate(self.win.chosen_indices())]

    def current_pct(self):
        # 自由排列没有单一"当前区域"：每个矩形由 free_rects 独立管理。
        return (0, 0, 100, 100)

    def _hit(self, pos):
        """命中检测：从最后画的（上层）往前找，返回 (wid, mode, origin)。"""
        for wid, _num in reversed(self._rect_order()):
            rect = self.win.free_rects.get(wid)
            if not rect:
                continue
            x0, y0, x1, y1 = self.pct_to_px(rect)
            corner = _corner_mode(pos, x0, y0, x1, y1)
            if corner:
                return wid, corner, (x0, y0, x1, y1)
            if x0 <= pos.x() <= x1 and y0 <= pos.y() <= y1:
                return wid, "move", (x0, y0, x1, y1)
        return None, None, None

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        box = QRect(self.pad, self.pad, self.bw(), self.bh())
        p.fillRect(box, QColor(T["tile"]))
        # 不画预览外框：只保留填充底色与三等分虚线。
        p.setPen(QPen(QColor(T["border"]), 1, Qt.DashLine))
        for i in (1, 2):
            gx = self.pad + self.bw() * i / 3
            gy = self.pad + self.bh() * i / 3
            p.drawLine(int(gx), self.pad, int(gx), self.height() - self.pad)
            p.drawLine(self.pad, int(gy), self.width() - self.pad, int(gy))
        drag_wid = self.drag.get("wid")
        for wid, num in self._rect_order():
            rect = self.win.free_rects.get(wid)
            if not rect:
                continue
            if wid == drag_wid and self.drag["rect"]:
                x0, y0, x1, y1 = self.drag["rect"]
            else:
                x0, y0, x1, y1 = self.pct_to_px(rect)
            active = wid == drag_wid
            p.fillRect(QRect(int(x0), int(y0), int(x1 - x0), int(y1 - y0)),
                       QColor(T["soft"] if active else T["tile_shape"]))
            p.setPen(QPen(QColor(T["accent"]), 2 if active else 1))
            p.drawRect(QRect(int(x0), int(y0), int(x1 - x0), int(y1 - y0)))
            # 四角把手：拖拽中或悬停在可拉伸角时才显现。
            if active and self.drag["mode"] in ("nw", "ne", "sw", "se"):
                _draw_handles(p, x0, y0, x1, y1, QColor(T["accent"]))
            elif wid == getattr(self, "hover_wid", None) and self.hover_corner:
                _draw_handles(p, x0, y0, x1, y1, QColor(T["accent"]))
            p.setPen(QPen(QColor(T["accent"])))
            p.setFont(qf(9, True))
            p.drawText(QRect(int(x0), int(y0), int(x1 - x0), int(y1 - y0)),
                       Qt.AlignCenter, str(num))
        p.end()

    def mousePressEvent(self, ev):
        wid, mode, origin = self._hit(ev.pos())
        if not wid:
            return
        self.drag["wid"] = wid
        self.drag["mode"] = mode
        self.drag["start"] = (ev.x(), ev.y())
        self.drag["origin"] = origin
        self.drag["rect"] = origin

    def mouseMoveEvent(self, ev):
        pos = ev.pos()
        if not self.drag["mode"]:
            # 悬停命中某矩形四角才显示把手、换角尺寸光标。
            wid, mode, _origin = self._hit(pos)
            corner = mode if mode in ("nw", "ne", "sw", "se") else None
            if corner != self.hover_corner or wid != getattr(self, "hover_wid", None):
                self.hover_corner = corner
                self.hover_wid = wid
                self.setCursor(QCursor(Qt.SizeFDiagCursor if corner in ("nw", "se")
                                       else Qt.SizeBDiagCursor if corner else Qt.CrossCursor))
                self.update()
            return
        sx, sy = self.drag["start"]
        ox0, oy0, ox1, oy1 = self.drag["origin"]
        if self.drag["mode"] == "move":
            dx, dy = pos.x() - sx, pos.y() - sy
            box = self.clamp((ox0 + dx, oy0 + dy, ox1 + dx, oy1 + dy))
        else:
            box = self.clamp(_resize_box(self.drag["mode"], ox0, oy0, ox1, oy1,
                                         pos.x(), pos.y()))
        self.drag["rect"] = box
        self.update()

    def mouseReleaseEvent(self, ev):
        if not self.drag["mode"]:
            return
        box = self.drag["rect"]
        wid = self.drag.get("wid")
        self.drag["mode"] = None
        self.drag["rect"] = None
        self.drag["wid"] = None
        if box and wid:
            self.win.free_rects[wid] = self.px_to_pct(box)
            self.win._preview_cache.clear()
            self.win.draw_preview(len(self.win.chosen_indices()))
        # 松手后按当前位置重算悬停角。
        hit_wid, hit_mode, _ = self._hit(ev.pos())
        self.hover_corner = hit_mode if hit_mode in ("nw", "ne", "sw", "se") else None
        self.hover_wid = hit_wid
        self.update()

    def leaveEvent(self, ev):
        if self.hover_corner or getattr(self, "hover_wid", None):
            self.hover_corner = None
            self.hover_wid = None
            self.setCursor(QCursor(Qt.CrossCursor))
            self.update()


def _field_label(field):
    return dict(RULE_FIELDS).get(field, field)


def _mode_label(mode):
    return dict(RULE_MODES).get(mode, mode)


def _preset_label(preset):
    return dict(RULE_PRESETS).get(preset, preset)


def _rule_title(r, idx):
    """规则卡第一行：序号 + 名称，与布局卡「布局 1」同一层级。"""
    return "%d. %s" % (idx + 1, r.get("name") or "未命名规则")


def _rule_detail(r):
    """规则卡第二行：条件摘要，与布局卡「刚刚 · 8 个窗口」同一层级。"""
    return "%s · %s · 匹配「%s」→ %s" % (
        _field_label(r.get("field")), _mode_label(r.get("mode")),
        r.get("pattern") or "空", _preset_label(r.get("preset")))


def paint_rules_switch(self):
    on = rules_on[0]
    b = self.rules_switch_btn
    b.setText("已开启" if on else "已关闭")
    b.setStyleSheet("background:%s;color:%s;" %
                    (T["accent"] if on else T["muted"], T["on"] if on else T["sub"]))


def toggle_rules_switch(self):
    rules_on[0] = not rules_on[0]
    self.paint_rules_switch()
    self.save_rules()


def _paint_pick_combo(self):
    field = self.field_combo.currentData()
    self.pick_combo.setText(_PICK_LABELS.get(field, "选窗口") + " ▾")


def pick_pattern(self):
    ok, msg = send("rule_candidates")
    if not ok:
        self.set_status(msg or "读取窗口列表失败", True)
        return
    try:
        cands = json.loads(msg)
    except (ValueError, TypeError):
        cands = []
    field = self.field_combo.currentData()
    values = []
    for c in cands:
        v = str(c.get(field, "") or "")
        if v and v not in values:
            values.append(v)
    menu = QMenu(self)
    if not values:
        a = menu.addAction("（当前没有可用窗口）")
        a.setEnabled(False)
    else:
        for v in values[:40]:
            label = v if len(v) <= 48 else v[:47] + "…"
            menu.addAction(label, lambda _=False, vv=v: self.pattern_edit.setText(vv))
    menu.exec_(self.pick_combo.mapToGlobal(self.pick_combo.rect().bottomLeft()))


def rv_choose_preset(self, slug):
    self.preset_var.set(slug)
    for s, b in self.rv_preset_btns.items():
        on = s == slug
        b.setChecked(on)
        b.setStyleSheet("background:%s;color:%s;border:1px solid %s;" %
                        (T["soft"] if on else T["muted"],
                         T["accent"] if on else T["sub"],
                         T["accent"] if on else T["border"]))
    self.rv_canvas.drag["rect"] = None
    self.rv_canvas.update()
    pct = self.rv_canvas.current_pct()
    label = _preset_label(slug) if slug != "custom" else "自定义"
    self.rv_hint.setText("当前：%s · X%d Y%d 宽%d 高%d\n空白处拖出矩形 / 拖动内部移动 / 拖右下角改大小" %
                         ((label,) + tuple(pct)))


def render_rule_cards(self):
    while self.rule_list_box.count():
        item = self.rule_list_box.takeAt(0)
        w = item.widget()
        if w:
            w.deleteLater()
    self.rule_list_box.addStretch(1)
    for i, r in enumerate(rule_list):
        card = mk_frame(self.rule_inner, "card")
        # 卡片统一白底；启用态仅用强调色边框标识，不再铺灰色/浅蓝底。
        # 内联样式会屏蔽全局 QSS 对子按钮的作用，按钮样式在此一并声明。
        card.setStyleSheet(
            "QFrame#card{background:%s;border:1px solid %s;border-radius:0;}"
            "QPushButton{background:%s;color:%s;border:0;border-radius:0;"
            "padding:6px 14px;font-size:%dpx;}"
            "QPushButton#primary{background:%s;color:%s;font-weight:bold;}" %
            (T["panel"], T["accent"] if r.get("enabled") else T["border"],
             T["muted"], T["sub"], _px_size(10),
             T["accent"], T["on"]))
        card.setCursor(QCursor(Qt.OpenHandCursor))
        card._rule_index = i
        v = QVBoxLayout(card)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(6)
        # 排版与布局卡片一致：第一行标题、第二行副标题，左对齐不换行堆叠。
        txt = QVBoxLayout()
        txt.setSpacing(2)
        txt.addWidget(mk_label(_rule_title(r, i), 10, True,
                               color=T["accent"] if r.get("enabled") else T["sub"]))
        txt.addWidget(mk_label(_rule_detail(r), 9, color=T["sub"], wrap=True))
        v.addLayout(txt)
        ops = QHBoxLayout()
        ops.addStretch(1)
        b_on = mk_btn("已启用" if r.get("enabled") else "已停用",
                      lambda _=False, k=i: self.toggle_rule_enabled(k), size=8)
        b_on.setStyleSheet("background:%s;color:%s;" %
                           (T["accent"] if r.get("enabled") else T["muted"],
                            T["on"] if r.get("enabled") else T["sub"]))
        b_edit = mk_btn("修改", lambda _=False, k=i: self.edit_rule(k), size=8)
        b_del = mk_btn("删除", lambda _=False, k=i: self.delete_rule(k), size=8)
        for b in (b_del, b_edit, b_on):
            ops.addWidget(b)
        v.addLayout(ops)
        self.rule_list_box.insertWidget(self.rule_list_box.count() - 1, card)


def toggle_rule_enabled(self, idx):
    if idx < 0 or idx >= len(rule_list):
        return
    rule_list[idx]["enabled"] = not bool(rule_list[idx].get("enabled"))
    self.render_rule_cards()
    self.save_rules()


def delete_rule(self, idx):
    rule_list.pop(idx)
    if editing_idx[0] == idx:
        editing_idx[0] = None
        self.clear_rule_form()
    self.render_rule_cards()
    self.save_rules()


def clear_rule_form(self):
    editing_idx[0] = None
    self.rule_name_edit.setText("")
    self.field_combo.setCurrentIndex(0)
    self.mode_combo.setCurrentIndex(0)
    self.pattern_edit.setText("")
    self.preset_var.set("bottom_right")
    for k, v in RULE_DEFAULTS["custom"].items():
        self.custom_vars[k].set(str(v))
    self.rv_choose_preset("bottom_right")


def edit_rule(self, idx):
    r = rule_list[idx]
    editing_idx[0] = idx
    self.rule_name_edit.setText(r.get("name", ""))
    fi = self.field_combo.findData(r.get("field", "title"))
    self.field_combo.setCurrentIndex(max(0, fi))
    mi = self.mode_combo.findData(r.get("mode", "fuzzy"))
    self.mode_combo.setCurrentIndex(max(0, mi))
    self.pattern_edit.setText(r.get("pattern", ""))
    self.preset_var.set(r.get("preset", "bottom_right"))
    c = r.get("custom") or RULE_DEFAULTS["custom"]
    for k in self.custom_vars:
        self.custom_vars[k].set(str(c.get(k, RULE_DEFAULTS["custom"][k])))
    self.rv_choose_preset(self.preset_var.get())


def save_rule_form(self):
    pattern = self.pattern_edit.text().strip()
    if not pattern:
        self.set_status("请填写匹配文本（不能为空，否则会误伤所有窗口）", True)
        return
    custom = dict(RULE_DEFAULTS["custom"])
    if self.preset_var.get() == "custom":
        for k in custom:
            try:
                custom[k] = int(self.custom_vars[k].get())
            except ValueError:
                self.set_status("自定义比例必须填数字", True)
                return
        if not (0 <= custom["x"] <= 100 and 0 <= custom["y"] <= 100
                and 1 <= custom["width"] <= 100 and 1 <= custom["height"] <= 100):
            self.set_status("比例范围：X/Y 为 0-100，宽高为 1-100", True)
            return
    if editing_idx[0] is not None and 0 <= editing_idx[0] < len(rule_list):
        enabled = bool(rule_list[editing_idx[0]].get("enabled"))
    else:
        enabled = True
    data = {"enabled": enabled,
            "name": self.rule_name_edit.text().strip() or pattern,
            "field": self.field_combo.currentData(),
            "mode": self.mode_combo.currentData(),
            "pattern": pattern,
            "preset": self.preset_var.get(),
            "custom": custom}
    if editing_idx[0] is None or editing_idx[0] >= len(rule_list):
        rule_list.append(data)
    else:
        rule_list[editing_idx[0]] = data
    self.clear_rule_form()
    self.render_rule_cards()
    self.save_rules()


def save_rules(self):
    payload = json.dumps(rule_list, ensure_ascii=False)
    ok, msg = send("set_rules", "1" if rules_on[0] else "0", payload)
    self.set_status(msg if msg else ("已保存" if ok else "保存失败"), not ok)


def refresh_rules(self):
    ok, msg = send("get_rules")
    if not ok:
        self.set_status(msg or "读取规则失败", True)
        return
    parts = msg.split("\t", 1)
    global rules_on
    rules_on[0] = parts[0].strip() == "1"
    try:
        loaded = json.loads(parts[1]) if len(parts) > 1 and parts[1].strip() else []
    except (ValueError, TypeError):
        loaded = []
        self.set_status("规则数据解析失败，已按空列表处理", True)
    global rule_list
    rule_list[:] = loaded
    self.paint_rules_switch()
    self.clear_rule_form()
    self.render_rule_cards()


# ---------- 页面四：功能设置（快捷键 + 启动行为） ----------
HK_LABELS = [
    ("panel_window", "打开窗口排列"), ("panel_layout", "打开布局管理"),
    ("center_active", "当前窗口居中"), ("apply_rule", "按自动布局复位")]


def build_hotkeys_page(self, page):
    lay = QHBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(14)
    left = mk_frame(page, "card")
    left.setFixedWidth(320)
    lay.addWidget(left)
    right = mk_frame(page, "card")
    lay.addWidget(right, 1)
    lv = QVBoxLayout(left)
    lv.setContentsMargins(14, 12, 14, 12)
    lv.setSpacing(6)
    lv.addLayout(_section("① 快捷键设置", 0))
    lv.addWidget(mk_label(
        "点击「修改」，然后按下新的组合键。\n至少按一个 Ctrl / Alt / Shift / Super，\n再按字母、数字或 F 键。",
        9, color=T["sub"], wrap=True))
    self.hk_bindings = {name: "" for name, _ in HK_LABELS}
    self.hk_values = {}
    self.hk_btns = {}
    self.capturing = [None]
    for name, label_text in HK_LABELS:
        card = mk_frame(left, "softcard")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 8, 12, 10)
        v.setSpacing(4)
        v.addWidget(mk_label(label_text, 9, color=T["sub"]))
        h = QHBoxLayout()
        val = mk_label("", 11, True, color=T["accent"])
        b = mk_btn("修改", lambda _=False, n=name: self._begin_capture(n), size=9)
        h.addWidget(val)
        h.addStretch(1)
        h.addWidget(b)
        v.addLayout(h)
        lv.addWidget(card)
        self.hk_values[name] = val
        self.hk_btns[name] = b
    lv.addLayout(_section("② 自动弹出面板", 10))
    ac = mk_frame(left, "softcard")
    ah = QHBoxLayout(ac)
    ah.setContentsMargins(12, 10, 12, 10)
    info = QVBoxLayout()
    info.setSpacing(2)
    info.addWidget(mk_label("程序启动时弹出面板", 9, color=T["sub"]))
    info.addWidget(mk_label("关闭时只驻留托盘",
                            8, color=T["sub"]))
    ah.addLayout(info, 1)
    self.auto_btn = mk_btn("已关闭", lambda: self.toggle_auto_open_panel(), size=9)
    ah.addWidget(self.auto_btn)
    lv.addWidget(ac)
    lv.addStretch(1)

    rv = QVBoxLayout(right)
    rv.setContentsMargins(16, 12, 16, 12)
    rv.addLayout(_section("③ 说明", 0))
    rv.addWidget(mk_label(
        "· 修改后立即生效，无需重启程序。\n"
        "· 配置保存在 ~/.config/lithezones/config.json。\n"
        "· 系统占用了 Super+1~9（切换工作区）和 Super+Shift+1~9（移动到工作区），请避开。\n"
        "· 若组合键已被别的程序抢先占用，本程序无法抢到，按键将不生效，请换一个组合。\n"
        "· Alt+3 只把当前焦点窗口居中浮动，其它窗口保持原位。\n"
        "· Alt+4 把当前焦点窗口按「自动布局」里命中的那条手动复位。\n"
        "· 「自动弹出面板」默认关闭：程序启动只驻留托盘；打开后下次启动会自动弹面板。\n"
        "· 无论开关如何，点托盘图标、按 Alt+1/Alt+2 都会立即打开面板。\n"
        "· 程序未运行时点启动器图标只启动托盘；托盘已有实例时点启动器图标会切到面板。\n"
        "· 恢复默认会把四个快捷键重置为 Alt+1 / Alt+2 / Alt+3 / Alt+4，不改变启动开关。",
        9, color=T["sub"], wrap=True))
    rv.addStretch(1)


def _fmt_binding(ev):
    mods = []
    if ev.modifiers() & Qt.ShiftModifier:
        mods.append("Shift")
    if ev.modifiers() & Qt.ControlModifier:
        mods.append("Ctrl")
    if ev.modifiers() & Qt.AltModifier:
        mods.append("Alt")
    if ev.modifiers() & Qt.MetaModifier:
        mods.append("Super")
    key = ev.key()
    name = ""
    if Qt.Key_0 <= key <= Qt.Key_9:
        name = chr(key)
    elif Qt.Key_A <= key <= Qt.Key_Z:
        name = chr(key).lower()
    elif Qt.Key_F1 <= key <= Qt.Key_F35:
        name = "F%d" % (key - Qt.Key_F1 + 1)
    else:
        special = {Qt.Key_Space: "space", Qt.Key_Return: "Return",
                   Qt.Key_Tab: "Tab", Qt.Key_Escape: "Escape"}
        name = special.get(key, "")
    return "+".join(mods + [name]) if mods and name else None


def _finish_capture(self, name, binding, cancel=False):
    self.capturing[0] = None
    b = self.hk_btns[name]
    b.setText("修改")
    b.setStyleSheet("background:transparent;color:%s;border:1px solid %s;" %
                    (T["sub"], T["border"]))
    if cancel:
        self.set_status("已取消修改「%s」" % dict(HK_LABELS)[name])
        return
    ok, msg = send("set_hotkey", name, binding)
    self.set_status(msg if msg else ("已修改" if ok else "修改失败"), not ok)
    if ok:
        self.hk_bindings[name] = binding
        self.hk_values[name].setText(binding)
        self.refresh_hotkeys()


def _on_capture_key(self, ev):
    name = self.capturing[0]
    if name is None:
        return
    if ev.key() == Qt.Key_Escape:
        self._finish_capture(name, None, True)
        return
    binding = _fmt_binding(ev)
    if binding is None:
        self.set_status("请按 Ctrl / Alt / Shift / Super + 字母、数字或 F 键；Esc 取消", True)
        return
    self._finish_capture(name, binding)


def _begin_capture(self, name):
    if self.capturing[0] == name:
        return
    if self.capturing[0] is not None:
        self._finish_capture(self.capturing[0], None, True)
    self.capturing[0] = name
    b = self.hk_btns[name]
    b.setText("请按键…")
    b.setStyleSheet("background:%s;color:%s;" % (T["accent"], T["on"]))
    self.set_status("请为「%s」按下新组合键，按 Esc 取消" % dict(HK_LABELS)[name])


def refresh_hotkeys(self):
    ok, msg = send("hotkeys")
    if not ok:
        self.set_status(msg or "读取快捷键失败", True)
        return
    for item in msg.split(US):
        if "=" not in item:
            continue
        name, binding = item.split("=", 1)
        if name in self.hk_bindings:
            self.hk_bindings[name] = binding
            self.hk_values[name].setText(binding)


def restore_hotkeys(self):
    for name, default in (("panel_window", "Alt+1"), ("panel_layout", "Alt+2"),
                          ("center_active", "Alt+3"), ("apply_rule", "Alt+4")):
        if self.hk_bindings.get(name) == default:
            continue
        ok, msg = send("set_hotkey", name, default)
        if not ok:
            self.set_status(msg or "恢复默认失败", True)
            return
    self.set_status("已恢复默认：Alt+1 窗口排列、Alt+2 布局管理、Alt+3 当前窗口居中、Alt+4 按规则复位")
    self.refresh_hotkeys()


def paint_auto_open_switch(self):
    on = getattr(self, "auto_open_panel", [False])[0]
    b = self.auto_btn
    b.setText("已开启" if on else "已关闭")
    b.setStyleSheet("background:%s;color:%s;" %
                    (T["accent"] if on else T["muted"], T["on"] if on else T["sub"]))


def refresh_auto_open_panel(self):
    ok, msg = send("get_auto_open_panel")
    if not ok:
        self.set_status(msg or "读取启动设置失败", True)
        return
    self.auto_open_panel = [msg.strip() == "1"]
    self.paint_auto_open_switch()


def toggle_auto_open_panel(self):
    value = "0" if self.auto_open_panel[0] else "1"
    ok, msg = send("set_auto_open_panel", value)
    self.set_status(msg if msg else ("已保存" if ok else "保存失败"), not ok)
    if ok:
        self.auto_open_panel = [value == "1"]
        self.paint_auto_open_switch()


# ---------- 页面五：主题颜色 ----------
def build_theme_page(self, page):
    lay = QHBoxLayout(page)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(14)
    left = mk_frame(page, "card")
    left.setFixedWidth(320)
    lay.addWidget(left)
    right = mk_frame(page, "card")
    lay.addWidget(right, 1)
    lv = QVBoxLayout(left)
    lv.setContentsMargins(14, 12, 14, 12)
    lv.setSpacing(6)
    lv.addLayout(_section("① 主题颜色", 0))
    lv.addWidget(mk_label("选一个喜欢的强调色，面板会立即换色。", 9, color=T["sub"], wrap=True))
    self.accent_btns = {}
    for key, (label_text, color, hover) in ACCENTS.items():
        b = mk_btn((ACCENT_MARK + " " if key == accent_name else "") + label_text,
                   lambda _=False, k=key: self.apply_accent(k), size=10)
        b.setObjectName("colorbtn")
        b.setStyleSheet("background:%s;color:%s;" % (color, T["on"]))
        lv.addWidget(b)
        self.accent_btns[key] = b
    lv.addStretch(1)
    rv = QVBoxLayout(right)
    rv.setContentsMargins(16, 12, 16, 12)
    rv.addLayout(_section("② 说明", 0))
    rv.addWidget(mk_label(
        "· 主题颜色只影响管理面板：按钮、选中卡片、高亮区块和编号。\n"
        "· 选择会立即生效并写入 ~/.config/lithezones/panel-prefs.json，下次打开自动沿用。\n"
        "· 深浅模式仍由 config.json 的 theme 控制：light / dark / auto。\n"
        "· 托盘图标和启动器图标仍使用系统图标主题，不随这里改变。",
        9, color=T["sub"], wrap=True))
    rv.addStretch(1)
    self.set_status("当前主题颜色：%s" % ACCENTS[accent_name][0])


# ---------- 轻量变量容器（规则页预设值用） ----------
class QVar:
    def __init__(self, value):
        self._v = value

    def get(self):
        return self._v

    def set(self, v):
        self._v = v


# ---------- 把页面函数绑定到主窗口类 ----------
def _bind(cls):
    methods = [
        build_window_page, render_tiles, render_win_cards, refresh_win, draw_preview,
        chosen_indices, ensure_free_rects, free_fractions, refresh_free_ui,
        set_layout, toggle, set_all, change_grid, cycle_sort,
        set_grid_enabled, toggle_list_mode, do_apply, apply_live_refresh,
        build_layout_page, refresh_list, refresh_preview, select, do_save, do_load,
        do_rename, disarm_delete, do_delete, ask_name,
        build_rules_page, paint_rules_switch, toggle_rules_switch, _paint_pick_combo,
        pick_pattern, rv_choose_preset, render_rule_cards, toggle_rule_enabled,
        delete_rule, clear_rule_form, edit_rule, save_rule_form, save_rules, refresh_rules,
        build_hotkeys_page, _finish_capture, _on_capture_key, _begin_capture,
        refresh_hotkeys, restore_hotkeys, paint_auto_open_switch,
        refresh_auto_open_panel, toggle_auto_open_panel,
        build_theme_page,
    ]
    # 主窗口类里已定义的占位方法会被同名函数覆盖，确保各页实现生效。
    for fn in methods:
        setattr(cls, fn.__name__, fn)


_bind(PanelWindow)


# ---------- 启动 ----------
def main():
    global app
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("lithezones")
    app.setApplicationDisplayName("LitheZones管理面板")
    app.setStyleSheet(build_qss(T))
    win = PanelWindow()
    win.show()
    win.raise_()
    win.activateWindow()
    threading.Thread(target=_stdin_loop, daemon=True).start()
    win._refresher.start()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()

