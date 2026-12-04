"""聊天消息区控件：内联图片显示，并支持长按拖拽复制图片文件。"""

import os

from PyQt5.QtCore import QMimeData, QPoint, Qt, QTimer, QUrl
from PyQt5.QtGui import QDrag, QPixmap, QTextFormat
from PyQt5.QtWidgets import QApplication, QTextEdit

from app.ui.dpi import px

LONG_PRESS_MS = 420
IMAGE_ANCHOR_PREFIX = 'lft-image:'


class ChatDisplay(QTextEdit):
    """只读消息区；图片以资源形式内联，长按后可拖到桌面/文件夹复制。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)

        self._image_paths = {}          # 资源 key -> 本地图片绝对路径
        self._press_pos = None
        self._press_key = None
        self._drag_ready = False        # 长按已完成，等待移动即开始拖拽
        self._dragging = False

        self._press_timer = QTimer(self)
        self._press_timer.setSingleShot(True)
        self._press_timer.timeout.connect(self._on_long_press)

    def clear_image_paths(self):
        self._image_paths.clear()

    def register_image(self, key, path):
        """登记内联图片对应的本地文件，供拖拽复制使用。"""
        if path:
            self._image_paths[key] = os.path.abspath(path)

    def image_count(self):
        return len(self._image_paths)

    def image_key_at(self, pos):
        """返回鼠标位置命中的图片资源 key，未命中返回 None。"""
        try:
            anchor = self.anchorAt(pos)
            if anchor and anchor.startswith(IMAGE_ANCHOR_PREFIX):
                return anchor

            char_format = self.cursorForPosition(pos).charFormat()
            if char_format.objectType() == QTextFormat.ImageObject:
                # PyQt5 不支持用 QTextCharFormat 构造 QTextImageFormat，
                # 直接读 QTextFormat.ImageName 属性即可拿到 <img src>。
                name = char_format.property(QTextFormat.ImageName)
                if name and name in self._image_paths:
                    return name
        except Exception:
            # 鼠标命中检测不能让主界面崩溃，异常时按“非图片”处理
            return None
        return None

    def drag_mime_for(self, key):
        """构造可直接用于 QDrag 的 mimeData（也便于离屏验证）。"""
        path = self._image_paths.get(key)
        if not path or not os.path.isfile(path):
            return None

        # 只提供本地文件 URL：Windows 资源管理器会据此生成 CF_HDROP，
        # 拖到桌面/文件夹时才是真正的“复制文件”。
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path)])
        return mime

    def _drag_pixmap(self, key):
        path = self._image_paths.get(key)
        if not path or not os.path.isfile(path):
            return None
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return None
        width = min(px(96), pixmap.width())
        return pixmap.scaledToWidth(width, Qt.SmoothTransformation)

    def _cancel_press(self):
        self._press_timer.stop()
        self._press_pos = None
        self._press_key = None
        self._drag_ready = False
        if not self._dragging:
            self.viewport().unsetCursor()

    def _on_long_press(self):
        """长按完成：标记可拖拽，等真正的鼠标移动再启动 QDrag。"""
        if not self._press_key or self._dragging:
            return
        self._drag_ready = True
        self.viewport().setCursor(Qt.ClosedHandCursor)

    def _start_drag(self):
        """必须在鼠标移动事件里启动，原生拖拽才会正常接管。"""
        key = self._press_key
        self._drag_ready = False
        if not key or self._dragging:
            self._cancel_press()
            return

        mime = self.drag_mime_for(key)
        if mime is None:
            self._cancel_press()
            return

        drag = QDrag(self.viewport())
        drag.setMimeData(mime)
        pixmap = self._drag_pixmap(key)
        if pixmap is not None:
            drag.setPixmap(pixmap)
            drag.setHotSpot(QPoint(pixmap.width() // 2, pixmap.height() // 2))

        self._dragging = True
        drag.exec_(Qt.CopyAction)
        self._dragging = False
        self._cancel_press()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and not self._dragging:
            key = self.image_key_at(event.pos())
            if key:
                self._press_pos = QPoint(event.pos())
                self._press_key = key
                self._press_timer.start(LONG_PRESS_MS)
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging:
            return

        if self._drag_ready and (event.buttons() & Qt.LeftButton):
            # 长按已完成，移动超过一点距离就正式开始拖拽
            if (self._press_pos is None
                    or (event.pos() - self._press_pos).manhattanLength()
                    > QApplication.startDragDistance() // 2):
                self._start_drag()
                return

        if self._press_timer.isActive() and self._press_pos is not None:
            # 长按计时未到就明显移动 —— 视为滚动，不触发拖拽
            if ((event.pos() - self._press_pos).manhattanLength()
                    > QApplication.startDragDistance()):
                self._cancel_press()
        elif not self._press_key:
            cursor_shape = (
                Qt.OpenHandCursor if self.image_key_at(event.pos()) else Qt.ArrowCursor)
            self.viewport().setCursor(cursor_shape)

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if (self._press_timer.isActive() or self._press_key or self._drag_ready):
            self._cancel_press()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        if not self._dragging:
            self.viewport().unsetCursor()
        super().leaveEvent(event)
