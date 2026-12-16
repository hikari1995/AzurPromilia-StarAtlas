"""Native PyQt6 desktop controller for the shared map database, GPS navigator and visual overlay."""
from __future__ import annotations

import ctypes
from functools import partial
import os
from queue import Empty, SimpleQueue

from PyQt6.QtCore import QEvent, QPointF, QRectF, QSignalBlocker, Qt, QTimer, QUrl
from PyQt6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QStackedWidget,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import app_meta as meta, diagnostics, update_checker
from .database import FILTER_GROUPS, RAW_APBM_DIR
from .feature_modules import is_enabled
from .hotkeys import DEFAULT_HOTKEYS, KEYS as KEY_CODES, normalize_hotkey, skip_with_toast
from .profiles import MODULE_DEFAULTS
from .vision_engine import DesktopGameWindowCapture

# Retained public tuple of the 10 baseline filter switches for bidirectional sync suites.
CORE = (
    ("overlay_bigmap_enabled", "大地图点位实时投影"),
    ("overlay_minimap_gps_enabled", "小地图领航箭头"),
    ("minimap_lane_enabled", "星图航道"),
    ("star_compass_enabled", "星弧罗盘"),
    ("special_kibo_radar_enabled", "特殊奇波方向提示"),
    ("auto_verify_kibo_puzzle", "奇波解谜 / 挑战自动核销"),
    ("auto_verify_chest_wumi", "宝箱 / 乌咪停步核销"),
    ("auto_verify_astraxiom", "星律路过自动核销"),
    ("hide_done", "隐藏已完成点位"),
    ("show_routes", "内置扫图参考线"),
)

KEYS = (
    ("M", "开关大地图自动跟图"),
    ("F6", "大地图画自建路线"),
    ("F8", "大地图鼠标点选 / 筛选"),
    ("F9", "打开网页独立星图"),
    ("R", "回到第 1 站重跑本线"),
    ("N", "新开一条空白自建路线"),
    ("Tab", "切换已保存的自建路线"),
)

TABS = ("领航", "图层", "核销", "画面", "按键", "档案与窗口", "关于")
SIDEBAR_WIDTH = 168
PANEL_INSET = 16
PANEL_WIDTH = 472
DEFAULT_WIDTH = 1000
DEFAULT_HEIGHT = 660
MIN_WIDTH = 920
MIN_HEIGHT = 600
STARTUP_NOTES_DELAY_MS = 450

BG_DARK = QColor("#0E1A22")
MINT = QColor("#4AF2C2")
GOLD = QColor("#E5B85C")


def label(text, role=None):
    item = QLabel(text)
    if role:
        item.setObjectName(role)
    return item


def box(parent=None, horizontal=False, margins=(0, 0, 0, 0), spacing=0):
    layout = QHBoxLayout(parent) if horizontal else QVBoxLayout(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return layout


def button(text, callback, role=None):
    item = QPushButton(text)
    if role:
        item.setObjectName(role)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.clicked.connect(lambda checked=False: callback())
    return item


def rule(vertical=False):
    item = QFrame()
    item.setObjectName("rule")
    if vertical:
        item.setFixedWidth(1)
    else:
        item.setFixedHeight(1)
    return item


def combo(name):
    widget = QComboBox()
    widget.setAccessibleName(name)
    widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    widget.setMinimumContentsLength(4)
    widget.setFixedHeight(28)
    return widget


class HotkeyButton(QPushButton):
    """Capture one key chord and release it on Escape or loss of focus."""

    def __init__(self, hub, field):
        super().__init__()
        self.hub, self.field = hub, field
        self.setObjectName("record")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(156, 29)
        self.clicked.connect(self._record)
        self.restore()

    def restore(self):
        self.setChecked(False)
        self.setText(getattr(self.hub.db, self.field))

    def _record(self, checked):
        self.setFocus()
        self.setText("请按组合键…" if checked else getattr(self.hub.db, self.field))
        self.hub.key_hint.setText("按 Esc 取消录制，F6、F8、F9 和地图操作键保留")

    def focusOutEvent(self, event):
        self.restore()
        super().focusOutEvent(event)

    def event(self, event):
        if event.type() != QEvent.Type.KeyPress or not self.isChecked():
            return super().event(event)
        key = event.key()
        if event.isAutoRepeat() or key in (
            Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_AltGr, Qt.Key.Key_Meta
        ):
            return True
        if key == Qt.Key.Key_Escape:
            self.restore()
            return True
        mods = event.modifiers()
        keys = [
            name
            for flag, name in (
                (Qt.KeyboardModifier.ControlModifier, "Ctrl"),
                (Qt.KeyboardModifier.AltModifier, "Alt"),
                (Qt.KeyboardModifier.ShiftModifier, "Shift"),
            )
            if mods & flag
        ]
        name = next((k for k, code in KEY_CODES.items() if code == event.nativeVirtualKey()), None)
        keys.append(name or QKeySequence(key).toString(QKeySequence.SequenceFormat.PortableText))
        try:
            if mods & (Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.KeypadModifier):
                raise ValueError("请使用主键盘和 Ctrl、Alt、Shift 修饰键")
            value = normalize_hotkey("+".join(keys))
            self.hub.db.update_filters(**{self.field: value})
            self.hub.key_hint.setText(f"{value} 已生效，切回游戏即可使用")
        except (ValueError, OSError) as error:
            self.hub.key_hint.setText(str(error))
        self.restore()
        self.hub.refresh()
        return True


class Switch(QCheckBox):
    def __init__(self, name, large=False):
        super().__init__()
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(44 if large else 36, 24 if large else 20)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        w, h = self.width(), self.height()
        if w <= 4 or h <= 8:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = GOLD if self.hasFocus() else (MINT if self.isChecked() else QColor("#364954"))
        p.setPen(QPen(border, 1))
        p.setBrush(MINT if self.isChecked() else QColor("#24343D"))
        p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), (h - 2) / 2, (h - 2) / 2)
        p.setBrush(QColor("#F4FFFC") if self.isChecked() else QColor("#9AABB6"))
        p.setPen(Qt.PenStyle.NoPen)
        d = h - 6
        p.drawEllipse(QRectF(w - d - 3 if self.isChecked() else 3, 3, d, d))


class LayerTile(QPushButton):
    """Borderless clickable layer tile replacing boxed mini-switch rows."""

    def __init__(self, title: str, icon_pixmap: QPixmap):
        super().__init__()
        self.setObjectName("layer_tile")
        self.setCheckable(True)
        self.setAccessibleName(title)
        self.setToolTip(f"点击开启或隐藏「{title}」点位图层")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(30)

        self._full_icon = icon_pixmap
        row = box(self, horizontal=True, margins=(8, 0, 8, 0), spacing=6)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(18, 18)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self.icon_label)

        self.title_label = label(title, "tile_title")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self.title_label)
        row.addStretch()

        self.count_label = label("0 / 0", "quiet")
        self.count_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self.count_label)

        self.toggled.connect(self._sync_visual)
        self._sync_visual(False)

    def _sync_visual(self, checked: bool):
        if not self._full_icon.isNull():
            if checked:
                self.icon_label.setPixmap(self._full_icon)
            else:
                dim = QPixmap(self._full_icon.size())
                dim.setDevicePixelRatio(self._full_icon.devicePixelRatio())
                dim.fill(Qt.GlobalColor.transparent)
                p = QPainter(dim)
                p.setOpacity(0.42)
                p.drawPixmap(0, 0, self._full_icon)
                p.end()
                self.icon_label.setPixmap(dim)
        self.title_label.setStyleSheet("color: #EAF2F4; font-weight: 600;" if checked else "color: #8FA3AD;")


class DiagnosticCheck(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor("#09221B"), 1.7))
            mid = self.height() // 2
            p.drawLine(3, mid, 6, mid + 3)
            p.drawLine(6, mid + 3, 12, mid - 3)


class TitleBar(QWidget):
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            handle = self.window().windowHandle()
            if handle is not None and handle.startSystemMove():
                self.drag = None
                return
            self.drag = event.globalPosition().toPoint() - self.window().frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and getattr(self, "drag", None) is not None:
            self.window().move(event.globalPosition().toPoint() - self.drag)

    def mouseReleaseEvent(self, event):
        self.drag = None


