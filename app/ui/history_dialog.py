"""桌面端历史记录查看窗口：展示本机保存的消息与文件传输记录。"""

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from app.ui.theme import COLORS
from app.ui.dpi import px, qsize, dialog_size
from app.ui.icons import GlowButton, apply_theme, fade_widget, svg_icon, svg_pixmap
from app.utils import format_size

TYPE_LABELS = (
    ('all', '全部类型'),
    ('text', '文字'),
    ('file', '文件'),
    ('image', '图片'),
    ('system', '系统'),
)
DIRECTION_LABELS = (
    ('all', '全部方向'),
    ('sent', '发送'),
    ('received', '接收'),
    ('system', '系统'),
)


class HistoryDialog(QDialog):
    """历史记录对话框。

    :param records: HistoryStore.recent_first() 的记录列表
    :param devices: 当前设备字典，用于双击在线设备时跳回聊天
    """

    def __init__(self, records, devices, parent=None):
        super().__init__(parent)
        self.setWindowTitle("历史记录")
        dlg_w, dlg_h = dialog_size(860, 620, width_ratio=0.7, height_ratio=0.85)
        self.resize(dlg_w, dlg_h)
        self.setMinimumSize(min(dlg_w, px(560)), min(dlg_h, px(420)))

        self._records = list(records or [])
        self._devices = devices or {}
        self._rows = []
        self._jump_key = ''
        self._cleared = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(px(18), px(16), px(18), px(16))
        layout.setSpacing(px(10))

        title_row = QHBoxLayout()
        title_row.setSpacing(px(8))
        icon_label = QLabel()
        icon_label.setPixmap(svg_pixmap('history', 20, COLORS['primary']))
        icon_label.setFixedSize(qsize(20))
        title = QLabel("历史记录")
        title.setStyleSheet(
            f"color: {COLORS['text']}; font-size: 16px; font-weight: 600;")
        hint = QLabel("仅保存在本机，不上传")
        hint.setStyleSheet(f"color: {COLORS['subtle']}; font-size: 11px;")
        title_row.addWidget(icon_label)
        title_row.addWidget(title)
        title_row.addSpacing(6)
        title_row.addWidget(hint)
        title_row.addStretch()
        layout.addLayout(title_row)

        filters = QHBoxLayout()
        filters.setSpacing(px(8))
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索设备、内容或文件路径…")
        self.search_input.setFixedHeight(px(32))
        self.search_input.textChanged.connect(self._populate)

        self.type_combo = QComboBox()
        self.type_combo.setFixedHeight(px(32))
        for value, label in TYPE_LABELS:
            self.type_combo.addItem(label, value)
        self.type_combo.currentIndexChanged.connect(self._populate)

        self.direction_combo = QComboBox()
        self.direction_combo.setFixedHeight(px(32))
        for value, label in DIRECTION_LABELS:
            self.direction_combo.addItem(label, value)
        self.direction_combo.currentIndexChanged.connect(self._populate)

        filters.addWidget(self.search_input, 1)
        filters.addWidget(self.type_combo)
        filters.addWidget(self.direction_combo)
        layout.addLayout(filters)

        self.table = QTableWidget()
        self.table.setColumnCount(6)
        self.table.setHorizontalHeaderLabels(
            ["时间", "类型", "方向", "设备", "内容", "备注"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.verticalHeader().setVisible(False)
        self.table.doubleClicked.connect(self._on_row_double_clicked)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.setSpacing(px(8))
        self.count_label = QLabel()
        self.count_label.setStyleSheet(f"color: {COLORS['muted']}; font-size: 11px;")
        footer.addWidget(self.count_label)
        footer.addStretch()

        self.clear_btn = GlowButton("清空记录")
        self.clear_btn.setObjectName("secondary")
        self.clear_btn.setIcon(svg_icon('close', 14, COLORS['danger']))
        self.clear_btn.setIconSize(qsize(14))
        self.clear_btn.clicked.connect(self._on_clear)

        self.close_btn = GlowButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        for btn in (self.clear_btn, self.close_btn):
            btn.setFixedHeight(px(32))
        footer.addWidget(self.clear_btn)
        footer.addWidget(self.close_btn)
        layout.addLayout(footer)

        self._populate()
        apply_theme(self)
        QTimer.singleShot(0, lambda: fade_widget(self.table))

    def _populate(self, *args):
        keyword = self.search_input.text().strip().lower()
        type_filter = self.type_combo.currentData() or 'all'
        direction_filter = self.direction_combo.currentData() or 'all'

        visible = []
        for record in self._records:
            if type_filter != 'all' and record.get('type') != type_filter:
                continue
            if direction_filter != 'all' and record.get('direction') != direction_filter:
                continue
            if keyword:
                haystack = ' '.join(str(record.get(k) or '') for k in
                                    ('device_name', 'content', 'path', 'device_key'))
                if keyword not in haystack.lower():
                    continue
            visible.append(record)

        self.table.setRowCount(0)
        self._rows = []
        for record in visible:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self._rows.append(record)

            date_text = record.get('date', '')
            time_text = record.get('time', '')
            when = f"{date_text} {time_text}".strip()
            kind = {
                'text': '文字', 'file': '文件', 'image': '图片', 'system': '系统'
            }.get(record.get('type'), '文字')
            direction = {
                'sent': '发送', 'received': '接收', 'system': '系统'
            }.get(record.get('direction'), '系统')
            device = record.get('device_name') or record.get('device_key') or '本机'
            content = record.get('content', '')
            note = format_size(record['size']) if record.get('size') else ''
            path = record.get('path', '')
            if path:
                note = f"{note} · {path}" if note else path

            values = (when, kind, direction, device, content, note)
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if col in (0, 1, 2):
                    item.setTextAlignment(Qt.AlignCenter)
                if col == 4 or col == 5:
                    item.setToolTip(str(value))
                    if path and col == 5:
                        item.setToolTip(f"大小: {note}\n路径: {path}")
                self.table.setItem(row, col, item)

        total = len(self._records)
        self.count_label.setText(
            f"显示 {len(visible)} / {total} 条记录 · 双击在线设备可跳转会话")

    def _on_row_double_clicked(self, index):
        if index.row() >= len(self._rows):
            return
        key = self._rows[index.row()].get('device_key', '')
        if key in self._devices:
            self._jump_key = key
            self.accept()
        else:
            self._jump_key = ''
            self.count_label.setText(
                f"设备「{self._rows[index.row()].get('device_name') or key}」当前不在线，仅查看记录")

    def _on_clear(self):
        reply = QMessageBox.question(
            self, "清空历史记录",
            "确定清空本机保存的全部历史记录吗？此操作不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        self._records = []
        self._cleared = True
        self._populate()

    def selected_device_key(self):
        return self._jump_key

    def is_cleared(self):
        return self._cleared
