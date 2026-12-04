import os
import html
import uuid
import zipfile
import tempfile
import socket
import threading
from datetime import datetime

from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QTextEdit, QPushButton, QFileDialog, QDialog, QScrollArea,
    QListWidget, QListWidgetItem, QSplitter, QFrame, QComboBox
)
from PyQt5.QtCore import Qt, QEvent, QTimer, QUrl
from PyQt5.QtGui import QPixmap, QColor, QFont, QTextDocument
import qrcode
from io import BytesIO

from app.ui.theme import DESKTOP_QSS, COLORS, reduced_motion
from app.ui.dpi import px, qsize, scale_px, window_geometry, dialog_size
from app.ui.icons import (
    GlowButton, svg_icon, svg_pixmap, apply_theme, fade_widget, height_animation,
)
from app import __version__
from app import server as srv
from app.signal import signal_emitter
from app.config import save_config, load_config
from app.discovery import DeviceDiscovery
from app.pc_client import PCClient
from app.ui.device_selector import DeviceSelector
from app.ui.history_dialog import HistoryDialog
from app.ui.chat_display import ChatDisplay, IMAGE_ANCHOR_PREFIX
from app.history import HistoryStore, MAX_CHAT_PER_DEVICE
from app.utils import get_lan_ips, format_size, is_image_file