STYLE = """
QWidget {
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
    font-size: 13px;
    color: #EAF2F4;
}
QLabel { background: transparent; }
QLabel#brand { font-size: 14px; font-weight: bold; color: #EAF2F4; }
QLabel#title { font-size: 17px; font-weight: bold; color: #EAF2F4; }
QLabel#section { font-size: 12px; font-weight: bold; color: #8FA3AD; }
QLabel#row_name { font-size: 13px; color: #EAF2F4; }
QLabel#quiet { color: #8FA3AD; font-size: 12px; }
QLabel#gold { color: #E5B85C; font-size: 12px; }
QLabel#badge {
    background: transparent;
    color: #4AF2C2;
    font-size: 13px;
    font-weight: bold;
    padding: 0px;
}
QLabel#badge[bound="false"] { color: #8FA3AD; font-weight: normal; }
QLabel#signal {
    background: transparent;
    color: #8FA3AD;
    font-size: 12px;
    padding: 0px;
}
QLabel#route_now {
    color: #EAF2F4;
    font-size: 13px;
    font-weight: bold;
}
QFrame#rule { background: #24343D; }
QFrame#sidebar {
    background: rgba(14, 26, 34, 244);
    border-right: 1px solid #24343D;
}
QFrame#status_bar {
    background: rgba(14, 26, 34, 215);
    border-bottom: 1px solid #24343D;
}
QFrame#update_banner {
    background: rgba(58, 46, 26, 232);
    border-bottom: 1px solid #B89452;
}
QLabel#banner_title {
    color: #F6D58E;
    font-size: 12px;
    font-weight: bold;
}
QLabel#banner_summary {
    color: #E5D7B8;
    font-size: 12px;
}
QPushButton#ver_pill {
    background: rgba(23, 38, 47, 180);
    border: 1px solid #24343D;
    border-radius: 5px;
    color: #8FA3AD;
    font-size: 11px;
    padding: 2px 7px;
    text-align: left;
}
QPushButton#ver_pill:hover {
    background: #1F323E;
    color: #4AF2C2;
    border-color: rgba(74, 242, 194, 95);
}
QPushButton#banner_cta {
    background: #E5B85C;
    color: #1C1406;
    border: 0;
    border-radius: 5px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: bold;
}
QPushButton#banner_cta:hover {
    background: #F4CC78;
}
QPushButton#banner_close {
    background: transparent;
    border: 0;
    color: #C8B58A;
    font-size: 14px;
    padding: 0px 4px;
}
QPushButton#banner_close:hover {
    color: #FFF3D6;
}
QWidget#flat_row {
    background: transparent;
    border-radius: 6px;
}
QWidget#flat_row:hover {
    background: rgba(255, 255, 255, 9);
}
QWidget#picker_row {
    background: rgba(23, 38, 47, 195);
    border-radius: 6px;
}
QSlider { background: transparent; }
QSlider::groove:horizontal { height: 4px; background: #24343D; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #4AF2C2; border-radius: 2px; }
QSlider::handle:horizontal { width: 12px; margin: -4px 0; border-radius: 6px; background: #EAF2F4; }
QSlider::handle:horizontal:focus { background: #E5B85C; }
QLabel#cap {
    background: #17262F;
    border: 1px solid #24343D;
    border-bottom: 2px solid #2F4450;
    border-radius: 5px;
    padding: 1px 7px;
    font-size: 12px;
    font-family: "Segoe UI", sans-serif;
    color: #EAF2F4;
}
QPushButton, QComboBox {
    color: #EAF2F4;
    background: #17262F;
    border: 1px solid #24343D;
    border-radius: 6px;
    padding: 3px 9px;
}
QPushButton:hover, QComboBox:hover {
    background: #1F323E;
    border-color: #385560;
}
QPushButton:focus, QComboBox:focus { border-color: #E5B85C; }
QPushButton:disabled, QComboBox:disabled {
    color: #5E737D;
    background: rgba(23, 38, 47, 110);
    border-color: rgba(36, 52, 61, 120);
}
QPushButton#ghost_link {
    background: transparent;
    border: 0;
    color: #4AF2C2;
    padding: 2px 6px;
    font-size: 12px;
}
QPushButton#ghost_link:hover {
    background: rgba(74, 242, 194, 28);
}
QPushButton#danger_btn {
    background: transparent;
    border: 1px solid rgba(242, 119, 122, 85);
    color: #F2777A;
}
QPushButton#danger_btn:hover {
    background: rgba(242, 119, 122, 30);
    border-color: #F2777A;
}
QPushButton#danger_btn:disabled {
    color: #5E737D;
    border-color: rgba(36, 52, 61, 120);
    background: transparent;
}
QPushButton#record {
    font-family: "Segoe UI", "Microsoft YaHei UI";
    font-weight: bold;
    color: #4AF2C2;
}
QPushButton#record:checked {
    background: rgba(74, 242, 194, 42);
    color: #EAF2F4;
    border-color: #4AF2C2;
}
QPushButton#daily {
    background: rgba(229, 184, 92, 36);
    color: #E5B85C;
    border: 1px solid rgba(229, 184, 92, 105);
    font-weight: bold;
    text-align: left;
    padding: 4px 12px;
}
QPushButton#daily:hover {
    background: rgba(229, 184, 92, 58);
    border-color: #E5B85C;
}
QPushButton#segment {
    padding: 2px 8px;
    font-size: 12px;
    background: #17262F;
    border: 1px solid #24343D;
    color: #8FA3AD;
}
QPushButton#segment:hover {
    background: #1F323E;
    color: #EAF2F4;
}
QPushButton#segment:checked {
    color: #4AF2C2;
    background: rgba(74, 242, 194, 38);
    border-color: rgba(74, 242, 194, 120);
    font-weight: bold;
}
QPushButton#area {
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 12px;
    background: #17262F;
    border: 1px solid transparent;
    color: #8FA3AD;
}
QPushButton#area:hover { color: #EAF2F4; background: #1F323E; }
QPushButton#area:checked {
    background: rgba(74, 242, 194, 38);
    color: #4AF2C2;
    font-weight: bold;
}
QPushButton#layer_tile {
    background: transparent;
    border: 0;
    border-radius: 6px;
    padding: 0px;
    text-align: left;
}
QPushButton#layer_tile:hover {
    background: rgba(255, 255, 255, 11);
}
QPushButton#layer_tile:checked {
    background: rgba(74, 242, 194, 36);
}
QPushButton#layer_tile:checked:hover {
    background: rgba(74, 242, 194, 52);
}
QPushButton#nav {
    text-align: left;
    background: transparent;
    border: 0;
    border-left: 3px solid transparent;
    border-radius: 5px;
    padding: 6px 12px;
    color: #8FA3AD;
    font-size: 14px;
}
QPushButton#nav:hover {
    background: rgba(255, 255, 255, 10);
    color: #EAF2F4;
}
QPushButton#nav:checked {
    background: rgba(74, 242, 194, 30);
    border-left: 3px solid #4AF2C2;
    color: #EAF2F4;
    font-weight: bold;
}
QPushButton#primary {
    background: #4AF2C2;
    color: #08221B;
    border: 0;
    border-radius: 6px;
    padding: 9px 10px;
    font-weight: bold;
}
QPushButton#primary:hover { background: #74F7D1; }
QPushButton#workshop {
    background: transparent;
    color: #E5B85C;
    border: 0;
    padding: 5px 8px;
    font-size: 12px;
    font-weight: bold;
}
QPushButton#workshop:hover {
    background: rgba(229, 184, 92, 26);
}
QPushButton#update, QPushButton#release {
    font-size: 12px;
    padding: 2px 9px;
    border-radius: 6px;
}
QPushButton#release {
    background: #3D3222;
    border: 1px solid #B89452;
    color: #F2CC7B;
    font-weight: bold;
}
QPushButton#release:hover {
    background: #4F402A;
    border-color: #E5B85C;
}
QPushButton#chrome {
    background: transparent;
    border: 0;
    font: 16px "Segoe UI";
    color: #8FA3AD;
    padding: 2px;
}
QPushButton#chrome:hover { background: #1F323E; color: #EAF2F4; }
QPushButton#pin {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 5px;
    font-size: 12px;
    color: #8FA3AD;
    padding: 2px 8px;
}
QPushButton#pin:hover { background: #17262F; color: #EAF2F4; }
QPushButton#pin:checked {
    background: rgba(74, 242, 194, 36);
    color: #4AF2C2;
    font-weight: bold;
}
QCheckBox[diagnostic="true"] { color: #8FA3AD; spacing: 6px; font-size: 12px; }
QCheckBox[diagnostic="true"]::indicator {
    width: 13px;
    height: 13px;
    border: 1px solid #38505C;
    background: #17262F;
    border-radius: 3px;
}
QCheckBox[diagnostic="true"]::indicator:checked {
    background: #4AF2C2;
    border-color: #4AF2C2;
}
QCheckBox[diagnostic="true"]::indicator:focus { border-color: #E5B85C; }
QLineEdit {
    background: #17262F;
    border: 1px solid #24343D;
    border-radius: 5px;
    padding: 4px 8px;
}
QInputDialog, QMessageBox, QDialog#release_dialog { background: #0E1A22; }
QTextEdit#notes_body {
    background: #13212A;
    color: #C8DCE2;
    border: 1px solid #24343D;
    border-radius: 8px;
    padding: 12px 14px;
    font-size: 13px;
    selection-background-color: #264F46;
}
QTextEdit#notes_body QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 6px 2px 6px 0;
    border: none;
}
QTextEdit#notes_body QScrollBar::handle:vertical {
    background: rgba(143, 163, 173, 85);
    border-radius: 3px;
    min-height: 28px;
}
QTextEdit#notes_body QScrollBar::handle:vertical:hover {
    background: rgba(74, 242, 194, 175);
}
QTextEdit#notes_body QScrollBar::add-line:vertical,
QTextEdit#notes_body QScrollBar::sub-line:vertical,
QTextEdit#notes_body QScrollBar::add-page:vertical,
QTextEdit#notes_body QScrollBar::sub-page:vertical {
    height: 0px;
    background: none;
    border: none;
}
QLabel#dialog_title { font-size: 17px; font-weight: bold; color: #EAF2F4; }
QLabel#dialog_title_gold { font-size: 17px; font-weight: bold; color: #E5B85C; }
QPushButton#dialog_primary {
    background: #4AF2C2;
    color: #08221B;
    border: 0;
    border-radius: 6px;
    padding: 6px 18px;
    font-weight: bold;
}
QPushButton#dialog_primary:hover { background: #74F7D1; }
QPushButton#dialog_secondary {
    color: #EAF2F4;
    background: #17262F;
    border: 1px solid #24343D;
    border-radius: 6px;
    padding: 6px 16px;
}
QPushButton#dialog_secondary:hover { background: #1F323E; }
QComboBox QAbstractItemView, QMenu {
    background: #17262F;
    color: #EAF2F4;
    border: 1px solid #24343D;
    selection-background-color: #234941;
}
"""


