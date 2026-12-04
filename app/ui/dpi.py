"""桌面端高分屏 / Windows 显示缩放自适应工具。

设计原则：
- Qt5 高 DPI 属性必须在 QApplication 创建前设置；
- Qt 已经按系统缩放把逻辑像素映射到物理像素，因此这里只做“舒适度”微调，
  不叠加系统缩放比例，避免字号过大；
- 所有写死的 px / QSize / 固定尺寸统一走 px() / qsize() / scale_px()；
- LFT_UI_SCALE 环境变量可手动覆盖（例如 1.2）。
"""

import os
import re

from PyQt5.QtCore import Qt, QSize
from PyQt5.QtWidgets import QApplication

_UI_SCALE = 1.0
_PX_RE = re.compile(r'(?<![\w.])(\d+)px')


def enable_high_dpi():
    """必须在 QApplication(...) 之前调用。"""
    os.environ.setdefault('QT_ENABLE_HIGHDPI_SCALING', '1')
    if hasattr(Qt, 'AA_EnableHighDpiScaling'):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    if hasattr(Qt, 'AA_UseHighDpiPixmaps'):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)


def _env_scale():
    raw = os.environ.get('LFT_UI_SCALE', '').strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return min(2.0, max(0.8, value))


def init_ui_scale(app=None):
    """根据逻辑桌面宽度决定一个温和的额外放大系数。"""
    global _UI_SCALE
    override = _env_scale()
    if override is not None:
        _UI_SCALE = override
        return _UI_SCALE

    app = app or QApplication.instance()
    screen = app.primaryScreen() if app else None
    avail = screen.availableGeometry() if screen else None
    logical_width = avail.width() if avail and avail.width() > 0 else 1920
    if logical_width >= 1600:
        _UI_SCALE = 1.12
    elif logical_width >= 1300:
        _UI_SCALE = 1.06
    else:
        _UI_SCALE = 1.0
    return _UI_SCALE


def ui_scale():
    return _UI_SCALE


def px(value):
    """把设计基线像素转换为当前界面像素。"""
    return max(1, int(round(float(value) * _UI_SCALE)))


def qsize(width, height=None):
    return QSize(px(width), px(height if height is not None else width))


def scale_px(text):
    """缩放一段 QSS / 富文本里的 px 数值；幂等由调用方保证。"""
    if not text or _UI_SCALE == 1.0:
        return text
    return _PX_RE.sub(lambda m: '%dpx' % px(int(m.group(1))), text)


def _available_geometry():
    app = QApplication.instance()
    screen = app.primaryScreen() if app else None
    return screen.availableGeometry() if screen else None


def window_geometry(fallback_w=820, fallback_h=650):
    """返回居中的 (x, y, w, h)，按可用屏幕比例而不是固定像素。"""
    avail = _available_geometry()
    if avail is None or avail.width() <= 0 or avail.height() <= 0:
        return 100, 100, px(fallback_w), px(fallback_h)

    w = max(px(720), int(avail.width() * 0.82))
    h = max(px(560), int(avail.height() * 0.88))
    w = min(w, avail.width())
    h = min(h, avail.height())
    x = avail.x() + (avail.width() - w) // 2
    y = avail.y() + (avail.height() - h) // 2
    return x, y, w, h


def dialog_size(fallback_w, fallback_h, width_ratio=0.5, height_ratio=0.85):
    """对话框尺寸：不超过设计上限，也不超过屏幕可用区域。"""
    avail = _available_geometry()
    if avail is None or avail.width() <= 0 or avail.height() <= 0:
        return px(fallback_w), px(fallback_h)
    return (
        min(px(fallback_w), int(avail.width() * width_ratio)),
        min(px(fallback_h), int(avail.height() * height_ratio)),
    )