class LanChatWindow(QMainWindow):
    def __init__(self, download_folder):
        super().__init__()
        self.DOWNLOAD_FOLDER = download_folder
        self.phone_sid = None
        self.pc_client = None
        self.lan_ip = self._choose_lan_ip()
        self.current_port = srv.RUNTIME_PORT
        self._service_alive = True
        self._cancel_event = None
        self.setWindowTitle(f"局域网双向传输 v{__version__}")
        x, y, w, h = window_geometry()
        self.setGeometry(x, y, w, h)
        self.setMinimumSize(px(680), px(550))

        # ---- 数据 ----
        self.devices = {}                        # key -> device_info
        self.history_store = HistoryStore()      # 本机历史记录（重启后仍可查看）
        self.chat_history = self.history_store.chat_history()  # key -> list of dicts
        self.current_chat_key = None             # 当前选中的设备 key
        self._last_phone_key = None              # 最近收到手机消息的设备 key
        self._folder_queue = []                  # 拖拽发送：待串行发送的文件夹队列
        self._folder_queue_targets = None
        self._active_transfers = 0               # 当前后台传输线程数（串行队列用）

        # ---- 全局样式：统一视觉令牌（桌面 QSS + 当前界面缩放） ----
        self.setStyleSheet(scale_px(DESKTOP_QSS))

        central = QWidget()
        self.setCentralWidget(central)

        # ============================================================
        # 主布局：QSplitter 左右分割
        # ============================================================
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setHandleWidth(1)

        # ---- 左侧面板 ----
        self.left_panel = self._build_left_panel()
        self.splitter.addWidget(self.left_panel)

        # ---- 右侧面板 ----
        self.right_panel = self._build_right_panel()
        self.splitter.addWidget(self.right_panel)

        # 设置初始比例：左侧约 160px，其余给右侧
        self.splitter.setSizes([210, 770])
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)

        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.addWidget(self.splitter)

        # ---- 底部页脚 ----
        footer_label = QLabel(scale_px(
            f'<div style="text-align: center; color: {COLORS["subtle"]}; '
            f'font-size: 10px; padding: 1px 0;">'
            '原平沐阳网络 · 开源实验室'
            '<span style="margin: 0 4px;">|</span>'
            '更多效率工具关注公众号：<span style="font-weight: 600;">「沐阳网络干货」</span>'
            '</div>'
        ))
        footer_label.setFixedHeight(px(22))
        footer_label.setStyleSheet(
            f"background-color: {COLORS['surface']}; border-top: 1px solid {COLORS['border']};"
        )
        main_layout.addWidget(footer_label)

        # ============================================================
        # 信号连接
        # ============================================================
        self.send_text_btn.clicked.connect(self.send_text)
        self.send_file_btn.clicked.connect(self.send_file)
        self.send_folder_btn.clicked.connect(self.send_folder)
        self.history_btn.clicked.connect(self.show_history_dialog)
        # 拖拽发送：消息区穿透到主窗口统一处理；输入框拦截文件拖放（保留文字拖入）
        self.setAcceptDrops(True)
        self.chat_display.setAcceptDrops(False)
        self.chat_display.viewport().setAcceptDrops(False)
        self.text_input.viewport().installEventFilter(self)
        self.text_input.installEventFilter(self)

        signal_emitter.received_text.connect(self.add_message)
        signal_emitter.phone_connected.connect(self._update_phone_status)
        signal_emitter.received_file.connect(self.handle_received_file)
        signal_emitter.image_received.connect(self._on_image_received)
        signal_emitter.phone_sid_updated.connect(self.update_phone_sid)
        signal_emitter.phone_text_key.connect(self._on_phone_text_source)
        signal_emitter.device_connected.connect(self._on_device_connected)
        signal_emitter.device_disconnected.connect(self._on_device_disconnected)
        signal_emitter.server_status.connect(self._on_server_status)
        signal_emitter.system_message.connect(self.add_system_message)
        signal_emitter.send_progress.connect(self._on_send_progress)
        signal_emitter.pc_message.connect(self._on_pc_message)
        signal_emitter.transfer_finished.connect(self._on_transfer_finished)

        # 设备发现
        hostname = socket.gethostname()
        self.discovery = DeviceDiscovery(hostname, self.lan_ip, self.current_port)
        self.discovery.device_found.connect(self._on_pc_device_found)
        self.discovery.device_lost.connect(self._on_pc_device_lost)
        self.discovery.start()

        # 传输进度 / 取消入口常驻状态栏，不占用聊天空间
        self.cancel_btn = QPushButton("取消传输")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setFixedHeight(px(22))
        self.cancel_btn.clicked.connect(self._cancel_transfer)
        self.statusBar().addPermanentWidget(self.cancel_btn)

        # 网络变化（换 Wi-Fi、插网线）自动复检，并兜底同步服务端口
        self._net_timer = QTimer(self)
        self._net_timer.timeout.connect(self._check_network)
        self._net_timer.start(10000)
        QTimer.singleShot(1500, self._sync_server_status)

        self.update_qr_and_ip()
        self._refresh_status_label()
        self._show_placeholder()
        self.text_input.setFocus()

        # 历史内联 QSS 统一收敛到当前视觉令牌（含状态栏按钮）
        apply_theme(self)

    def _choose_lan_ip(self):
        """自动选默认路由出口 IP，启动不再弹框；需要时可在服务器信息面板手动切换。"""
        ips = get_lan_ips()
        print(f"使用局域网 IP: {ips[0]}（候选: {', '.join(ips)}）")
        return ips[0]

    # ================================================================
    # UI 构建
    # ================================================================

    def _build_left_panel(self) -> QWidget:
        """构建左侧面板（标题 + 折叠服务器信息 + 设备列表）"""
        panel = QWidget()
        panel.setObjectName("leftPanel")
        panel.setStyleSheet("""
            QWidget#leftPanel {
                background-color: #ffffff;
                border-right: 1px solid #dfe6e9;
            }
        """)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(px(8), px(10), px(8), px(10))
        layout.setSpacing(px(8))

        # ---- 顶部：品牌 + 关于按钮（线性图标，不用 emoji 作结构图标） ----
        title_row = QHBoxLayout()
        brand_icon = QLabel()
        brand_icon.setPixmap(svg_pixmap('broadcast', 20, COLORS['primary']))
        brand_icon.setFixedSize(qsize(20))
        title_label = QLabel("局域网传输")
        title_label.setStyleSheet(f"font-size: 15px; font-weight: 600; color: {COLORS['text']};")
        about_btn = QPushButton()
        about_btn.setObjectName("iconOnly")
        about_btn.setFixedSize(qsize(30))
        about_btn.setIcon(svg_icon('info', 17, COLORS['muted']))
        about_btn.setIconSize(qsize(17))
        about_btn.setToolTip("关于")
        about_btn.clicked.connect(self.show_about_dialog)
        title_row.addWidget(brand_icon)
        title_row.addSpacing(8)
        title_row.addWidget(title_label)
        title_row.addStretch()
        title_row.addWidget(about_btn)
        layout.addLayout(title_row)

        # 分隔线
        sep1 = QFrame()
        sep1.setObjectName("sep")
        sep1.setFrameShape(QFrame.HLine)
        layout.addWidget(sep1)

        # ---- 折叠服务器信息（180ms 高度过渡） ----
        self._server_info_visible = False
        self._info_anim = None
        self.server_info_toggle = GlowButton("服务器信息")
        self.server_info_toggle.setObjectName("secondary")
        self.server_info_toggle.setIcon(svg_icon('chevron_right', 14, COLORS['muted']))
        self.server_info_toggle.setIconSize(qsize(14))
        self.server_info_toggle.setStyleSheet(
            "text-align: left; padding: 6px 10px; font-size: 12px;"
        )
        self.server_info_toggle.clicked.connect(self._toggle_server_info)
        layout.addWidget(self.server_info_toggle)

        # 服务器信息内容（默认隐藏）
        self.server_info_content = QWidget()
        self.server_info_content.setVisible(False)
        info_layout = QVBoxLayout(self.server_info_content)
        info_layout.setContentsMargins(4, 4, 4, 4)
        info_layout.setSpacing(6)

        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignCenter)
        self.qr_label.setFixedHeight(px(100))
        info_layout.addWidget(self.qr_label)

        self.ip_label = QLabel()
        self.ip_label.setObjectName("ipLabel")
        self.ip_label.setAlignment(Qt.AlignCenter)
        self.ip_label.setStyleSheet("font-size: 11px; color: #636e72;")
        info_layout.addWidget(self.ip_label)

        # 多网卡时可手动切换，但默认不打扰用户
        self.ip_combo = QComboBox()
        self.ip_combo.addItems(get_lan_ips())
        self.ip_combo.setCurrentText(self.lan_ip)
        self.ip_combo.currentTextChanged.connect(self._on_ip_changed)
        info_layout.addWidget(self.ip_combo)

        self.status_label = QLabel("移动设备未连接")
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setStyleSheet("color: #d63031; font-weight: bold; font-size: 11px;")
        info_layout.addWidget(self.status_label)

        # 下载路径
        path_box = QWidget()
        path_box.setStyleSheet("background-color: #f8f9fa; border-radius: 8px; padding: 6px;")
        path_box_layout = QVBoxLayout(path_box)
        path_box_layout.setContentsMargins(6, 6, 6, 6)
        path_box_layout.setSpacing(4)

        path_title = QLabel("下载路径")
        path_title.setObjectName("sectionTitle")

        self.download_path_label = QLabel(self.DOWNLOAD_FOLDER)
        self.download_path_label.setStyleSheet("color: #636e72; font-size: 10px;")
        self.download_path_label.setWordWrap(True)

        self.change_path_btn = GlowButton("更改")
        self.change_path_btn.setObjectName("secondary")
        self.change_path_btn.setFixedHeight(px(28))
        self.change_path_btn.clicked.connect(self.change_download_path)

        path_box_layout.addWidget(path_title)
        path_box_layout.addWidget(self.download_path_label)
        path_box_layout.addWidget(self.change_path_btn)
        info_layout.addWidget(path_box)

        layout.addWidget(self.server_info_content)

        # 分隔线
        sep2 = QFrame()
        sep2.setObjectName("sep")
        sep2.setFrameShape(QFrame.HLine)
        layout.addWidget(sep2)

        # ---- 设备列表 ----
        device_header = QLabel("设备列表")
        device_header.setObjectName("sectionTitle")
        layout.addWidget(device_header)

        self.device_list = QListWidget()
        self.device_list.itemClicked.connect(self._on_device_selected)
        self.device_list.itemDoubleClicked.connect(self._on_device_double_clicked)
        layout.addWidget(self.device_list, 1)  # stretch factor 1, fills remaining space

        return panel

    def _build_right_panel(self) -> QWidget:
        """构建右侧面板（聊天标题 + 消息区 + 输入区）"""
        panel = QWidget()
        panel.setObjectName("rightPanel")
        panel.setStyleSheet("QWidget#rightPanel { background-color: #ffffff; }")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(px(12), px(10), px(12), px(10))
        layout.setSpacing(px(8))

        # ---- 聊天标题 ----
        header_row = QHBoxLayout()
        header_row.setSpacing(px(8))
        self.chat_header = QLabel("请选择一个设备开始聊天")
        self.chat_header.setObjectName("chatHeader")
        self.chat_header.setAlignment(Qt.AlignCenter)
        self.history_btn = GlowButton("历史记录")
        self.history_btn.setObjectName("secondary")
        self.history_btn.setIcon(svg_icon('history', 15, COLORS['primary']))
        self.history_btn.setIconSize(qsize(15))
        self.history_btn.setFixedHeight(px(30))
        self.history_btn.setToolTip("查看本机保存的消息与文件传输记录")
        header_row.addWidget(self.chat_header, 1)
        header_row.addWidget(self.history_btn)
        layout.addLayout(header_row)

        # 分隔线
        sep_right1 = QFrame()
        sep_right1.setObjectName("sep")
        sep_right1.setFrameShape(QFrame.HLine)
        layout.addWidget(sep_right1)

        # ---- 聊天消息显示区 ----
        self.chat_display = ChatDisplay()
        self.chat_display.setObjectName("chatDisplay")
        self.chat_display.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        layout.addWidget(self.chat_display, 1)

        # 分隔线
        sep_right2 = QFrame()
        sep_right2.setObjectName("sep")
        sep_right2.setFrameShape(QFrame.HLine)
        layout.addWidget(sep_right2)

        # ---- 输入区域：三级按钮层级（主操作 / 次要 / 强调），统一线性图标 ----
        input_container = QWidget()
        input_layout = QHBoxLayout(input_container)
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(8)

        self.text_input = QTextEdit()
        self.text_input.setMaximumHeight(px(60))
        self.text_input.setPlaceholderText("输入要发送的文字...")

        self.send_text_btn = GlowButton("发送")
        self.send_text_btn.setIcon(svg_icon('chat', 16, COLORS['on_primary']))
        self.send_text_btn.setIconSize(qsize(16))

        self.send_file_btn = GlowButton("文件")
        self.send_file_btn.setObjectName("primarySoft")
        self.send_file_btn.setIcon(svg_icon('file', 16, COLORS['primary']))
        self.send_file_btn.setIconSize(qsize(16))

        self.send_folder_btn = GlowButton("文件夹")
        self.send_folder_btn.setObjectName("accent")
        self.send_folder_btn.setIcon(svg_icon('folder', 16, COLORS['accent']))
        self.send_folder_btn.setIconSize(qsize(16))

        # 按钮尺寸
        for btn in (self.send_text_btn, self.send_file_btn, self.send_folder_btn):
            btn.setFixedHeight(px(38))

        input_layout.addWidget(self.text_input, 1)
        input_layout.addWidget(self.send_text_btn)
        input_layout.addWidget(self.send_file_btn)
        input_layout.addWidget(self.send_folder_btn)

        layout.addWidget(input_container)

        return panel

    # ================================================================
    # 折叠服务器信息
    # ================================================================

    def _toggle_server_info(self):
        """服务器信息面板展开/折叠，180ms 高度过渡（减少动效时瞬时切换）。"""
        visible = not self._server_info_visible
        self._server_info_visible = visible
        widget = self.server_info_content
        self.server_info_toggle.setIcon(
            svg_icon('chevron_down' if visible else 'chevron_right', 14, COLORS['muted'])
        )

        if self._info_anim is not None:
            self._info_anim.stop()
            self._info_anim = None

        if reduced_motion():
            widget.setVisible(visible)
            widget.setMaximumHeight(16777215 if visible else 0)
            return

        anim = height_animation(
            widget,
            0 if visible else widget.height(),
            max(widget.sizeHint().height(), 1) if visible else 0,
        )
        anim.finished.connect(self._on_info_anim_finished)
        if visible:
            widget.setVisible(True)
            widget.setMaximumHeight(0)
        self._info_anim = anim
        anim.start()

    def _on_info_anim_finished(self):
        if self._info_anim is None:
            return
        self._info_anim = None
        widget = self.server_info_content
        if self._server_info_visible:
            widget.setMaximumHeight(16777215)
        else:
            widget.setVisible(False)

    # ================================================================
    # 服务 / 网络状态（保证"随时能连上"）
    # ================================================================

    def _on_server_status(self, alive, port, message):
        if port:
            self.current_port = port
        self._service_alive = alive
        if hasattr(self, 'discovery'):
            self.discovery.set_endpoint(self.lan_ip, self.current_port)
        self.update_qr_and_ip()
        self._refresh_status_label()
        if message and not alive:
            self.add_message(message, 'system')

    def _sync_server_status(self):
        """启动竞态兜底：服务状态信号早于 UI 构造时，主动读一次实际端口。"""
        if srv.RUNTIME_PORT != self.current_port:
            self.current_port = srv.RUNTIME_PORT
            self.update_qr_and_ip()
            if hasattr(self, 'discovery'):
                self.discovery.set_endpoint(self.lan_ip, self.current_port)

    def _check_network(self):
        ips = get_lan_ips()
        if (self.ip_combo.count() != len(ips)
                or any(self.ip_combo.itemText(i) != ip for i, ip in enumerate(ips))):
            self.ip_combo.blockSignals(True)
            self.ip_combo.clear()
            self.ip_combo.addItems(ips)
            self.ip_combo.setCurrentText(self.lan_ip)
            self.ip_combo.blockSignals(False)
        if self.lan_ip not in ips:
            self._set_lan_ip(ips[0])
        self._sync_server_status()

    def _on_ip_changed(self, ip):
        if not ip or ip == self.lan_ip or not hasattr(self, 'discovery'):
            return
        self._set_lan_ip(ip)

    def _set_lan_ip(self, ip):
        self.lan_ip = ip
        self.update_qr_and_ip()
        self.discovery.set_endpoint(self.lan_ip, self.current_port)
        self.add_message(f"网络地址已切换为 {ip}", 'system')

    # ================================================================
    # 后台传输（进度 / 取消）
    # ================================================================

    def _start_transfer(self, worker):
        self._cancel_event = threading.Event()
        self._active_transfers += 1
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setVisible(True)
        self.statusBar().showMessage("准备传输…")

        def run():
            try:
                worker(self._cancel_event)
            except Exception as e:
                signal_emitter.system_message.emit(f"传输失败: {e}")
            finally:
                signal_emitter.send_progress.emit('', 0, 0)
                signal_emitter.transfer_finished.emit()

        threading.Thread(target=run, daemon=True, name='FileTransfer').start()

    def _on_send_progress(self, label, done, total):
        if not label:
            self.cancel_btn.setVisible(False)
            self._cancel_event = None
            self.statusBar().clearMessage()
            return
        if total:
            pct = min(100, done * 100 // total)
            self.statusBar().showMessage(
                f"{label}  {pct}%  ({format_size(done)}/{format_size(total)})")
        else:
            self.statusBar().showMessage(f"{label}  {done}")

    def _cancel_transfer(self):
        if self._cancel_event:
            self._cancel_event.set()
            self.cancel_btn.setEnabled(False)
            self.statusBar().showMessage("正在取消…")

    def _emit_to_phone(self, event, payload, device):
        sid = device.get('sid')
        if not sid:
            return False
        try:
            srv.socketio.emit(event, payload, to=sid)
            return True
        except Exception as e:
            signal_emitter.system_message.emit(f"发送到移动设备失败: {e}")
            return False

    # ================================================================
    # 设备列表管理
    # ================================================================

    def _add_device_to_list(self, key, device_type, display_name, **kwargs):
        if key not in self.devices:
            self.devices[key] = {'type': device_type, 'display_name': display_name, **kwargs}
        else:
            self.devices[key].update({'display_name': display_name, **kwargs})
        self._refresh_device_list()

    def _remove_device_from_list(self, key):
        if key in self.devices:
            # 如果移除的设备是当前聊天对象，清除选中状态
            if self.current_chat_key == key:
                self.current_chat_key = None
                self._show_placeholder()
            del self.devices[key]
            # 保留聊天历史：手机锁屏重连、PC 短暂离线后回来仍能看到记录
            self._refresh_device_list()

    def _refresh_device_list(self):
        self.device_list.clear()

        phone_items = [(k, v) for k, v in self.devices.items() if v['type'] == 'phone']
        pc_items = [(k, v) for k, v in self.devices.items() if v['type'] == 'pc']

        def add_section(title):
            item = QListWidgetItem(title)
            item.setFlags(Qt.NoItemFlags)
            item.setForeground(QColor(COLORS['muted']))
            font = QFont()
            font.setBold(True)
            font.setPointSize(px(9))
            item.setFont(font)
            self.device_list.addItem(item)

        if phone_items:
            add_section("移动设备")
            for key, info in phone_items:
                item = QListWidgetItem(info['display_name'])
                item.setData(Qt.UserRole, key)
                item.setData(Qt.UserRole + 1, info['type'])
                item.setForeground(QColor(COLORS['text']))
                item.setToolTip(
                    f"来源 IP: {info.get('ip') or '未知'}\n设备 ID: {key[-8:]}"
                )
                self.device_list.addItem(item)

        if pc_items:
            add_section("PC 设备")
            for key, info in pc_items:
                item = QListWidgetItem(info['display_name'])
                item.setData(Qt.UserRole, key)
                item.setData(Qt.UserRole + 1, info['type'])
                item.setForeground(QColor(COLORS['text']))
                item.setToolTip(f"来源 IP: {info.get('ip') or '未知'}")
                self.device_list.addItem(item)

    def _on_device_connected(self, key, device_type, display_name, sid='', ip=''):
        """设备上线（移动设备 key 为稳定设备 ID，sid 定向投递，ip 为浏览器来源地址）"""
        if device_type == 'pc':
            return  # PC 设备由 UDP 发现管理，避免重复
        label = f"{display_name} ({ip})" if ip else display_name
        self._add_device_to_list(key, device_type, label, sid=sid or key, ip=ip)
        self._update_phone_status()

    def _on_device_disconnected(self, key):
        """设备确认离线（宽限期结束后才触发）"""
        self._remove_device_from_list(key)
        self._update_phone_status()

    def _on_pc_device_found(self, device_info):
        """发现 PC 设备"""
        device_name = device_info.get('device_name', 'Unknown')
        ip = device_info.get('ip', '')
        display_name = f"{device_name} ({ip})"
        self._add_device_to_list(ip, 'pc', display_name,
                                 device_name=device_name, ip=ip,
                                 port=device_info.get('port', 5000))

    def _on_pc_device_lost(self, device_info):
        """PC 设备离线"""
        ip = device_info.get('ip', '')
        if ip in self.devices and self.devices[ip]['type'] == 'pc':
            if self.pc_client and hasattr(self.pc_client, 'target_ip') and self.pc_client.target_ip == ip:
                self.pc_client.disconnect()
                self.pc_client = None
            self._remove_device_from_list(ip)

    # ================================================================
    # 设备选中 & 聊天切换
    # ================================================================

    def _on_device_selected(self, item):
        """单击设备列表项 —— 切换聊天视图"""
        key = item.data(Qt.UserRole)
        if key is None:
            return  # 点击的是分组标题
        self._switch_chat(key)

    def _on_device_double_clicked(self, item):
        """双击设备列表项 —— 如果是 PC 则发起连接"""
        device_type = item.data(Qt.UserRole + 1)
        key = item.data(Qt.UserRole)
        if key is None:
            return
        if device_type != 'pc':
            return

        device_info = self.devices.get(key)
        if not device_info:
            return

        target_ip = device_info['ip']
        target_port = device_info.get('port', 5000)

        if self.pc_client and self.pc_client._connected and self.pc_client.target_ip == target_ip:
            self.add_message(f"已连接到 {device_info['device_name']} ({target_ip})", 'system')
            return

        if self.pc_client:
            self.pc_client.disconnect()
            self.pc_client = None

        self.pc_client = PCClient(target_ip, target_port, own_ip=self.lan_ip)
        self.pc_client.connected.connect(self._on_pc_connected)
        self.pc_client.disconnected.connect(self._on_pc_disconnected)
        self.pc_client.text_received.connect(self._on_pc_text_received)
        self.pc_client.file_received.connect(self._on_pc_file_received)

        self.add_message(f"正在连接到 PC {device_info['device_name']} ({target_ip})...", 'system')
        try:
            self.pc_client.connect()
        except Exception as e:
            self.add_message(f"连接 PC 失败: {e}", 'system')
            self.pc_client = None

    def _ensure_pc_connection(self, device_info):
        """确保已连接到指定 PC 设备，未连接则自动尝试连接。返回 True/False。"""
        target_ip = device_info['ip']
        target_port = device_info.get('port', 5000)

        if self.pc_client and self.pc_client._connected and self.pc_client.target_ip == target_ip:
            return True

        if self.pc_client:
            try:
                self.pc_client.disconnect()
            except Exception:
                pass
            self.pc_client = None

        # 建立新连接
        self.pc_client = PCClient(target_ip, target_port, own_ip=self.lan_ip)
        self.pc_client.connected.connect(self._on_pc_connected)
        self.pc_client.disconnected.connect(self._on_pc_disconnected)
        self.pc_client.text_received.connect(self._on_pc_text_received)
        self.pc_client.file_received.connect(self._on_pc_file_received)

        try:
            self.pc_client.connect()
            return True
        except Exception as e:
            self.add_message(f"连接 PC {device_info.get('device_name', target_ip)} 失败: {e}", 'system')
            self.pc_client = None
            return False

    def _switch_chat(self, key):
        """切换到指定设备的聊天视图（180ms 淡入过渡）"""
        self.current_chat_key = key
        device_info = self.devices.get(key)
        self.chat_header.setText(
            f"与 {device_info['display_name']} 聊天" if device_info else "聊天"
        )
        self._render_chat_history()
        fade_widget(self.chat_display)

    def _show_placeholder(self):
        """未选择设备时显示占位提示"""
        self.chat_header.setText("请选择一个设备开始聊天")
        self.chat_display.document().addResource(
            QTextDocument.ImageResource, QUrl('lft://chat'),
            svg_pixmap('chat', 48, COLORS['primary'])
        )
        self.chat_display.setHtml(scale_px(
            '<div style="text-align: center; padding: 60px 20px;">'
            f'<div style="margin-bottom: 18px;">'
            f'<img src="lft://chat" width="{px(48)}" height="{px(48)}"></div>'
            f'<div style="font-size: 15px; color: {COLORS["muted"]};">'
            '请选择一个设备开始聊天</div>'
            f'<div style="font-size: 12px; color: {COLORS["subtle"]}; margin-top: 8px;">'
            '点击左侧设备列表中的设备查看聊天</div>'
            '</div>'
        ))

    def _render_chat_history(self):
        """根据 current_chat_key 渲染聊天历史（含内联图片）"""
        if self.current_chat_key is None:
            self._show_placeholder()
            return

        # 每条渲染都换一份 QTextDocument，避免图片资源在多次切换会话后累积
        document = QTextDocument(self.chat_display)
        self.chat_display.setDocument(document)
        self.chat_display.clear_image_paths()

        history = self.chat_history.get(self.current_chat_key, [])
        html_parts = []
        for entry in history:
            html_parts.append(self._build_bubble_html(
                entry['content'], entry['source'],
                is_file=entry.get('is_file', False),
                timestamp=entry.get('timestamp', ''),
                document=document,
                image_path=entry.get('image_path', '')
            ))

        full_html = "<html><body style='margin: 0; padding: 0;'>" + "".join(html_parts) + "</body></html>"
        document.setHtml(full_html)
        self.chat_display.verticalScrollBar().setValue(
            self.chat_display.verticalScrollBar().maximum()
        )

    def _register_chat_image(self, document, path):
        """把本地图片注册为富文本资源，返回 (锚点 key, src, 宽, 高)。"""
        if not path or not document:
            return None
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            return None
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return None

        scaled = pixmap.scaled(px(260), px(200), Qt.KeepAspectRatio,
                               Qt.SmoothTransformation)
        resource_id = uuid.uuid4().hex[:8]
        anchor_key = f'{IMAGE_ANCHOR_PREFIX}{resource_id}'
        src = QUrl(f'lft://image/{resource_id}').toString()
        document.addResource(QTextDocument.ImageResource, QUrl(src), scaled)
        self.chat_display.register_image(anchor_key, path)
        self.chat_display.register_image(src, path)
        return anchor_key, src, scaled.width(), scaled.height()

    # ================================================================
    # 消息气泡
    # ================================================================

    def _build_bubble_html(self, content, source, is_file=False, timestamp="",
                           document=None, image_path=''):
        """构造单条消息的 HTML 气泡（配色取自统一视觉令牌）"""
        safe = html.escape(str(content))  # 内容一律转义，防止对端注入 HTML

        if source == 'system':
            return scale_px(
                f'<div style="text-align: center; margin: 6px 0;">'
                f'<span style="font-size: 11px; color: {COLORS["subtle"]};">{safe}</span>'
                f'</div>'
            )

        if source == 'pc':
            # 本机发出 —— 右对齐，主色实心
            text_color = COLORS['on_primary']
            bg_color = COLORS['primary']
            align = 'right'
            link_color = COLORS['on_primary']
        elif source == 'remote_pc':
            # 远程 PC —— 左对齐，浅绿
            text_color = COLORS['text']
            bg_color = COLORS['success_soft']
            align = 'left'
            link_color = COLORS['primary']
        else:
            # 手机 —— 左对齐，白底
            text_color = COLORS['text']
            bg_color = COLORS['surface']
            align = 'left'
            link_color = COLORS['primary']

        image = self._register_chat_image(document, image_path) if image_path else None
        if image:
            anchor_key, src, width, height = image
            inner = (
                f'<a href="{anchor_key}" style="text-decoration: none;">'
                f'<img src="{src}" width="{width}" height="{height}"></a>'
                f'<div style="font-size: 10px; color: {COLORS["subtle"]};">{safe}</div>'
                f'<div style="font-size: 9px; color: {COLORS["subtle"]};">长按图片可拖出复制</div>'
            )
        elif is_file:
            inner = (
                '文件 · '
                f'<a style="color: {link_color}; text-decoration: underline;" href="#">{safe}</a>'
            )
        else:
            inner = safe.replace("\n", "<br>")

        # Qt 富文本不支持 border-radius；div 对齐 + table 底色可稳定画出
        # 带内边距、宽度贴合内容的扁平气泡
        bubble = (
            f'<div align="{align}" style="margin: 6px 0 2px 0;">'
            f'<table cellpadding="8" cellspacing="0" border="0" bgcolor="{bg_color}">'
            f'<tr><td><font color="{text_color}">&nbsp;{inner}&nbsp;</font></td></tr>'
            f'</table></div>'
        )
        if timestamp:
            bubble += (
                f'<div align="{align}" style="font-size: 10px; '
                f'color: {COLORS["subtle"]}; margin-bottom: 6px;">{timestamp}</div>'
            )
        return scale_px(bubble)

    def _on_phone_text_source(self, key):
        """记录最近收到手机消息的设备 key"""
        self._last_phone_key = key

    def _find_pc_device_key(self, content):
        """从远程 PC 消息内容 [PC_Name] 中提取 PC 名，返回对应的设备 key（IP）"""
        import re
        m = re.match(r'^\[(.+?)\]\s', content)
        if not m:
            return None
        pc_name = m.group(1)
        for key, info in self.devices.items():
            if info['type'] == 'pc' and info.get('device_name') == pc_name:
                return key
        return None

    def add_message(self, content, source, is_file=False, source_key='',
                    size=None, path='', image_path=''):
        """
        添加消息到聊天历史，并同步写入本机历史记录。

        source 取值：'pc'（本机发送）、'remote_pc'（远程 PC 收到）、'phone'（手机收到）、'system'（系统消息）
        is_file=True 时以文件气泡样式渲染；image_path 存在时内联显示图片。
        """
        now_str = datetime.now().strftime("%H:%M")

        if source == 'pc':
            # 指定来源 key 时精确落到对应设备（多目标发送），否则用当前会话
            target_key = source_key if source_key in self.devices else self.current_chat_key
            if target_key:
                self._append_to_history(
                    target_key, content, source, is_file, now_str,
                    size=size, path=path, image_path=image_path)
                if self.current_chat_key == target_key:
                    self._render_chat_history()

        elif source == 'remote_pc':
            # 远程 PC 发来的消息 —— 优先用来源 IP 精确归属，避免主机名重名串台
            target_key = source_key if source_key in self.devices else self._find_pc_device_key(content)
            if target_key:
                self._append_to_history(
                    target_key, content, source, is_file, now_str,
                    size=size, path=path, image_path=image_path)
                if self.current_chat_key == target_key:
                    self._render_chat_history()
            else:
                # 找不到目标 PC 时回退到当前聊天对象
                if self.current_chat_key:
                    self._append_to_history(
                        self.current_chat_key, content, source, is_file, now_str,
                        size=size, path=path, image_path=image_path)
                    self._render_chat_history()

        elif source == 'phone':
            # 来自手机的消息 —— 用稳定设备 key 归属，重连后仍进同一会话
            target_key = source_key if source_key in self.devices else getattr(self, '_last_phone_key', None)
            if target_key and self.devices.get(target_key, {}).get('type') == 'phone':
                self._append_to_history(
                    target_key, content, source, is_file, now_str,
                    size=size, path=path, image_path=image_path)
                if self.current_chat_key == target_key:
                    self._render_chat_history()
            else:
                # 找不到来源时回退：存入所有手机（兼容旧事件流）
                for key, info in self.devices.items():
                    if info['type'] == 'phone':
                        self._append_to_history(
                            key, content, source, is_file, now_str,
                            size=size, path=path, image_path=image_path)
                if self.current_chat_key and self.devices.get(self.current_chat_key, {}).get('type') == 'phone':
                    self._render_chat_history()

        elif source == 'system':
            # 系统消息 —— 存入当前聊天对象（如果有）；否则存入所有设备
            if self.current_chat_key:
                self._append_to_history(
                    self.current_chat_key, content, source, is_file, now_str,
                    size=size, path=path, image_path=image_path)
                self._render_chat_history()
            else:
                for key in self.devices:
                    self._append_to_history(
                        key, content, source, is_file, now_str,
                        size=size, path=path, image_path=image_path)

    def _append_to_history(self, key, content, source, is_file, timestamp,
                           size=None, path='', image_path=''):
        """向指定设备的聊天历史追加一条消息，并写入本地历史记录。"""
        if key not in self.chat_history:
            self.chat_history[key] = []
        self.chat_history[key].append({
            'content': content,
            'source': source,
            'is_file': is_file,
            'timestamp': timestamp,
            'image_path': image_path,
        })
        if len(self.chat_history[key]) > MAX_CHAT_PER_DEVICE:
            del self.chat_history[key][:-MAX_CHAT_PER_DEVICE]

        self.history_store.add(
            content, source,
            device_key=key,
            device_name=self.devices.get(key, {}).get('display_name', ''),
            is_file=is_file, size=size, path=path, image_path=image_path)

    # ================================================================
    # 连接状态
    # ================================================================

    def _refresh_status_label(self):
        """服务状态 + 移动设备连接数一起显示，服务异常时一眼可见。"""
        ok_style = scale_px(f"color: {COLORS['success']}; font-weight: 600; font-size: 11px;")
        err_style = scale_px(f"color: {COLORS['danger']}; font-weight: 600; font-size: 11px;")
        if not self._service_alive:
            self.status_label.setText("服务未运行，正在自动恢复")
            self.status_label.setStyleSheet(err_style)
            return
        if self.pc_client and self.pc_client._connected:
            self.status_label.setText(f"已连接到 {self.pc_client.target_ip}")
            self.status_label.setStyleSheet(ok_style)
            return
        count = len(srv.phone_sids)
        if count > 0:
            self.status_label.setText(f"{count} 台移动设备已连接")
            self.status_label.setStyleSheet(ok_style)
        else:
            self.status_label.setText("移动设备未连接")
            self.status_label.setStyleSheet(err_style)

    def _update_phone_status(self):
        self._refresh_status_label()

    def update_connection_status(self, connected):
        self._refresh_status_label()

    def update_phone_sid(self, sid):
        self.phone_sid = sid

    def add_system_message(self, msg):
        self.add_message(msg, 'system')

    def _on_pc_connected(self):
        self._refresh_status_label()

    def _on_pc_disconnected(self):
        src = self.sender()
        if src is not None and src is not self.pc_client:
            return  # 旧连接的延迟信号，不要清掉新连接
        self.pc_client = None
        self._refresh_status_label()

    def _on_pc_text_received(self, msg, sender):
        self.add_message(msg, 'remote_pc')

    def _on_pc_message(self, content, source_ip):
        """服务端带来源 IP 的 PC 消息，精确落到对应设备的会话。"""
        self.add_message(content, 'remote_pc', source_key=source_ip)

    def _on_pc_file_received(self, file_id, filename):
        self.handle_received_file(file_id, filename, source_sid='pc')

    # ================================================================
    # 事件
    # ================================================================

    def eventFilter(self, obj, event):
        if obj is self.text_input and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Return and not (event.modifiers() & Qt.ControlModifier):
                self.send_text()
                return True
        # 输入框：文件/文件夹拖放触发发送，文字拖入仍走 QTextEdit 原生行为
        if obj is self.text_input.viewport() and event.type() in (
                QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
            if event.mimeData().hasUrls():
                if event.type() == QEvent.Drop:
                    paths = [u.toLocalFile() for u in event.mimeData().urls()
                             if u.isLocalFile()]
                    event.acceptProposedAction()
                    if paths:
                        self._send_dropped_paths(paths)
                else:
                    event.acceptProposedAction()
                return True
        return super().eventFilter(obj, event)

    # ================================================================
    # QR / IP
    # ================================================================

    def update_qr_and_ip(self):
        lan_ip = self.lan_ip
        port = self.current_port
        server_url = f"http://{lan_ip}:{port}"
        self.ip_label.setText(f"服务器地址: {server_url}")

        qr = qrcode.QRCode(version=1, box_size=4, border=2)
        qr.add_data(server_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#2d3436", back_color="white")
        buffer = BytesIO()
        img.save(buffer, format='PNG')
        pixmap = QPixmap()
        pixmap.loadFromData(buffer.getvalue())
        self.qr_label.setPixmap(pixmap.scaledToHeight(px(90), Qt.SmoothTransformation))

    # ================================================================
    # 关于对话框
    # ================================================================

    def show_about_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("关于 局域网双向传输")
        dlg_w, dlg_h = dialog_size(450, 700, width_ratio=0.5, height_ratio=0.85)
        dialog.resize(dlg_w, dlg_h)
        dialog.setMinimumSize(min(dlg_w, px(360)), min(dlg_h, px(520)))

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(px(20), px(20), px(20), px(20))
        layout.setSpacing(px(10))

        brand = QLabel()
        brand.setPixmap(svg_pixmap('broadcast', 28, COLORS['primary']))
        brand.setAlignment(Qt.AlignCenter)
        layout.addWidget(brand)

        title_label = QLabel("局域网双向传输")
        title_label.setStyleSheet("""
            color: #2d3436;
            font-size: 22px;
            font-weight: bold;
            padding: 10px;
        """)
        title_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(title_label)

        version_label = QLabel(f"版本 v{__version__}")
        version_label.setStyleSheet("""
            color: #636e72;
            font-size: 14px;
            padding: 5px;
        """)
        version_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(version_label)

        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setStyleSheet("""
            QScrollArea {
                border: none;
                background-color: transparent;
            }
            QScrollBar:vertical {
                border: none;
                background: #dfe6e9;
                width: 8px;
                border-radius: 4px;
            }
            QScrollBar::handle:vertical {
                background: #b2bec3;
                border-radius: 4px;
            }
        """)

        scroll_content = QWidget()
        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setContentsMargins(0, px(10), px(5), px(10))
        scroll_layout.setSpacing(px(12))

        line = QLabel()
        line.setFixedHeight(px(1))
        line.setStyleSheet("background-color: #dfe6e9; margin: 5px 0;")
        scroll_layout.addWidget(line)

        intro_label = QLabel("简介")
        intro_label.setStyleSheet("color: #2d3436; font-size: 15px; font-weight: bold;")
        scroll_layout.addWidget(intro_label)

        intro_text = QLabel(
            "一款简洁高效的局域网文件传输工具，"
            "支持电脑与移动设备之间的实时消息和文件互传。\n"
            "专为同一网络环境下的快速文件共享而设计。"
        )
        intro_text.setWordWrap(True)
        intro_text.setStyleSheet("color: #636e72; font-size: 13px; line-height: 1.6;")
        scroll_layout.addWidget(intro_text)

        features_label = QLabel("特性")
        features_label.setStyleSheet("color: #2d3436; font-size: 15px; font-weight: bold;")
        scroll_layout.addWidget(features_label)

        features_text = QLabel(
            "• 本地局域网传输，无需互联网\n"
            "• 支持大文件高速传输\n"
            "• 实时消息和文件互传\n"
            "• 支持多文件和文件夹传输\n"
            "• 扫码即可连接"
        )
        features_text.setWordWrap(True)
        features_text.setStyleSheet("color: #636e72; font-size: 13px; line-height: 1.8;")
        scroll_layout.addWidget(features_text)

        privacy_label = QLabel("隐私与安全")
        privacy_label.setStyleSheet("color: #2d3436; font-size: 15px; font-weight: bold;")
        scroll_layout.addWidget(privacy_label)

        privacy_text = QLabel(
            "【重要声明】\n\n"
            "✓ 本软件仅在本地局域网内传输数据\n"
            "✓ 不上传任何数据到远程服务器\n"
            "✓ 不收集、不窃取用户隐私信息\n"
            "✓ 不监控、不记录用户剪贴板内容\n"
            "✓ 聊天与传输记录仅保存在本机，可随时清空\n"
            "✓ 无后台运行、无隐蔽数据传输"
        )
        privacy_text.setWordWrap(True)
        privacy_text.setStyleSheet("""
            color: #636e72;
            font-size: 12px;
            line-height: 1.6;
            background-color: white;
            border: 1px solid #dfe6e9;
            border-radius: 8px;
            padding: 12px;
        """)
        scroll_layout.addWidget(privacy_text)

        author_label = QLabel("关于作者")
        author_label.setStyleSheet("color: #2d3436; font-size: 15px; font-weight: bold;")
        scroll_layout.addWidget(author_label)

        author_text = QLabel("由原平沐阳网络工作室开发 · www.muyangnet.cn")
        author_text.setWordWrap(True)
        author_text.setStyleSheet("color: #636e72; font-size: 13px; line-height: 1.6;")
        scroll_layout.addWidget(author_text)

        disclaimer_label = QLabel("免责声明")
        disclaimer_label.setStyleSheet("color: #2d3436; font-size: 15px; font-weight: bold;")
        scroll_layout.addWidget(disclaimer_label)

        disclaimer_text = QLabel(
            "本软件为个人免费工具，仅供个人非商业用途使用。"
            "作者不对使用本软件造成的任何直接或间接损失负责。"
            "使用本软件即表示您同意上述条款。"
        )
        disclaimer_text.setWordWrap(True)
        disclaimer_text.setStyleSheet("""
            color: #636e72;
            font-size: 12px;
            line-height: 1.6;
            background-color: #fff8e6;
            border: 1px solid #ffc107;
            border-radius: 8px;
            padding: 12px;
        """)
        scroll_layout.addWidget(disclaimer_text)

        contact_label = QLabel("联系与反馈")
        contact_label.setStyleSheet("color: #2d3436; font-size: 15px; font-weight: bold;")
        scroll_layout.addWidget(contact_label)

        contact_text = QLabel(
            "私聊接单：PC 工具定制、爬虫定制。加企业微信 \n"
            "（官网联系页 www.muyangnet.cn/contact.html?from=lantransfer 有二维码），30 分钟免费聊需求。\n"
            "公众号「沐阳网络干货」；邮箱 chenbingyi@muyangstudio.cn。"
        )
        contact_text.setWordWrap(True)
        contact_text.setStyleSheet("color: #636e72; font-size: 12px; line-height: 1.6;")
        scroll_layout.addWidget(contact_text)

        scroll_area.setWidget(scroll_content)
        layout.addWidget(scroll_area)

        close_btn = QPushButton("关闭")
        close_btn.setFixedHeight(px(40))
        close_btn.setStyleSheet("""
            QPushButton {
                background-color: #6c5ce7;
                color: white;
                border: none;
                border-radius: 8px;
                padding: 10px;
                font-size: 14px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #5a4bd1;
            }
        """)
        close_btn.clicked.connect(dialog.close)
        layout.addWidget(close_btn)

        apply_theme(dialog)
        dialog.exec_()

    def show_history_dialog(self):
        """打开历史记录窗口；双击在线设备记录可跳回对应会话。"""
        dialog = HistoryDialog(self.history_store.recent_first(), self.devices, self)
        result = dialog.exec_()
        if dialog.is_cleared():
            self.history_store.clear()
            self.chat_history.clear()
            self.current_chat_key = None
            self._show_placeholder()
            return
        key = dialog.selected_device_key()
        if result == QDialog.Accepted and key in self.devices:
            self._switch_chat(key)

    # ================================================================
    # 下载路径
    # ================================================================

    def change_download_path(self):
        new_path = QFileDialog.getExistingDirectory(
            self, "选择下载文件夹", self.DOWNLOAD_FOLDER
        )
        if new_path and new_path != self.DOWNLOAD_FOLDER:
            self.DOWNLOAD_FOLDER = new_path
            self.download_path_label.setText(self.DOWNLOAD_FOLDER)
            config = load_config()
            config['download_path'] = self.DOWNLOAD_FOLDER
            if save_config(config):
                self.add_message(f"下载路径已更改: {self.DOWNLOAD_FOLDER}", 'system')
            if not os.path.exists(self.DOWNLOAD_FOLDER):
                os.makedirs(self.DOWNLOAD_FOLDER)

    # ================================================================
    # 文件接收
    # ================================================================

    def handle_received_file(self, file_id, filename, source_sid=None):
        print(f"收到文件通知: file_id={file_id}, filename={filename}")
        is_image = is_image_file(filename)
        if source_sid == 'pc':
            source, source_key = 'remote_pc', ''
        else:
            source, source_key = 'phone', source_sid or ''

        if not is_image:
            self.add_message(f"收到文件: {filename}", source, is_file=True,
                             source_key=source_key)
        # 图片落地成功后再发 image_received，避免在聊天区留下重复的“收到文件”气泡
        import threading
        threading.Thread(
            target=self.download_and_open_file,
            args=(file_id, filename, source_key, source, is_image),
            daemon=True).start()

    def _on_image_received(self, text, source, source_key, path):
        """后台图片下载完成后，由信号切回 UI 线程渲染图片气泡。"""
        size = os.path.getsize(path) if path and os.path.isfile(path) else None
        self.add_message(text, source, is_file=True, source_key=source_key,
                         size=size, path=path, image_path=path)

    def download_and_open_file(self, file_id, filename, source_key='',
                               source='phone', is_image=False):
        try:
            import requests
            download_url = f"http://127.0.0.1:{self.current_port}/get_file/{file_id}"

            # 文件名净化：允许合法子目录（手机目录上传），但拒绝 ../ 与绝对路径
            parts = [p for p in str(filename or '').replace('\\', '/').split('/')
                     if p not in ('', '.', '..')]
            rel = os.path.join(*parts) if parts else f'file_{file_id}'
            root = os.path.abspath(self.DOWNLOAD_FOLDER)
            save_path = os.path.abspath(os.path.join(root, rel))
            try:
                inside = os.path.commonpath([root, save_path]) == root
            except ValueError:
                inside = False
            if not inside:
                raise ValueError('非法文件名，已拒绝保存')

            save_dir = os.path.dirname(save_path)
            if save_dir:
                os.makedirs(save_dir, exist_ok=True)

            # 同名文件不丢弃，自动加序号
            if os.path.exists(save_path):
                base, ext = os.path.splitext(save_path)
                i = 1
                while os.path.exists(f'{base}_{i}{ext}'):
                    i += 1
                save_path = f'{base}_{i}{ext}'

            print(f"开始下载文件: {download_url} → {save_path}")
            tmp_path = save_path + '.part'
            with requests.get(download_url, stream=True, timeout=(10, 300)) as response:
                if response.status_code != 200:
                    signal_emitter.received_text.emit(
                        f"下载失败: {filename} (HTTP {response.status_code})", 'system')
                    return
                try:
                    with open(tmp_path, 'wb') as f:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                f.write(chunk)
                    os.replace(tmp_path, save_path)  # 原子落地，中断不留半截文件
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)

            display_name = os.path.basename(save_path)
            print(f"文件下载成功: {save_path} ({os.path.getsize(save_path)} 字节)")
            if is_image:
                signal_emitter.image_received.emit(
                    f"收到图片: {display_name}", source, source_key, save_path)
            else:
                signal_emitter.received_text.emit(f"已下载: {display_name}", 'system')
        except Exception as e:
            print(f"下载文件出错: {e}")
            signal_emitter.received_text.emit(f"下载文件出错: {str(e)}", 'system')

    # ================================================================
    # 发送文本
    # ================================================================

    def _get_target_keys(self, force_dialog=False):
        """文字默认发给当前会话；发文件时允许勾选多设备，未选中会话则默认全选。"""
        current = self.current_chat_key if self.current_chat_key in self.devices else None
        if current and not force_dialog:
            return [current]
        default_keys = [current] if current else (list(self.devices.keys()) if force_dialog else [])

        dialog = DeviceSelector(self.devices, self, default_keys=default_keys)
        if dialog.exec_() != QDialog.Accepted:
            return None
        return dialog.get_selected_devices() or None

    def send_text(self):
        text = self.text_input.toPlainText().strip()

        if not text:
            return

        if not self.devices:
            self.add_message("没有已连接的设备，无法发送", 'system')
            return

        target_keys = self._get_target_keys()
        if not target_keys:
            return

        self.add_message(text, 'pc')
        self.text_input.clear()

        # 发送到选中的目标设备
        for key in target_keys:
            device = self.devices.get(key)
            if not device:
                continue

            if device['type'] == 'phone':
                try:
                    srv.socketio.emit('text_message', {'message': text},
                                      to=device.get('sid') or key)
                except Exception as e:
                    self.add_message(f"发送到移动设备失败: {e}", 'system')

            elif device['type'] == 'pc':
                if not (self.pc_client and self.pc_client._connected
                        and self.pc_client.target_ip == device.get('ip', '')):
                    if not self._ensure_pc_connection(device):
                        continue
                try:
                    self.pc_client.send_text(text)
                except Exception as e:
                    self.add_message(f"发送到 PC 失败: {e}", 'system')

    # ================================================================
    # 发送文件 / 文件夹（带设备选择器）
    # ================================================================

    def send_file(self):
        file_paths, _ = QFileDialog.getOpenFileNames(self, "选择要发送的文件（可多选）")

        if not file_paths:
            return

        if not self.devices:
            self.add_message("没有已连接的设备，无法发送文件", 'system')
            return

        target_keys = self._get_target_keys(force_dialog=True)
        if not target_keys:
            return

        self._send_file_to_targets(file_paths, target_keys)

    def send_folder(self):
        folder_path = QFileDialog.getExistingDirectory(self, "选择要发送的文件夹")

        if not folder_path:
            return

        if not self.devices:
            self.add_message("没有已连接的设备，无法发送文件夹", 'system')
            return

        target_keys = self._get_target_keys(force_dialog=True)
        if not target_keys:
            return

        self._send_folder_to_targets(folder_path, target_keys)

    # ================================================================
    # 拖拽发送（窗口任意位置拖入文件 / 文件夹）
    # ================================================================

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        paths = [u.toLocalFile() for u in event.mimeData().urls()
                 if u.isLocalFile()]
        event.acceptProposedAction()
        if paths:
            self._send_dropped_paths(paths)

    def _send_dropped_paths(self, paths):
        """拖拽发送：文件批量走文件发送，文件夹逐个排队串行压缩发送，共用一次设备选择。"""
        files = [p for p in paths if os.path.isfile(p)]
        folders = [p for p in paths if os.path.isdir(p)]
        if not files and not folders:
            return
        if not self.devices:
            self.add_message("没有已连接的设备，无法发送拖入的内容", 'system')
            return
        target_keys = self._get_target_keys(force_dialog=True)
        if not target_keys:
            return

        if files:
            self._send_file_to_targets(files, target_keys)
        if folders:
            self._folder_queue = folders
            self._folder_queue_targets = target_keys
            # 兜底触发：若文件批无后台传输（仅发手机），队列需要这里启动
            QTimer.singleShot(0, self._send_next_queued_folder)

    def _send_next_queued_folder(self):
        """仅在没有后台传输时启动下一个文件夹，避免并发覆盖进度/取消。"""
        if self._folder_queue and self._active_transfers == 0:
            folder_path = self._folder_queue.pop(0)
            self._send_folder_to_targets(folder_path, self._folder_queue_targets)

    def _on_transfer_finished(self):
        self._active_transfers = max(0, self._active_transfers - 1)
        if self._active_transfers == 0:
            self._send_next_queued_folder()

    # ================================================================
    # 实际发送逻辑
    # ================================================================

    def _send_file_to_targets(self, file_paths, target_keys):
        """手机只发链接（瞬时），PC 分片上传放后台线程，界面不再假死。"""
        devices = [self.devices.get(k) for k in target_keys]
        phone_devices = [d for d in devices if d and d['type'] == 'phone']
        pc_devices = [d for d in devices if d and d['type'] == 'pc']
        if len(pc_devices) > 1:
            self.add_message("提示：当前版本一次仅向首个 PC 目标发送", 'system')

        # 连接握手留在 UI 线程（短），实际上传在后台
        pc_client = None
        if pc_devices:
            if not (self.pc_client and self.pc_client._connected
                    and self.pc_client.target_ip == pc_devices[0].get('ip', '')):
                if not self._ensure_pc_connection(pc_devices[0]):
                    pc_devices = []
            if pc_devices:
                pc_client = self.pc_client

        self.add_message(f"正在发送 {len(file_paths)} 个文件...", 'pc')
        jobs = []
        for file_path in file_paths:
            filename = os.path.basename(file_path)
            file_size = os.path.getsize(file_path) if os.path.isfile(file_path) else None
            file_id = str(uuid.uuid4())[:8]
            srv.temp_downloads[file_id] = (filename, file_path)
            download_url = f"http://{self.lan_ip}:{self.current_port}/download/{file_id}"
            for device in phone_devices:
                if self._emit_to_phone('file_download',
                                       {'url': download_url, 'filename': filename},
                                       device):
                    self.add_message(
                        f"已发送: {filename}", 'pc', is_file=True,
                        size=file_size, path=file_path)
            if pc_client:
                self.add_message(
                    f"已发送: {filename}", 'pc', is_file=True,
                    source_key=pc_devices[0].get('ip', ''),
                    size=file_size, path=file_path)
                jobs.append((file_path, pc_client, filename))

        if jobs:
            self._start_transfer(lambda cancel: self._run_pc_uploads(jobs, cancel))

    def _run_pc_uploads(self, jobs, cancel_event):
        total = len(jobs)
        for idx, (file_path, client, filename) in enumerate(jobs, 1):
            if cancel_event.is_set():
                signal_emitter.system_message.emit("传输已取消")
                return
            label = f"发往 {client.target_ip} ({idx}/{total}) {filename}"

            def progress(done, all_bytes, _label=label):
                signal_emitter.send_progress.emit(_label, done, all_bytes)

            try:
                client.send_file(file_path, progress_cb=progress,
                                 cancel_event=cancel_event)
                signal_emitter.system_message.emit(f"✅ 已发送到 PC: {filename}")
            except Exception as e:
                signal_emitter.system_message.emit(f"发送文件到 PC 失败 {filename}: {e}")

    def _send_folder_to_targets(self, folder_path, target_keys):
        """压缩与发送都在后台线程，压缩进度通过状态栏反馈。"""
        folder_name = os.path.basename(folder_path)
        devices = [self.devices.get(k) for k in target_keys]
        phone_devices = [d for d in devices if d and d['type'] == 'phone']
        pc_devices = [d for d in devices if d and d['type'] == 'pc']

        pc_client = None
        if pc_devices:
            if not (self.pc_client and self.pc_client._connected
                    and self.pc_client.target_ip == pc_devices[0].get('ip', '')):
                if not self._ensure_pc_connection(pc_devices[0]):
                    pc_devices = []
            if pc_devices:
                pc_client = self.pc_client

        self.add_message(f"正在准备文件夹: {folder_name}（后台压缩）...", 'pc')

        def worker(cancel_event):
            zip_path = None
            try:
                temp_dir = tempfile.gettempdir()
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                zip_filename = f"{folder_name}_{timestamp}.zip"
                zip_path = os.path.join(temp_dir, zip_filename)

                file_count = 0
                with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                    for root, dirs, files in os.walk(folder_path):
                        if cancel_event.is_set():
                            raise RuntimeError("传输已取消")
                        for name in files:
                            fp = os.path.join(root, name)
                            zipf.write(fp, os.path.relpath(fp, folder_path))
                            file_count += 1
                            if file_count % 20 == 0:
                                signal_emitter.send_progress.emit(
                                    f"正在压缩 {folder_name}", file_count, 0)
                if cancel_event.is_set():
                    raise RuntimeError("传输已取消")

                srv._temp_zip_files.add(zip_path)
                zip_size = os.path.getsize(zip_path)
                signal_emitter.system_message.emit(
                    f"📦 压缩完成: {file_count} 个文件, {format_size(zip_size)}")

                file_id = str(uuid.uuid4())[:8]
                srv.temp_downloads[file_id] = (zip_filename, zip_path)
                download_url = f"http://{self.lan_ip}:{self.current_port}/download/{file_id}"
                for device in phone_devices:
                    self._emit_to_phone('file_download',
                                        {'url': download_url, 'filename': zip_filename},
                                        device)

                if pc_client:
                    def progress(done, all_bytes):
                        signal_emitter.send_progress.emit(
                            f"发往 {pc_client.target_ip}: {zip_filename}", done, all_bytes)

                    pc_client.send_file(zip_path, progress_cb=progress,
                                        cancel_event=cancel_event)
                    signal_emitter.system_message.emit(
                        f"✅ 文件夹已发送到 PC: {pc_client.target_ip}")
            except Exception as e:
                if zip_path and os.path.exists(zip_path) and '已取消' in str(e):
                    try:
                        os.remove(zip_path)
                    except OSError:
                        pass
                signal_emitter.system_message.emit(f"发送文件夹失败: {e}")

        self._start_transfer(worker)

    # ================================================================
    # 关闭
    # ================================================================

    def closeEvent(self, event):
        if self._cancel_event:
            self._cancel_event.set()
        self._net_timer.stop()
        if self.discovery:
            self.discovery.stop()
        if self.pc_client:
            self.pc_client.disconnect()
            self.pc_client = None
        srv.cleanup_temp_files()
        event.accept()  # 正常退出，让 atexit 完成分片目录清理