class ReleaseNotesDialog(QDialog):
    """Plain-text release notes and update announcement dialog matching the hub theme."""

    def __init__(self, parent, *, window_title, heading, subtitle, body,
                 mode="history", on_download=None, on_dismiss=None):
        super().__init__(parent)
        self.mode = mode
        self._on_download = on_download
        self._on_dismiss = on_dismiss
        self._dismiss_handled = False
        self.setObjectName("release_dialog")
        self.setWindowTitle(window_title)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)
        self.setModal(False)
        self.setStyleSheet(STYLE)
        self.resize(590, 555)
        self.setMinimumSize(480, 360)

        root = box(self, margins=(22, 18, 22, 18), spacing=10)
        self.title_label = label(heading, "dialog_title_gold" if mode == "update_available" else "dialog_title")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        root.addWidget(self.title_label)

        self.subtitle_label = label(subtitle, "quiet")
        self.subtitle_label.setTextFormat(Qt.TextFormat.PlainText)
        self.subtitle_label.setWordWrap(True)
        if not subtitle:
            self.subtitle_label.hide()
        root.addWidget(self.subtitle_label)

        root.addSpacing(2)
        root.addWidget(rule())
        root.addSpacing(2)

        self.content_edit = QTextEdit()
        self.content_edit.setObjectName("notes_body")
        self.content_edit.setReadOnly(True)
        self.content_edit.setAcceptRichText(False)
        self.content_edit.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content_edit.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self._set_formatted_body(body)
        root.addWidget(self.content_edit, 1)

        actions = box(horizontal=True, spacing=8)
        actions.addStretch()
        self.download_btn = None
        if mode == "update_available":
            self.close_btn = button("稍后再说", self.reject, "dialog_secondary")
            self.download_btn = button("前往下载", self._handle_download, "dialog_primary")
            actions.addWidget(self.close_btn)
            actions.addWidget(self.download_btn)
            self.download_btn.setDefault(True)
        else:
            self.close_btn = button("知道了", self.accept, "dialog_primary")
            actions.addWidget(self.close_btn)
            self.close_btn.setDefault(True)
        root.addLayout(actions)

    def _set_formatted_body(self, text: str):
        doc = self.content_edit.document()
        doc.clear()
        doc.setDocumentMargin(4)
        cursor = self.content_edit.textCursor()

        header_fmt = QTextCharFormat()
        header_fmt.setForeground(QColor("#7EF5D2"))
        header_font = QFont(self.content_edit.font())
        header_font.setPixelSize(14)
        header_font.setWeight(QFont.Weight.DemiBold)
        header_fmt.setFont(header_font)

        bullet_fmt = QTextCharFormat()
        bullet_fmt.setForeground(QColor("#4AF2C2"))
        bullet_fmt.setFontWeight(QFont.Weight.Bold)

        lead_fmt = QTextCharFormat()
        lead_fmt.setForeground(QColor("#EAF2F4"))
        lead_fmt.setFontWeight(QFont.Weight.DemiBold)

        body_fmt = QTextCharFormat()
        body_fmt.setForeground(QColor("#B8CED6"))

        lines = text.splitlines()
        first_block = True
        pending_gap = False
        for raw in lines:
            line = raw.strip()
            if not line:
                pending_gap = True
                continue
            if not first_block:
                cursor.insertBlock()
            bfmt = QTextBlockFormat()
            bfmt.setLineHeight(138, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            bfmt.setRightMargin(8)
            if line.startswith("• "):
                bfmt.setTopMargin(6 if pending_gap else 0)
                bfmt.setBottomMargin(12)
                bfmt.setLeftMargin(14)
                bfmt.setTextIndent(-14)
                cursor.setBlockFormat(bfmt)
                cursor.insertText("• ", bullet_fmt)
                rest = line[2:]
                if "：" in rest:
                    head, detail = rest.split("：", 1)
                    cursor.insertText(head + "：", lead_fmt)
                    cursor.insertText(detail, body_fmt)
                else:
                    cursor.insertText(rest, body_fmt)
            elif line.startswith(("v", "V")) and ("（" in line or "·" in line):
                bfmt.setTopMargin(14 if (not first_block or pending_gap) else 0)
                bfmt.setBottomMargin(9)
                cursor.setBlockFormat(bfmt)
                cursor.insertText(line, header_fmt)
            else:
                bfmt.setTopMargin(6 if pending_gap else 0)
                bfmt.setBottomMargin(10)
                cursor.setBlockFormat(bfmt)
                cursor.insertText(line, body_fmt)
            first_block = False
            pending_gap = False

        cursor.movePosition(QTextCursor.MoveOperation.Start)
        self.content_edit.setTextCursor(cursor)

    def _handle_download(self):
        if self._on_download is not None:
            self._on_download()
        self.accept()

    def _notify_dismiss(self):
        if not self._dismiss_handled:
            self._dismiss_handled = True
            if self._on_dismiss is not None:
                self._on_dismiss()

    def done(self, result):
        self._notify_dismiss()
        super().done(result)

    def closeEvent(self, event):
        self._notify_dismiss()
        super().closeEvent(event)


class ControlHubWindow(QWidget):
    def __init__(self, db, engine, gps, *, web_port=18765, gpu_info=None, tray_enabled=True,
                 show_startup_notes=None, compat_ui=False, on_restore_normal_ui=None):
        # Use Qt.WindowType.Dialog (wtype=3) on a parentless QWidget so Qt 6's
        # qwindows.dll calcPosition (which checks w->type() == Qt::Window == 1)
        # skips Direct3DCreate9 / d3d9on12 probing on Intel Xe iGPUs while keeping
        # identical frameless translucent appearance, taskbar entry and minimize support.
        if compat_ui:
            flags = (
                Qt.WindowType.Dialog
                | Qt.WindowType.WindowMinimizeButtonHint
                | Qt.WindowType.WindowCloseButtonHint
                | Qt.WindowType.WindowSystemMenuHint
            )
        else:
            flags = (
                Qt.WindowType.Dialog
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowMinimizeButtonHint
                | Qt.WindowType.WindowSystemMenuHint
            )
        super().__init__(None, flags)
        self.db, self.engine, self.gps = db, engine, gps
        self.compat_ui = bool(compat_ui)
        self.web_url = QUrl(f"http://127.0.0.1:{web_port}/")
        self.workshop_url = QUrl(f"http://127.0.0.1:{web_port}/?tab=workshop")
        self.gpu_info = gpu_info or (lambda: {})
        if self.compat_ui:
            self.setAutoFillBackground(True)
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle(meta.APP_NAME)
        lumi = QPixmap(str(meta.STATIC_DIR / "assets" / "lumi_icon.png"))
        self.setWindowIcon(QIcon(lumi))
        self.resize(DEFAULT_WIDTH, DEFAULT_HEIGHT)
        self.setMinimumSize(MIN_WIDTH, MIN_HEIGHT)
        self.setStyleSheet(STYLE)
        self.background = QPixmap(str(meta.STATIC_DIR / "assets" / "sifria_bg.jpg"))

        self.switches, self.groups, self.counts = {}, {}, {}
        self.stats_area_id = None
        self.nav = []
        self.last_version = self.last_gps = -1
        self._displayed_revision = db.profile_revision
        self._opacity_drag_revision = None
        self._opacity_save = QTimer(self, singleShot=True, interval=250)
        self._opacity_save.timeout.connect(self._flush_opacity)
        QApplication.instance().aboutToQuit.connect(self._flush_opacity)

        self.update_results = SimpleQueue()
        self.update_busy = self.update_manual = False
        self.download_url = ""
        self.available_version = ""
        self.available_changelog = ""
        self.release_dialog = None
        self.startup_check = QTimer(self, singleShot=True, interval=update_checker.STARTUP_DELAY_MS)
        self.startup_check.setTimerType(Qt.TimerType.PreciseTimer)
        self.startup_check.timeout.connect(partial(self.check_update, automatic=True))
        self.startup_notes_timer = QTimer(self, singleShot=True, interval=STARTUP_NOTES_DELAY_MS)
        self.startup_notes_timer.timeout.connect(self._show_startup_release_notes)

        root = box(self, margins=(1, 1, 1, 1))

        # 1. Window Chrome Bar (30px)
        bar = TitleBar()
        bar.setFixedHeight(30)
        top = box(bar, True, (14, 0, 6, 0), 8)
        top.addStretch()
        self.pin_btn = button("置顶", self.toggle_pin, "pin")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setToolTip("保持领航台窗口置顶（配合无边框窗口可随时在游戏上方操作）")
        self.pin_btn.setFixedHeight(22)
        top.addWidget(self.pin_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        if not self.compat_ui:
            for glyph, name, action in (("−", "最小化", self.showMinimized), ("×", "关闭", self.close)):
                control = button(glyph, action, "chrome")
                control.setAccessibleName(name)
                control.setToolTip(name)
                control.setFixedSize(40, 28)
                top.addWidget(control)
        root.addWidget(bar)
        root.addWidget(rule())

        # 2. Body: Left Scene Sidebar (168px) + Right Workspace
        body = box(horizontal=True)
        root.addLayout(body, 1)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(SIDEBAR_WIDTH)
        self.sidebar = sidebar
        side = box(sidebar, margins=(12, 16, 12, 12), spacing=3)

        brand = box(horizontal=True, spacing=8)
        icon = QLabel()
        icon.setFixedSize(34, 34)
        pixels = round(34 * max(2, self.devicePixelRatioF()))
        brand_pixmap = lumi.scaled(
            pixels, pixels, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        brand_pixmap.setDevicePixelRatio(pixels / 34)
        icon.setPixmap(brand_pixmap)
        brand.addWidget(icon)
        brand_lbl = label(meta.APP_NAME, "brand")
        brand_lbl.setWordWrap(True)
        brand.addWidget(brand_lbl, 1)
        side.addLayout(brand)
        self.sidebar_ver_btn = button(f"{meta.APP_VERSION} · 更新日志", self.show_release_notes, "ver_pill")
        self.sidebar_ver_btn.setToolTip("点击查看离线版本更新记录")
        self.sidebar_ver_btn.setFixedHeight(22)
        side.addWidget(self.sidebar_ver_btn)
        side.addSpacing(8)

        self.pages = QStackedWidget()
        for idx, name in enumerate(TABS):
            nav_btn = button(name, partial(self.select_tab, idx), "nav")
            nav_btn.setAccessibleName(name)
            nav_btn.setCheckable(True)
            nav_btn.setFixedHeight(34)
            self.nav.append(nav_btn)
            side.addWidget(nav_btn)
            if idx == 3:
                side.addSpacing(12)

        side.addStretch()
        open_atlas = button("打开独立星图", lambda: QDesktopServices.openUrl(self.web_url), "primary")
        open_atlas.setToolTip("在浏览器打开高清大地图，支持自由缩放、单选预设分段和精细画 GPS 路线（F9）")
        side.addWidget(open_atlas)
        open_workshop = button("路线创意工坊 ↗", lambda: QDesktopServices.openUrl(self.workshop_url), "workshop")
        open_workshop.setToolTip("直达在线路线创意工坊，浏览热门社区扫图路线或上传分享自己的手绘路线")
        side.addWidget(open_workshop)
        body.addWidget(sidebar)

        main = box()
        body.addLayout(main, 1)

        # 3. Persistent Global Status Bar (46px) — accessible from every tab
        status_frame = QFrame()
        status_frame.setObjectName("status_bar")
        status_frame.setFixedHeight(46)
        status_outer = box(status_frame, horizontal=True, margins=(PANEL_INSET, 0, 0, 0))
        status_pane = QWidget()
        status_pane.setFixedWidth(PANEL_WIDTH)
        status_row = box(status_pane, horizontal=True, spacing=8)
        self.badge = label("", "badge")
        self.heading = label("", "signal")
        self.signal = self.heading  # Unified compact status readout
        status_row.addWidget(self.badge)
        status_row.addWidget(self.heading, 1)
        self.update_chip = button("发现新版", self.open_update, "release")
        self.update_chip.setFixedHeight(24)
        self.update_chip.hide()
        status_row.addWidget(self.update_chip)
        status_row.addWidget(label("悬浮层", "quiet"))
        status_row.addWidget(self.make_switch("overlay_enabled", "一键暂停或恢复大地图与小地图悬浮层", True))
        status_outer.addWidget(status_pane)
        status_outer.addStretch()
        main.addWidget(status_frame)

        # 3b. High-Visibility New Version Banner (expands automatically when an update is found)
        self.update_banner = QFrame()
        self.update_banner.setObjectName("update_banner")
        self.update_banner.setFixedHeight(30)
        banner_outer = box(self.update_banner, horizontal=True, margins=(PANEL_INSET, 0, 12, 0), spacing=8)
        self.banner_title = label("", "banner_title")
        self.banner_summary = label("", "banner_summary")
        self.banner_cta = button("查看更新与下载 →", self.open_update, "banner_cta")
        self.banner_cta.setFixedHeight(22)
        self.banner_dismiss_btn = button("×", self.update_banner.hide, "banner_close")
        self.banner_dismiss_btn.setToolTip("暂时收起横幅（右上角发现新版按钮仍保留）")
        self.banner_dismiss_btn.setFixedSize(22, 22)
        banner_outer.addWidget(self.banner_title)
        banner_outer.addWidget(self.banner_summary, 1)
        banner_outer.addWidget(self.banner_cta)
        banner_outer.addWidget(self.banner_dismiss_btn)
        self.update_banner.hide()
        main.addWidget(self.update_banner)

        main.addWidget(self.pages, 1)
        main.addWidget(rule())

        foot = box(horizontal=True, margins=(14, 0, 14, 0))
        foot.addWidget(label(f"作者：{meta.AUTHOR_NAME}  ·  免费开源严禁倒卖", "gold"))
        foot.addStretch()
        foot.addWidget(label(meta.DATA_SOURCE_SUMMARY, "quiet"))
        footer = QWidget()
        footer.setFixedHeight(28)
        footer.setLayout(foot)
        main.addWidget(footer)

        for build in (
            self.navigation_page,
            self.layer_page,
            self.verify_page,
            self.display_page,
            self.hotkey_page,
            self.profile_page,
            self.about_page,
        ):
            self.pages.addWidget(build())

        self.select_tab(0)
        self.refresh()
        self.timer = QTimer(self, interval=250)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        if update_checker.automatic_check_enabled(db):
            self.startup_check.start()
        if self._should_schedule_startup_notes(show_startup_notes):
            self.startup_notes_timer.start()

        self.tray = None
        self._tray_shown = False
        self._on_restore_normal_ui = on_restore_normal_ui
        if tray_enabled:
            try:
                if QSystemTrayIcon.isSystemTrayAvailable():
                    self.tray = QSystemTrayIcon(self.windowIcon(), self)
                    self.tray.setToolTip(meta.APP_NAME)
                    self.tray_menu = QMenu(self)
                    self.tray_update_action = self.tray_menu.addAction("★ 发现新版本", self._open_update_from_tray)
                    self.tray_update_action.setVisible(False)
                    self.tray_update_sep = self.tray_menu.addSeparator()
                    self.tray_update_sep.setVisible(False)
                    self.tray_menu.addAction("显示主控台", self.restore)
                    self.tray_menu.addAction("打开独立星图", lambda: QDesktopServices.openUrl(self.web_url))
                    self.tray_menu.addAction("路线创意工坊", lambda: QDesktopServices.openUrl(self.workshop_url))
                    self.tray_menu.addSeparator()
                    self.tray_menu.addAction("导出诊断日志", self.export_logs)
                    self.tray_menu.addAction("打开日志目录", self.open_logs)
                    if self.compat_ui and self._on_restore_normal_ui is not None:
                        self.tray_menu.addSeparator()
                        self.tray_menu.addAction("恢复默认界面渲染（下次生效）", self._restore_normal_ui_mode)
                    self.tray_menu.addSeparator()
                    self.tray_menu.addAction("退出领航台", QApplication.instance().quit)
                    self.tray.setContextMenu(self.tray_menu)
                    self.tray.activated.connect(
                        lambda reason: self.restore()
                        if reason == QSystemTrayIcon.ActivationReason.Trigger
                        else None
                    )
            except Exception:
                self.tray = None

    def showEvent(self, event):
        super().showEvent(event)
        if self.tray is not None and not self._tray_shown:
            self._tray_shown = True
            try:
                self.tray.show()
            except Exception:
                self.tray = None

    def _restore_normal_ui_mode(self):
        if self._on_restore_normal_ui is not None:
            self._on_restore_normal_ui()
            QMessageBox.information(self, meta.APP_NAME, "已重置界面兼容标记，下次重启领航台时将恢复默认界面渲染。")

    @property
    def hotkeys(self):
        return getattr(self, "_launcher_filter", None)

    @hotkeys.setter
    def hotkeys(self, launcher_filter):
        self._launcher_filter = launcher_filter
        ctypes.windll.user32.UnregisterHotKey(None, 0xA103)

    def closeEvent(self, event):
        self._flush_opacity()
        if self.tray is not None:
            self.hide()
            event.ignore()
        else:
            self.startup_check.stop()
            self.startup_notes_timer.stop()
            if self.release_dialog is not None:
                self.release_dialog.close()
            event.accept()

    def restore(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _open_update_from_tray(self):
        self.restore()
        self.open_update()

    def toggle_pin(self):
        pinned = self.pin_btn.isChecked()
        self.pin_btn.setText("已置顶" if pinned else "置顶")
        hwnd = int(self.winId())
        insert_after = -1 if pinned else -2
        ctypes.windll.user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def paintEvent(self, event):
        if self.width() <= 2 or self.height() <= 2:
            return
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = None
        if self.compat_ui:
            p.fillRect(self.rect(), BG_DARK)
        else:
            path = QPainterPath()
            path.addRoundedRect(r, 12, 12)
            p.setClipPath(path)
            p.fillRect(r, BG_DARK)

        scene = QRectF(self.pages.rect())
        scene.moveTopLeft(QPointF(self.pages.mapTo(self, self.pages.rect().topLeft())))
        art_left = scene.left() + PANEL_INSET + PANEL_WIDTH
        if (
            not self.background.isNull()
            and self.background.width() > 0
            and self.background.height() > 0
            and scene.width() > 0
            and scene.height() > 0
        ):
            aspect = self.background.width() / self.background.height()
            art_height = max(scene.height(), (scene.right() - art_left) / 0.50 / aspect)
            art_width = art_height * aspect
            if art_width > 1 and art_height > 1:
                dest = QRectF(
                    art_left - 0.42 * art_width,
                    scene.center().y() - art_height / 2,
                    art_width,
                    art_height,
                )
                p.save()
                p.setClipRect(scene, Qt.ClipOperation.IntersectClip)
                p.drawPixmap(dest, self.background, QRectF(self.background.rect()))
                edge = QLinearGradient(0, scene.top(), 0, scene.bottom())
                for pos, opacity in ((0.0, 95), (0.08, 0), (0.92, 0), (1.0, 110)):
                    edge.setColorAt(pos, QColor(14, 26, 34, opacity))
                p.fillRect(scene, edge)
                p.restore()
        if scene.width() > 0 and scene.height() > 0:
            grad = QLinearGradient(scene.left(), 0, art_left + 44, 0)
            for x, alpha in ((0.0, 254), (0.78, 248), (0.90, 212), (0.96, 88), (1.0, 0)):
                grad.setColorAt(x, QColor(14, 26, 34, alpha))
            p.fillRect(scene, grad)

        p.setPen(QPen(QColor("#24343D"), 1))
        if path is not None:
            p.drawPath(path)
        else:
            p.drawRect(r)

    def select_tab(self, index):
        self.pages.setCurrentIndex(index)
        for i, nav_btn in enumerate(self.nav):
            nav_btn.setChecked(i == index)

    def panel(self, spacing=6):
        page = QWidget()
        layout = box(page, True, (PANEL_INSET, 12, 0, 10))
        pane = QWidget()
        pane.setFixedWidth(PANEL_WIDTH)
        layout.addWidget(pane)
        layout.addStretch()
        return page, box(pane, spacing=spacing)

    @staticmethod
    def page_header(title_text: str, subtitle_text: str = "", right_widgets=()):
        row = box(horizontal=True, spacing=8)
        row.addWidget(label(title_text, "title"))
        if subtitle_text:
            row.addWidget(label(subtitle_text, "quiet"), 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch()
        for w in right_widgets:
            row.addWidget(w)
        return row

    def switch_row(self, key: str, title_text: str, subtitle_text: str = "", extra_widgets=()):
        wrap = QWidget()
        wrap.setObjectName("flat_row")
        wrap.setFixedHeight(28)
        row = box(wrap, horizontal=True, margins=(6, 0, 6, 0), spacing=8)
        name_lbl = label(title_text, "row_name")
        row.addWidget(name_lbl)
        if subtitle_text:
            sub_lbl = label(subtitle_text, "quiet")
            row.addWidget(sub_lbl)
        row.addStretch()
        for w in extra_widgets:
            row.addWidget(w)
        sw = self.make_switch(key, title_text)
        if subtitle_text:
            sw.setToolTip(f"{title_text}：{subtitle_text}")
        row.addWidget(sw)
        return wrap

    # =========================================================================
    # Tab 0: 领航 (Default Home — Preset Routes + Active Route + Follow Mode)
    # =========================================================================
    def navigation_page(self):
        page, col = self.panel(spacing=5)

        self.preset_area = combo("选择领航区域")
        self.preset_area.setFixedWidth(136)
        col.addLayout(self.page_header("领航", "选一条路线，跟着小地图箭头出发", (self.preset_area,)))

        self.preset_pages = QStackedWidget()
        self.preset_buttons = {}
        for aid, routes in self.db.routes_by_area.items():
            if not routes:
                continue
            self.preset_area.addItem(self.db.areas[aid].name, aid)
            panel = QWidget()
            group = box(panel, spacing=4)
            ordered = sorted(
                enumerate(routes), key=lambda entry: not entry[1]["id"].startswith("daily_chest_")
            )
            for index, route in ordered:
                strokes = route["strokes"]
                title = route["name"].split("（")[0].split("·")[-1].strip()
                daily = route["id"].startswith("daily_chest_")
                if len(strokes) > 1:
                    group.addWidget(label(title, "section"))
                grid = QGridLayout()
                grid.setContentsMargins(0, 0, 0, 0)
                grid.setSpacing(5)
                for i, stroke in enumerate(strokes):
                    text = str(stroke["label"] or i + 1)
                    if daily:
                        text = f"每日宝箱候选  ·  {len(stroke['points_native'])} 站（04:00 随机刷新）     出发 →"
                    elif len(strokes) == 1:
                        text = title
                    elif len(strokes) <= 3:
                        text = f"{text} 号线"
                    key = (aid, index, i)
                    btn = button(text, partial(self.activate_preset, key), "daily" if daily else "segment")
                    btn.setToolTip(f"{route['name']} · {stroke['label']}")
                    btn.setAccessibleName(btn.toolTip())
                    btn.setFixedHeight(32 if daily else 27)
                    self.preset_buttons[key] = btn
                    grid.addWidget(btn, i // 8, i % 8)
                group.addLayout(grid)
            group.addStretch()
            self.preset_pages.addWidget(panel)
        self.preset_area.currentIndexChanged[int].connect(self.preset_pages.setCurrentIndex)
        col.addWidget(self.preset_pages, 1)

        # Active route & Self-built routes unified control block
        now_head = box(horizontal=True, spacing=8)
        now_head.addWidget(label("当前领航与自建路线", "section"))
        now_head.addStretch()
        web_draw_btn = button(
            "网页精细画线 ↗",
            lambda: QDesktopServices.openUrl(self.web_url.resolved(QUrl("?guide=gps"))),
            "ghost_link",
        )
        web_draw_btn.setFixedHeight(22)
        now_head.addWidget(web_draw_btn)
        col.addLayout(now_head)

        current = box(horizontal=True, spacing=6)
        self.current_route = label("", "route_now")
        self.current_route.setTextFormat(Qt.TextFormat.PlainText)
        current.addWidget(self.current_route, 1)
        if is_enabled("route_segments"):
            self.segment_select = combo("切换路线分段")
            self.segment_select.setFixedWidth(138)
            self.segment_select.activated[int].connect(self.select_segment)
            self.segment_select.hide()
            current.addWidget(self.segment_select)
        col.addLayout(current)

        picker_line = box(horizontal=True, spacing=8)
        picker_line.addWidget(label("自建路线", "quiet"))
        self.route_select = combo("切换自建路线")
        self.route_select.activated[int].connect(self.switch_route)
        picker_line.addWidget(self.route_select, 1)
        col.addLayout(picker_line)

        actions = box(horizontal=True, spacing=5)
        self.skip = button("跳过本站", lambda: self.route_action(skip_with_toast, self.gps, self.engine))
        self.restart = button("重跑本线", partial(self.route_action, self.gps.restart_route))
        self.replay = self.restart
        for b in (self.skip, self.restart):
            b.setFixedHeight(28)
            actions.addWidget(b)
        if is_enabled("route_reverse"):
            from .modules.route_reverse import reverse_route_state
            self.reverse_btn = button("反向", partial(self.route_action, reverse_route_state, self.gps))
            self.reverse_btn.setToolTip("颠倒整条路线，从新的第 1 站领航")
            self.reverse_btn.setFixedHeight(28)
            actions.addWidget(self.reverse_btn)
        if is_enabled("route_editing"):
            self.rename_btn = button("改名", self.rename_route)
            self.rename_btn.setFixedHeight(28)
            actions.addWidget(self.rename_btn)
        self.new_route_btn = button("新开路线", partial(self.route_action, self.gps.start_new_route))
        self.new_route_btn.setFixedHeight(28)
        actions.addWidget(self.new_route_btn)
        actions.addStretch()
        self.delete = button("删除本线", self.confirm_delete, "danger_btn")
        self.delete.setFixedHeight(28)
        actions.addWidget(self.delete)
        col.addLayout(actions)

        if is_enabled("free_follow_compass"):
            follow_row = box(horizontal=True, spacing=6)
            follow_row.addWidget(label("跟跑判定", "row_name"))
            self.follow_detail = label("", "quiet")
            follow_row.addWidget(self.follow_detail)
            follow_row.addStretch()
            self.follow_buttons = {}
            descriptions = (
                ("strict", "精准", "精准踩点 · 10.5 m"),
                ("relaxed", "宽松", "宽松过站 · 32 m"),
                ("free", "自由", "自由浏览 · 常驻整条线"),
            )
            for mode, title, detail in descriptions:
                btn = button(title, partial(self.set_option, "gps_follow_mode", mode), "segment")
                btn.setCheckable(True)
                btn.setAutoExclusive(True)
                btn.setAccessibleName(detail)
                btn.setToolTip(detail)
                btn.setFixedSize(50, 26)
                self.follow_buttons[mode] = btn
                follow_row.addWidget(btn)
            col.addLayout(follow_row)

        return page

    # =========================================================================
    # Tab 1: 图层 (Borderless 2-Col Clickable Layer Tiles + Species/Collect)
    # =========================================================================
    def layer_page(self):
        page, col = self.panel(spacing=6)

        btn_core = button(
            "核心探索",
            partial(self.set_option, "active_groups", [g["id"] for g in FILTER_GROUPS if g["default_on"]]),
            "ghost_link",
        )
        btn_all = button(
            "全开",
            partial(
                self.set_option,
                "active_groups",
                [g["id"] for g in FILTER_GROUPS if g["id"] not in ("capturable_kibo", "collect")],
            ),
            "ghost_link",
        )
        btn_none = button(
            "全关",
            lambda: self.route_action(
                self.db.update_filters, active_groups=[], selected_kibo_species=[], selected_collect_items=[]
            ),
            "ghost_link",
        )
        for b in (btn_core, btn_all, btn_none):
            b.setFixedHeight(24)
        col.addLayout(self.page_header("图层", "含任务节点与可刷新点", (btn_core, btn_all, btn_none)))

        areas = box(horizontal=True, spacing=5)
        for aid in (None, *self.db.pois_by_area):
            name = self.db.areas[aid].name if aid is not None else "全图三区"
            chip = button(name, partial(self.select_stats_area, aid), "area")
            chip.setCheckable(True)
            chip.setAutoExclusive(True)
            chip.setChecked(aid is None)
            chip.setFixedHeight(26)
            areas.addWidget(chip, 1)
        col.addLayout(areas)

        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        grid.setContentsMargins(0, 2, 0, 2)

        slot = 0
        special_groups = []
        for group in FILTER_GROUPS:
            key = group["id"]
            if key in ("capturable_kibo", "collect"):
                special_groups.append(group)
                continue
            asset = QPixmap(str(RAW_APBM_DIR / "maps/poi/icons" / group["icon"])).scaled(
                36, 36, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            asset.setDevicePixelRatio(2)
            tile = LayerTile(group["label"], asset)
            tile.clicked.connect(partial(self.toggle_group, key))
            self.groups[key] = tile
            self.counts[key] = tile.count_label
            grid.addWidget(tile, slot // 2, slot % 2)
            slot += 1
        col.addLayout(grid)

        # Species & Collectibles dedicated picker rows
        for group in special_groups:
            key = group["id"]
            p_wrap = QWidget()
            p_wrap.setObjectName("picker_row")
            p_wrap.setFixedHeight(32)
            row = box(p_wrap, horizontal=True, margins=(8, 0, 8, 0), spacing=6)
            icon_lbl = QLabel()
            asset = QPixmap(str(RAW_APBM_DIR / "maps/poi/icons" / group["icon"])).scaled(
                36, 36, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            asset.setDevicePixelRatio(2)
            icon_lbl.setPixmap(asset)
            row.addWidget(icon_lbl)
            if key == "capturable_kibo":
                row.addWidget(label("按物种显示奇波", "row_name"))
                row.addStretch()
                self.kibo_status = label("未选", "quiet")
                self.kibo_reset = button("清空", partial(self.set_option, "selected_kibo_species", []))
                self.kibo_reset.setAccessibleName("重置奇波物种筛选")
                self.kibo_reset.setFixedHeight(23)
                self.kibo_pick = button("去星图挑选 ↗", lambda: QDesktopServices.openUrl(self.web_url), "ghost_link")
                self.kibo_pick.setFixedHeight(23)
                row.addWidget(self.kibo_status)
                row.addWidget(self.kibo_reset)
                row.addWidget(self.kibo_pick)
            else:
                row.addWidget(label("按种类显示采集物", "row_name"))
                row.addStretch()
                self.collect_status = label("未选", "quiet")
                self.collect_mode_btn = button(
                    "单个",
                    lambda: self.set_option(
                        "collect_display_mode",
                        "zones" if self.db.collect_display_mode != "zones" else "points",
                    ),
                )
                self.collect_mode_btn.setAccessibleName("切换采集物单个或片区显示")
                self.collect_mode_btn.setFixedHeight(23)
                self.collect_reset = button("清空", partial(self.set_option, "selected_collect_items", []))
                self.collect_reset.setAccessibleName("重置采集物种类筛选")
                self.collect_reset.setFixedHeight(23)
                self.collect_pick = button("去星图挑选 ↗", lambda: QDesktopServices.openUrl(self.web_url), "ghost_link")
                self.collect_pick.setFixedHeight(23)
                row.addWidget(self.collect_status)
                row.addWidget(self.collect_mode_btn)
                row.addWidget(self.collect_reset)
                row.addWidget(self.collect_pick)
            col.addWidget(p_wrap)

        col.addWidget(self.switch_row("hide_done", "隐藏已完成点位", "已核销的点位不再标在地图上"))
        col.addStretch()
        return page

    # =========================================================================
    # Tab 2: 核销 (Auto-Verification Rules + Undo & Progress Management)
    # =========================================================================
    def verify_page(self):
        page, col = self.panel(spacing=8)
        col.addLayout(self.page_header("核销", "自动识别完成状态与存档进度管理"))

        col.addWidget(label("自动核销规则", "section"))
        col.addWidget(self.switch_row("auto_verify_kibo_puzzle", "奇波解谜 / 挑战自动核销", "完成后离开附近自动标记"))
        col.addWidget(self.switch_row("auto_verify_chest_wumi", "宝箱 / 乌咪停步核销", "贴近驻足开启后自动标记"))
        col.addWidget(self.switch_row("auto_verify_astraxiom", "星律路过自动核销", "贴近路过无反应即记为已收"))

        col.addSpacing(6)
        col.addWidget(label("核销记录与进度重置", "section"))
        progress = box(horizontal=True, spacing=8)
        self.undo = button("撤销最近核销", self.undo_auto)
        self.reset_daily = button("重置每日宝箱", self.confirm_reset_daily)
        self.reset_all_btn = button("重置全部进度", self.confirm_reset_progress, "danger_btn")
        for b in (self.undo, self.reset_daily, self.reset_all_btn):
            b.setFixedHeight(30)
            progress.addWidget(b, 1)
        col.addLayout(progress)

        tip = label(
            "说明：自动或快捷键核销仅针对已开启图层的未完成点位；撤销后离开该点前不会重复自动核销。\n"
            "每日宝箱候选池会在每天北京时间 04:00 自动清空；重置进度不会删除自建路线与开关设置。",
            "quiet",
        )
        tip.setWordWrap(True)
        col.addWidget(tip)
        col.addStretch()
        return page

    # =========================================================================
    # Tab 3: 画面 (In-Game Overlay Display — Map / Character / Sweep Helpers)
    # =========================================================================
    def display_page(self):
        page, col = self.panel(spacing=3)
        col.addLayout(self.page_header("画面", "控制游戏屏幕上的悬浮提示与引导图层"))

        # Group 1: 地图显示
        col.addWidget(label("地图显示", "section"))
        col.addWidget(self.switch_row("overlay_bigmap_enabled", "大地图点位实时投影", "按 M 开图时标出筛选点位"))
        col.addWidget(self.switch_row("overlay_minimap_gps_enabled", "小地图领航箭头", "左上角小地图箭头引导下一站"))

        self.lane_opacity_slider = slider = QSlider(Qt.Orientation.Horizontal)
        slider.setObjectName("minimap_lane_opacity")
        slider.setAccessibleName("航道透明度")
        slider.setToolTip("航道虚线透明度（15%～100%）")
        slider.setRange(15, 100)
        slider.setPageStep(5)
        slider.setFixedSize(96, 16)
        self.lane_opacity_value = label("", "quiet")
        self.lane_opacity_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lane_opacity_value.setFixedWidth(36)
        slider.sliderPressed.connect(self._begin_opacity_drag)
        slider.sliderReleased.connect(self._end_opacity_drag)
        slider.valueChanged.connect(self._preview_opacity)
        col.addWidget(
            self.switch_row(
                "minimap_lane_enabled",
                "星图航道",
                "小地图平行虚线",
                extra_widgets=(slider, self.lane_opacity_value),
            )
        )
        col.addWidget(self.switch_row("show_routes", "内置扫图参考线", "大地图绘出内置参考路线"))

        # Group 2: 周身引导
        col.addSpacing(3)
        col.addWidget(label("周身引导", "section"))
        col.addWidget(self.switch_row("star_compass_enabled", "星弧罗盘", "角色身旁的方向引导圆环"))

        if is_enabled("free_follow_compass"):
            self.compass_sliders = {}
            sub_wrap = QWidget()
            sub_wrap.setFixedHeight(26)
            sub_row = box(sub_wrap, horizontal=True, margins=(20, 0, 6, 0), spacing=10)
            for key, title, lo, hi, suffix in (
                ("star_compass_radius_scale", "大小", 70, 145, "%"),
                ("star_compass_offset_y", "高低", -140, 140, " px"),
            ):
                sub_row.addWidget(label(title, "quiet"))
                s = QSlider(Qt.Orientation.Horizontal)
                s.setObjectName(key)
                s.setAccessibleName(f"罗盘{title}")
                s.setRange(lo, hi)
                s.setTracking(False)
                s.setFixedHeight(16)
                val = label("", "quiet")
                val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                val.setFixedWidth(44)
                s.sliderMoved.connect(lambda n, out=val, unit=suffix: out.setText(f"{n}{unit}"))
                s.valueChanged.connect(
                    lambda n, field=key: self.set_option(
                        field, n / 100 if field == "star_compass_radius_scale" else n
                    )
                )
                self.compass_sliders[key] = (s, val, suffix)
                sub_row.addWidget(s, 1)
                sub_row.addWidget(val)
            col.addWidget(sub_wrap)

        kibo_row = self.switch_row("special_kibo_radar_enabled", "特殊奇波方向提示", "显示奇波方位与距离并轻声提醒")
        self.switches["special_kibo_radar_enabled"].setToolTip("定位稳定后显示奇波方向与距离，首次发现时轻声提醒")
        col.addWidget(kibo_row)

        if is_enabled("free_follow_compass"):
            col.addWidget(self.switch_row("kibo_center_alert_enabled", "特殊奇波居中提醒", "首次发现时屏幕上方柔和提示"))

        # Group 3: 跑图辅助 (Auto-hides completely if both optional modules are unplugged)
        has_sweep = is_enabled("sweep_footprint")
        has_quiet = is_enabled("quiet_hud")
        if has_sweep or has_quiet:
            col.addSpacing(3)
            col.addWidget(label("跑图辅助", "section"))
            if has_sweep:
                self.sweep_radius = combo("扫图覆盖半径")
                self.sweep_radius.setObjectName("sweep_footprint_radius_m")
                self.sweep_radius.setFixedSize(76, 24)
                for radius in (50, 100):
                    self.sweep_radius.addItem(f"{radius} m", float(radius))
                self.sweep_radius.activated[int].connect(
                    lambda i: self.set_option("sweep_footprint_radius_m", self.sweep_radius.itemData(i))
                )
                self.clear_sweep = button("清空足迹", self._clear_sweep, "ghost_link")
                self.clear_sweep.setFixedHeight(24)
                self.clear_sweep.setToolTip("清空当前账号本趟所有区域的足迹与回溯标")
                col.addWidget(
                    self.switch_row(
                        "sweep_footprint_enabled",
                        "扫图足迹覆盖层",
                        "走过的区域自动涂色",
                        extra_widgets=(self.sweep_radius, self.clear_sweep),
                    )
                )
            if has_quiet:
                col.addWidget(self.switch_row("quiet_hud_enabled", "静默纯净", "隐藏屏幕顶部边缘状态提示条"))

        col.addStretch()
        return page

    # =========================================================================
    # Tab 4: 按键 (Customizable Hotkeys + 2-Col Keycaps + Quick Guide)
    # =========================================================================
    def hotkey_page(self):
        page, col = self.panel(spacing=6)
        self.reset_keys = button("恢复默认", self.restore_keys)
        self.reset_keys.setFixedHeight(26)
        col.addLayout(self.page_header("按键", "游戏前台快捷键", (self.reset_keys,)))

        self.key_hint = label("点击右侧按键开始录制，切回游戏立即生效", "quiet")
        self.key_hint.setWordWrap(True)
        col.addWidget(self.key_hint)

        self.key_buttons = {}
        for field, title in zip(
            DEFAULT_HOTKEYS,
            ("核销附近 30 米内最近点位", "撤销最近自动或快捷键核销", "跳过当前领航站点"),
        ):
            row_w = QWidget()
            row_w.setObjectName("flat_row")
            row_w.setFixedHeight(32)
            row = box(row_w, horizontal=True, margins=(6, 0, 6, 0), spacing=8)
            row.addWidget(label(title, "row_name"))
            row.addStretch()
            widget = self.key_buttons[field] = HotkeyButton(self, field)
            widget.setAccessibleName(title)
            row.addWidget(widget)
            col.addWidget(row_w)

        col.addSpacing(4)
        col.addWidget(label("固定操作键位", "section"))
        kgrid = QGridLayout()
        kgrid.setContentsMargins(6, 0, 6, 0)
        kgrid.setHorizontalSpacing(14)
        kgrid.setVerticalSpacing(4)
        for idx, (hotkey, hint) in enumerate(KEYS):
            cell = box(horizontal=True, spacing=7)
            cell.addWidget(label(hotkey, "cap"), 0, Qt.AlignmentFlag.AlignVCenter)
            cell.addWidget(label(hint, "quiet"))
            cell.addStretch()
            kgrid.addLayout(cell, idx // 2, idx % 2)
        col.addLayout(kgrid)

        col.addSpacing(4)
        col.addWidget(label("快速上手提示", "section"))
        guide = label(
            "• 网页独立星图画线更清晰：按 F9 打开星图，可按类型筛选点位、单选一条扫图分段或点击「画线」连点加站，切回游戏后小地图用箭头实时领航。\n"
            "• 游戏内交互：按 M 开大地图后，F6 可直接左键加站 / 右键撤回；F8 切换鼠标点选与图层胶囊，关图自动恢复穿透。",
            "quiet",
        )
        guide.setWordWrap(True)
        col.addWidget(guide)
        col.addStretch()
        return page

    # =========================================================================
    # Tab 5: 档案与窗口 (Multi-Account Profiles + Native / Cloud / Remote Window)
    # =========================================================================
    def profile_page(self):
        page, col = self.panel(spacing=7)
        col.addLayout(self.page_header("档案与窗口", "多账号独立存档与目标游戏窗口绑定"))

        col.addWidget(label("账号档案", "section"))
        self.profile_select = combo("切换账号")
        self.profile_select.activated[int].connect(
            lambda idx: self.route_action(self.db.switch_profile, self.profile_select.itemData(idx))
        )
        col.addWidget(self.profile_select)

        manage = box(horizontal=True, spacing=6)
        self.create_account = button("新建", partial(self.edit_profile, False))
        self.rename_account = button("重命名", partial(self.edit_profile, True))
        self.delete_account = button("删除账号", self.delete_profile, "danger_btn")
        self.export_account = button("导出当前档案", self.export_profile)
        self.import_account = button("导入档案…", self.import_profile)
        for b in (self.create_account, self.rename_account, self.export_account, self.import_account, self.delete_account):
            b.setFixedHeight(28)
            manage.addWidget(b)
        col.addLayout(manage)

        self.profile_hint = label("各账号独立保存点位进度和设置。自建路线由本机账号共用。", "quiet")
        self.profile_hint.setWordWrap(True)
        col.addWidget(self.profile_hint)

        col.addSpacing(6)
        col.addWidget(label("目标窗口（本机客户端 / 云游戏 / 远程桌面）", "section"))
        modes = box(horizontal=True, spacing=6)
        self.capture_mode = combo("窗口绑定模式")
        self.capture_mode.addItem("原生客户端 · 自动识别", "auto")
        self.capture_mode.addItem("云游戏 / 远程桌面 · 手动选择", "manual")
        self.capture_mode.activated[int].connect(self.select_mode)
        self.refresh_windows = button("刷新窗口", self.enumerate_windows)
        self.refresh_windows.setFixedHeight(28)
        self.pick_fg_btn = button("3秒锁定前台", self.start_pick_foreground)
        self.pick_fg_btn.setFixedHeight(28)
        self.pick_fg_btn.setToolTip("全屏远程桌面/云游戏切出会自动缩下去时，点此按钮后立刻切回全屏画面，3 秒后自动锁定。")
        modes.addWidget(self.capture_mode, 1)
        modes.addWidget(self.refresh_windows)
        modes.addWidget(self.pick_fg_btn)
        col.addLayout(modes)

        self.window_select = combo("选择云游戏目标窗口")
        self.window_select.activated[int].connect(self.bind_window)
        col.addWidget(self.window_select)

        self.capture_hint = label("", "quiet")
        self.capture_hint.setWordWrap(True)
        col.addWidget(self.capture_hint)

        tip = label("提示：云游戏建议开启 1080P 高清并按 F11 全屏；全屏远程桌面可直接点「3秒锁定前台」。", "gold")
        tip.setWordWrap(True)
        col.addWidget(tip)
        col.addStretch()

        self._profile_items = self._capture_state = None
        self._pick_fg_remaining = 0
        self._pick_fg_timer = QTimer(self)
        self._pick_fg_timer.setInterval(1000)
        self._pick_fg_timer.timeout.connect(self._tick_pick_foreground)
        return page

    # =========================================================================
    # Tab 6: 关于 (Version, Author, Anti-Resale, Privacy & Diagnostics)
    # =========================================================================
    def about_page(self):
        page, col = self.panel(spacing=5)
        self.update_feedback = label("", "quiet")
        col.addLayout(self.page_header("关于", "", (self.update_feedback,)))

        version = box(horizontal=True, spacing=6)
        self.version_label = label(f"{meta.APP_NAME} {meta.APP_VERSION}", "row_name")
        self.version_label.setToolTip(f"引擎 {meta.ENGINE_VERSION}")
        version.addWidget(self.version_label)
        version.addStretch()
        self.changelog_btn = button("更新日志", self.show_release_notes, "update")
        self.changelog_btn.setFixedHeight(25)
        version.addWidget(self.changelog_btn)
        self.update_btn = button("检查更新", self.check_update, "update")
        self.update_btn.setFixedHeight(25)
        version.addWidget(self.update_btn)
        col.addLayout(version)

        col.addSpacing(2)
        col.addWidget(label("作者与社区交流", "section"))
        col.addWidget(label(f"{meta.AUTHOR_NAME}  ·  {meta.QQ_GROUP_NAME}", "quiet"))
        author_actions = box(horizontal=True, spacing=8)
        bili_btn = button("访问 B 站主页", lambda: QDesktopServices.openUrl(QUrl(meta.RELEASE_URL)))
        bili_btn.setFixedHeight(27)
        self._copy_qq_btn = button(f"复制群号 {meta.QQ_GROUP_NUMBER}", self._copy_qq_group)
        self._copy_qq_btn.setFixedHeight(27)
        author_actions.addWidget(bili_btn, 1)
        author_actions.addWidget(self._copy_qq_btn, 1)
        col.addLayout(author_actions)

        warn = label(meta.ANTI_RESALE_NOTICE, "gold")
        warn.setWordWrap(True)
        warn.setStyleSheet("color: #E5B85C; font-weight: bold;")
        col.addWidget(warn)

        col.addSpacing(2)
        col.addWidget(label("数据来源与安全说明", "section"))
        src_lbl = label(meta.DATA_SOURCE_DETAIL, "quiet")
        src_lbl.setWordWrap(True)
        col.addWidget(src_lbl)
        cap_lbl = label(meta.CAPTURE_DETAIL, "quiet")
        cap_lbl.setWordWrap(True)
        col.addWidget(cap_lbl)

        col.addSpacing(2)
        col.addWidget(label("故障诊断与日志", "section"))
        choices = box(horizontal=True, spacing=8)
        for key, title in (
            ("debug_verbose_log", "详细调试日志"),
            ("debug_attach_crops", "附带脱敏识别小图"),
            ("auto_check_update", "启动时检查更新"),
        ):
            check = DiagnosticCheck(title)
            check.setProperty("diagnostic", True)
            check.setObjectName(key)
            check.setCursor(Qt.CursorShape.PointingHandCursor)
            check.clicked.connect(partial(self.set_option, key))
            self.switches[key] = check
            choices.addWidget(check)
        choices.addStretch()
        self.switches["auto_check_update"].setToolTip(
            "启动后仅向轻量版本检查服务发送版本号和本机随机匿名编号，用于提示新版本。取消勾选即关闭更新检查。"
        )
        col.addLayout(choices)

        logs = box(horizontal=True, spacing=8)
        self.export_btn = button("导出诊断日志", self.export_logs)
        self.export_btn.setFixedHeight(28)
        open_log_btn = button("打开日志目录", self.open_logs)
        open_log_btn.setFixedHeight(28)
        logs.addWidget(self.export_btn, 1)
        logs.addWidget(open_log_btn, 1)
        col.addLayout(logs)
        col.addStretch()
        return page

    # =========================================================================
    # State Sync & Actions
    # =========================================================================
    def _clear_sweep(self):
        with self.db.profile_access():
            if self.db.profile_revision == self._displayed_revision:
                self.db.clear_footprint()
        self.refresh()

    def _begin_opacity_drag(self):
        self._opacity_drag_revision = self._displayed_revision

    def _end_opacity_drag(self):
        self._opacity_drag_revision = None
        self.last_version = -1
        self.refresh()

    def _preview_opacity(self, percent):
        revision = self._opacity_drag_revision if self._opacity_drag_revision is not None else self._displayed_revision
        if self.db.preview_lane_opacity(percent / 100, revision):
            self.lane_opacity_value.setText(f"{percent}%")
            self._opacity_save.start()
        else:
            self.last_version = -1
            self.refresh()

    def _flush_opacity(self):
        self._opacity_save.stop()
        try:
            self.db.flush_lane_opacity()
        except OSError as error:
            QMessageBox.warning(self, "航道透明度保存失败", str(error))

    def make_switch(self, key, title, large=False):
        widget = Switch(title, large)
        widget.setObjectName(key)
        widget.clicked.connect(lambda checked: self.set_option(key, checked))
        self.switches[key] = widget
        return widget

    def set_option(self, key, value):
        try:
            with self.db.profile_access():
                if key not in MODULE_DEFAULTS or self._displayed_revision == self.db.profile_revision:
                    self.db.update_filters(**{key: value})
        except OSError as error:
            QMessageBox.warning(self, "存档写入失败", str(error))
        self.last_version = -1
        self.refresh()

    def select_stats_area(self, area_id):
        self.stats_area_id = area_id
        self.refresh_counts()

    def refresh_counts(self):
        stats = self.db.stats_summary(self.stats_area_id)
        for key, count in stats["group_counts"].items():
            if key in self.counts:
                self.counts[key].setText(f'{count["done"]:,} / {count["total"]:,}')
        self.undo.setEnabled(bool(stats["recent_auto"]))

    def toggle_group(self, key, checked):
        self.route_action(self.db.set_group_enabled, key, checked)

    def route_action(self, action, *args, **kwargs):
        try:
            action(*args, **kwargs)
        except (OSError, ValueError, IndexError) as error:
            QMessageBox.warning(self, "操作未完成", str(error))
            self.last_version = -1
        self.refresh()

    def switch_route(self, index):
        self.route_action(self.gps.switch_route, self.route_select.itemData(index))

    def confirm_delete(self):
        if (
            QMessageBox.question(
                self,
                "删除本线",
                f"删除「{self.gps.get_snapshot().route_name}」的全部航点？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.route_action(self.gps.delete_current_route)

    def undo_auto(self):
        try:
            rec = self.db.undo_last_auto()
        except OSError as error:
            QMessageBox.warning(self, "存档写入失败", str(error))
            return
        if rec and self.engine:
            self.engine.notify_undo(rec["poi_id"])
        self.refresh()

    def confirm_reset_daily(self):
        if (
            QMessageBox.question(
                self,
                "重置每日宝箱",
                "仅清空当前账号三区的每日宝箱记录？其他进度将保留。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.route_action(self.db.reset_daily_chests)

    def confirm_reset_progress(self):
        answer = QMessageBox.question(
            self,
            "重置全部进度",
            "清空当前账号全部区域的点位完成记录、未完成标记和核销历史？\n"
            "此操作无法撤销。图层设置、功能开关和自建路线将保留。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.route_action(self.db.clear_all_progress)

    def restore_keys(self):
        try:
            self.db.update_filters(**DEFAULT_HOTKEYS)
            self.key_hint.setText("三组快捷键已恢复默认")
        except OSError as error:
            self.key_hint.setText(str(error))
        self.refresh()

    def rename_route(self):
        from .modules.route_editing import rename_route
        current = self.gps.get_snapshot()
        value, ok = QInputDialog.getText(self, "路线改名", "路线名（1–30 个字符）", text=current.route_name)
        if ok:
            self.route_action(rename_route, self.gps, value, gps_version=current.gps_version)

    def select_segment(self, index):
        from .modules.route_segments import select_segment
        self.route_action(select_segment, self.gps, self.segment_select.itemData(index), gps_version=self.last_gps)

    def activate_preset(self, key):
        def activate():
            state = self.gps.load_preset_route(*key)
            if self.engine:
                self.engine.push_toast("已开启领航", f"{state.route_name} · {len(state.waypoints)} 站", kind="gps_step")
        self.route_action(activate)

    def edit_profile(self, rename):
        title = "重命名账号" if rename else "新建账号"
        value, ok = QInputDialog.getText(
            self, title, "账号名（最多 32 个字符）", text=self.profile_select.currentText() if rename else ""
        )
        if ok:
            if rename:
                self.route_action(self.db.rename_profile, self.db.active_profile_id, value)
            else:
                self.route_action(self.db.create_profile, value)

    def delete_profile(self):
        if (
            QMessageBox.question(
                self,
                "删除账号",
                f"确定删除「{self.profile_select.currentText()}」的进度和设置？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.route_action(self.db.delete_profile, self.db.active_profile_id)

    def export_profile(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出当前档案", "星图账号.json", "JSON 档案 (*.json)")
        if path:
            try:
                self.db.export_profile_bundle(path)
                self.profile_hint.setText("已导出当前账号的进度和设置。请妥善保管档案。")
            except (ValueError, OSError) as error:
                QMessageBox.warning(self, "导出失败", str(error))

    def import_profile(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入档案", "", "JSON 档案 (*.json)")
        if not path:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("导入档案")
        dialog.setText(f"导入为独立账号，或覆盖「{self.profile_select.currentText()}」的进度和设置？")
        new = dialog.addButton("导入为新账号", QMessageBox.ButtonRole.AcceptRole)
        overwrite = dialog.addButton("覆盖当前账号", QMessageBox.ButtonRole.DestructiveRole)
        dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(new)
        dialog.exec()
        if dialog.clickedButton() in (new, overwrite):
            self.route_action(self.db.import_profile_bundle, path, dialog.clickedButton() == new)

    def sync_profiles(self):
        items = self.db.list_profiles()
        if items != self._profile_items:
            self._profile_items = items
            self.profile_select.clear()
            for item in items:
                self.profile_select.addItem(item["name"], item["id"])
            self.delete_account.setEnabled(len(items) > 1)
            self.profile_hint.setText("各账号独立保存点位进度和设置。自建路线由本机账号共用。")
        self.profile_select.setCurrentIndex(self.profile_select.findData(self.db.active_profile_id))
        binding = self.db.capture_binding()
        if binding != self._capture_state:
            self._capture_state = binding
            manual = binding[0] == "manual"
            self.capture_mode.setCurrentIndex(int(manual))
            self.refresh_windows.setEnabled(manual)
            self.pick_fg_btn.setEnabled(True)
            self.window_select.setEnabled(manual)
            self.window_select.clear()
            self.window_select.addItem(binding[1] if manual else "自动匹配游戏客户端")
            self.window_select.setToolTip(binding[1] if manual else "")
            self.capture_hint.setText(
                "窗口关闭或同名窗口无法区分时，请刷新后重选。" if manual else "自动模式仅跟随本机原生游戏窗口。"
            )

    def select_mode(self, idx):
        self._stop_pick_foreground()
        if idx == 0:
            self._capture_state = None
            self.last_version = -1
            self.route_action(
                partial(
                    self.db.update_filters,
                    capture_mode="auto",
                    capture_target_hwnd=0,
                    capture_target_title="",
                    capture_target_class="",
                )
            )
        else:
            self.enumerate_windows()

    def enumerate_windows(self):
        self.window_select.setEnabled(True)
        self.refresh_windows.setEnabled(True)
        self.window_select.clear()
        self.window_select.addItem("选择窗口后生效…")
        for w in DesktopGameWindowCapture.list_candidate_windows(include_minimized=True):
            tag = "已最小化 · " if w.get("minimized") else ""
            caption = f"{w['title']}  ·  {tag}{w['width']}×{w['height']}  ·  #{w['hwnd']}"
            self.window_select.addItem(caption, w)
            self.window_select.setItemData(self.window_select.count() - 1, caption, Qt.ItemDataRole.ToolTipRole)
        self.capture_hint.setText(
            "请选择游戏或远程桌面窗口（已最小化的全屏窗口也可直接选，切回画面即生效）。"
            if self.window_select.count() > 1
            else "暂无可用窗口，请先打开目标窗口后刷新，或点击「3秒锁定前台」。"
        )

    def _stop_pick_foreground(self):
        if self._pick_fg_timer.isActive():
            self._pick_fg_timer.stop()
        self._pick_fg_remaining = 0
        self.pick_fg_btn.setText("3秒锁定前台")

    def start_pick_foreground(self):
        if self._pick_fg_timer.isActive():
            self._stop_pick_foreground()
            self.capture_hint.setText("已取消前台锁定。")
            return
        self._pick_fg_remaining = 3
        self.pick_fg_btn.setText("请切回画面 3s")
        self.capture_hint.setText("请立刻切到全屏远程桌面或云游戏窗口，3 秒后自动锁定当前前台窗口…")
        self._pick_fg_timer.start()

    def _tick_pick_foreground(self):
        self._pick_fg_remaining -= 1
        if self._pick_fg_remaining > 0:
            self.pick_fg_btn.setText(f"请切回画面 {self._pick_fg_remaining}s")
            return
        self._stop_pick_foreground()
        item = DesktopGameWindowCapture.capture_foreground_candidate()
        if not item:
            self.capture_hint.setText("未检测到可用的前台窗口（请确保 3 秒内切到了游戏或远程桌面窗口）。")
            return
        self._capture_state = None
        self.last_version = -1
        self.route_action(
            partial(
                self.db.update_filters,
                capture_mode="manual",
                capture_target_hwnd=item["hwnd"],
                capture_target_title=item["title"],
                capture_target_class=item["class_name"],
            )
        )
        if self.engine is not None:
            self.engine.push_toast("已锁定目标窗口", item["title"], kind="info")
        self.capture_hint.setText(f"已锁定窗口：{item['title']}")

    def bind_window(self, idx):
        self._stop_pick_foreground()
        item = self.window_select.itemData(idx)
        if item:
            self._capture_state = None
            self.last_version = -1
            self.route_action(
                partial(
                    self.db.update_filters,
                    capture_mode="manual",
                    capture_target_hwnd=item["hwnd"],
                    capture_target_title=item["title"],
                    capture_target_class=item["class_name"],
                )
            )

    def _should_schedule_startup_notes(self, override):
        if not self.db.should_show_release_notes(meta.APP_VERSION):
            return False
        if override is not None:
            return bool(override)
        if os.getenv("AP_DISABLE_RELEASE_NOTES") == "1":
            return False
        app = QApplication.instance()
        platform_name = app.platformName().lower() if app is not None else ""
        if platform_name == "offscreen" or os.getenv("QT_QPA_PLATFORM") == "offscreen":
            return False
        return True

    def _open_release_dialog(self, *, window_title, heading, subtitle, body,
                             mode="history", on_download=None, on_dismiss=None):
        if self.release_dialog is not None:
            self.release_dialog.close()
            self.release_dialog = None
        dialog = ReleaseNotesDialog(
            self,
            window_title=window_title,
            heading=heading,
            subtitle=subtitle,
            body=body,
            mode=mode,
            on_download=on_download,
            on_dismiss=on_dismiss,
        )
        dialog.finished.connect(lambda _code, dlg=dialog: self._clear_release_dialog(dlg))
        self.release_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _clear_release_dialog(self, dialog):
        if self.release_dialog is dialog:
            self.release_dialog = None

    def _mark_current_notes_seen(self):
        try:
            self.db.mark_release_notes_seen(meta.APP_VERSION)
        except (ValueError, OSError):
            pass

    def _show_startup_release_notes(self):
        if self.release_dialog is not None or not self.isVisible():
            return None
        if not self.db.should_show_release_notes(meta.APP_VERSION):
            return None
        entry = meta.get_release_note(meta.APP_VERSION)
        body = meta.format_release_notes(version=meta.APP_VERSION, include_header=False) or meta.format_release_notes()
        subtitle = ""
        if entry:
            parts = [str(entry.get("date", "")).strip(), str(entry.get("title", "")).strip()]
            subtitle = " · ".join(p for p in parts if p)
        return self._open_release_dialog(
            window_title=f"{meta.APP_NAME} {meta.APP_VERSION} 更新公告",
            heading=f"{meta.APP_NAME} 已更新至 {meta.APP_VERSION}",
            subtitle=subtitle,
            body=body,
            mode="whats_new",
            on_dismiss=self._mark_current_notes_seen,
        )

    def show_release_notes(self):
        self.startup_notes_timer.stop()
        body = meta.format_release_notes() or f"{meta.APP_VERSION} 暂无更新说明。"
        on_dismiss = self._mark_current_notes_seen if self.db.should_show_release_notes(meta.APP_VERSION) else None
        return self._open_release_dialog(
            window_title=f"{meta.APP_NAME} 更新日志",
            heading=f"更新日志（当前 {meta.APP_VERSION}）",
            subtitle="按版本倒序展示离线内置更新记录",
            body=body,
            mode="history",
            on_dismiss=on_dismiss,
        )

    def _open_download_url(self):
        if self.download_url and self.db.auto_check_update:
            QDesktopServices.openUrl(QUrl(self.download_url))

    def show_update_available_dialog(self):
        if not (self.download_url and self.db.auto_check_update):
            return None
        version = self.available_version or "新版本"
        body = self.available_changelog or "新版本已发布，点击下方「前往下载」获取最新安装包。"
        return self._open_release_dialog(
            window_title=f"发现新版本 {version}",
            heading=f"发现新版本 {version}",
            subtitle=f"当前版本 {meta.APP_VERSION}",
            body=body,
            mode="update_available",
            on_download=self._open_download_url,
        )

    def open_update(self):
        return self.show_update_available_dialog()

    def check_update(self, *, automatic=False):
        if not automatic:
            self.startup_check.stop()
        if not self.db.auto_check_update:
            if not automatic:
                self.update_feedback.setText("更新检查已关闭")
            return
        if self.download_url:
            if not automatic:
                self.open_update()
            return
        if not automatic:
            self.update_manual = True
            self.update_feedback.setText("正在检查更新…")
        if not self.update_busy:
            self.update_busy = True
            update_checker.start_check(self.db, self.update_results.put, automatic=automatic)

    def show_update_result(self):
        try:
            result = self.update_results.get_nowait()
        except Empty:
            return
        self.update_busy = False
        if result.status == "available" and self.db.auto_check_update:
            self.download_url = result.download_url
            self.available_version = result.version
            self.available_changelog = result.changelog
            caption = f"发现新版 {result.version}"
            text_width = (
                PANEL_WIDTH
                - self.version_label.sizeHint().width()
                - self.changelog_btn.sizeHint().width()
                - 36
            )
            self.update_btn.setText(
                self.update_btn.fontMetrics().elidedText(caption, Qt.TextElideMode.ElideRight, text_width)
            )
            self.update_btn.setObjectName("release")
            self.update_btn.setToolTip(caption)
            self.update_btn.style().polish(self.update_btn)
            self.update_chip.setText(f"★ 新版 {result.version}")
            self.update_chip.setToolTip(f"{caption} · 点击查看更新内容并下载")
            self.update_chip.show()
            first_note = next(
                (ln.lstrip("•- ").strip() for ln in (result.changelog or "").splitlines() if ln.strip()),
                "点击右侧按钮查看更新说明并获取安装包",
            )
            self.banner_title.setText(f"★ 发现新版本 {result.version}")
            self.banner_summary.setText(
                self.banner_summary.fontMetrics().elidedText(first_note, Qt.TextElideMode.ElideRight, 260)
            )
            self.banner_summary.setToolTip(first_note)
            self.update_banner.show()
            if len(self.nav) > 6:
                self.nav[6].setText("关于   ● 新版")
            if getattr(self, "tray_update_action", None) is not None:
                self.tray_update_action.setText(f"★ 发现新版本 {result.version}（查看与下载）")
                self.tray_update_action.setVisible(True)
                self.tray_update_sep.setVisible(True)
            self.update_feedback.clear()
        elif self.update_manual:
            message = {"current": f"已是最新版本 {meta.APP_VERSION}", "disabled": "更新检查已关闭"}
            self.update_feedback.setText(message.get(result.status, "检查失败，请稍后重试"))
        self.update_manual = False

    def export_logs(self):
        try:
            path = diagnostics.export_diagnostics_zip()
        except (OSError, RuntimeError) as error:
            QMessageBox.warning(self, "诊断日志导出失败", str(error))
            return
        self.export_btn.setText("已导出诊断包 ✓")
        QTimer.singleShot(2400, lambda: self.export_btn.setText("导出诊断日志"))
        if self.tray is not None and not self.isVisible():
            self.tray.showMessage(meta.APP_NAME, f"已导出 {path.name}")
        try:
            diagnostics.reveal_zip(path)
        except OSError:
            QMessageBox.information(self, "诊断包已保存", str(path))

    def open_logs(self):
        try:
            diagnostics.open_log_directory()
        except OSError as error:
            QMessageBox.warning(self, "打开日志目录失败", str(error))

    def _copy_qq_group(self):
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(meta.QQ_GROUP_NUMBER)
        if getattr(self, "_copy_qq_btn", None) is not None:
            self._copy_qq_btn.setText("已复制群号 ✓")
            QTimer.singleShot(1800, lambda: self._copy_qq_btn.setText(f"复制群号 {meta.QQ_GROUP_NUMBER}"))

    def refresh(self):
        self.db.poll_daily_reset()
        version = self.db.state_version
        if version != self.last_version:
            with self.db.profile_access():
                filters = self.db.get_filter_state()
                account_changed = self._displayed_revision != self.db.profile_revision
                self._displayed_revision = self.db.profile_revision
            percent = round(filters["minimap_lane_opacity"] * 100)
            with QSignalBlocker(self.lane_opacity_slider):
                self.lane_opacity_slider.setValue(percent)
            self.lane_opacity_value.setText(f"{percent}%")
            self.sync_profiles()
            for key, control in self.key_buttons.items():
                if not control.isChecked():
                    control.setText(filters[key])
            session = diagnostics.current()
            if session:
                filters["debug_verbose_log"] = session.verbose
            for key, toggle in self.switches.items():
                toggle.setChecked(filters.get(key, False))
            if hasattr(self, "sweep_radius"):
                self.sweep_radius.setCurrentIndex(
                    self.sweep_radius.findData(filters.get("sweep_footprint_radius_m", 50.0))
                )
            if hasattr(self, "follow_buttons"):
                btn = self.follow_buttons[filters.get("gps_follow_mode", "strict")]
                btn.setChecked(True)
                self.follow_detail.setText(btn.toolTip())
                for key, (slider, label_value, suffix) in self.compass_sliders.items():
                    if slider.isSliderDown() and not account_changed:
                        continue
                    n = round(filters.get(key, 1.0) * 100) if suffix == "%" else filters.get(key, 0)
                    with QSignalBlocker(slider):
                        if account_changed:
                            slider.setSliderDown(False)
                        slider.setValue(n)
                    label_value.setText(f"{n}{suffix}")
            if not self.db.auto_check_update:
                self.startup_check.stop()
                update_checker.clear_cached_update(self.db)
                self.update_results = SimpleQueue()
                self.update_busy = self.update_manual = False
                self.download_url = ""
                self.available_version = ""
                self.available_changelog = ""
                if self.release_dialog is not None and self.release_dialog.mode == "update_available":
                    self.release_dialog.close()
                self.update_chip.setText("发现新版")
                self.update_chip.hide()
                self.update_banner.hide()
                if len(self.nav) > 6:
                    self.nav[6].setText(TABS[6])
                if getattr(self, "tray_update_action", None) is not None:
                    self.tray_update_action.setVisible(False)
                    self.tray_update_sep.setVisible(False)
                self.update_btn.setText("检查更新")
                self.update_btn.setToolTip("")
                self.update_btn.setObjectName("update")
                self.update_btn.style().polish(self.update_btn)
                self.update_feedback.clear()
            for key, toggle in self.groups.items():
                toggle.setChecked(key in filters["active_groups"])
            species = filters["selected_kibo_species"]
            self.kibo_status.setText(f"已选 {len(species)} 种" if species else "未选")
            self.kibo_status.setToolTip("、".join(species) if species else "在网页星图按物种挑选奇波")
            self.kibo_status.setVisible(True)
            self.kibo_reset.setVisible(bool(species))
            collect_items = filters.get("selected_collect_items", [])
            collect_mode = filters.get("collect_display_mode", "points")
            self.collect_status.setText(f"已选 {len(collect_items)} 种" if collect_items else "未选")
            self.collect_status.setToolTip("、".join(collect_items) if collect_items else "在网页星图按种类挑选采集物")
            self.collect_status.setVisible(True)
            self.collect_mode_btn.setText("片区" if collect_mode == "zones" else "单个")
            self.collect_mode_btn.setToolTip(
                "当前：密集片区（点击切回单个点位）" if collect_mode == "zones" else "当前：单个点位（点击切换密集片区）"
            )
            self.collect_reset.setVisible(bool(collect_items))
            self.refresh_counts()
            self.last_version = version

        self.show_update_result()
        gps = self.gps.get_snapshot()
        if gps.gps_version != self.last_gps:
            self.route_select.clear()
            routes = [(gps.route_id, gps.route_name, len(gps.waypoints))]
            routes.extend((r.route_id, r.name, len(r.waypoints)) for r in gps.saved_routes)
            for route_id, name, count in routes:
                self.route_select.addItem(f"{name}    ·    {count} 站", route_id)
            has_wp = bool(gps.waypoints)
            self.restart.setEnabled(has_wp)
            self.skip.setEnabled(gps.active)
            self.replay.setEnabled(has_wp)
            count = len(gps.waypoints)
            if hasattr(self, "rename_btn"):
                self.rename_btn.setEnabled(count > 0)
            status = "已完成" if gps.completed else f"第 {gps.active_idx + 1}/{count} 站"
            if hasattr(self, "reverse_btn"):
                self.reverse_btn.setEnabled(count >= 2)
                if gps.route_reversed:
                    status += " · 反向"
            text = f"{gps.route_name}  ·  {status}" if count else "尚未领航，点选上方路线或自建路线即可出发"
            width = PANEL_WIDTH - 16
            if hasattr(self, "segment_select"):
                self.segment_select.setVisible(gps.segmented)
                self.segment_select.clear()
                if gps.segmented:
                    from .modules.route_segments import segment_summaries
                    for section in segment_summaries(gps.waypoints):
                        sid = section["segment_id"]
                        self.segment_select.addItem(f"第 {sid + 1} 段 ({section['count']}站)", sid)
                    self.segment_select.setCurrentIndex((gps.target or gps.waypoints[-1]).segment_id)
                    width -= self.segment_select.width() + 8
            self.current_route.setText(
                self.current_route.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, width)
            )
            self.current_route.setToolTip(text)
            self.delete.setEnabled(has_wp)
            self.last_gps = gps.gps_version

        snap = self.engine.get_snapshot() if self.engine else None
        info = self.gpu_info()
        bound = bool(snap and snap.window_found)
        locked = bound and (snap.big_map_view is not None or snap.player_known)
        manual = self.db.capture_mode == "manual"

        if self.badge.property("bound") != bound:
            self.badge.setProperty("bound", bound)
            self.badge.style().polish(self.badge)

        if not self.db.overlay_enabled:
            self.badge.setText("◌ 悬浮层已暂停")
            self.heading.setText("重新开启右侧总开关即可恢复跟随")
        elif info.get("error"):
            self.badge.setText("◌ 叠加层异常")
            self.heading.setText("显卡叠加层未启动 · 可继续使用独立星图")
            self.heading.setToolTip(str(info["error"]))
        elif locked:
            fps = info.get("fps", 0)
            fps_txt = f" · {fps:.0f} FPS" if fps else ""
            self.badge.setText(f"● 已锁定：{snap.active_area_name}")
            self.heading.setText(("远程桌面/云游戏跟随中" if manual else "本机客户端 · 165Hz 实时跟随") + fps_txt)
        elif bound:
            self.badge.setText("● 已连上游戏")
            self.heading.setText("远程桌面/云游戏已绑定 · 等待地图画面" if manual else "本机客户端已绑定 · 正在识别地图")
        else:
            self.badge.setText("◌ 等待目标窗口" if manual else "◌ 等待游戏窗口")
            self.heading.setText("云游戏/远程桌面手动绑定" if manual else "本机客户端自动识别 · D3D11 165Hz")
