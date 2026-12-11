"""Native desktop controller for the shared map database, GPS navigator and visual overlay."""
from __future__ import annotations

import ctypes
from functools import partial
import os
from queue import Empty, SimpleQueue

from PyQt5.QtCore import QEvent, QRectF, QSignalBlocker, Qt, QTimer, QUrl
from PyQt5.QtGui import (QColor, QDesktopServices, QFont, QIcon, QLinearGradient, QPainter,
                         QKeySequence, QPainterPath, QPen, QPixmap, QTextBlockFormat, QTextCharFormat)
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
                             QFileDialog, QHBoxLayout, QInputDialog, QLabel, QMenu, QMessageBox,
                             QPushButton, QSlider, QStackedWidget, QSystemTrayIcon, QTextEdit,
                             QVBoxLayout, QWidget)

from . import app_meta as meta, diagnostics, update_checker
from .database import FILTER_GROUPS, RAW_APBM_DIR
from .hotkeys import DEFAULT_HOTKEYS, KEYS as KEY_CODES, normalize_hotkey, skip_with_toast
from .vision_engine import DesktopGameWindowCapture

CORE = (
    ("overlay_bigmap_enabled", "大地图点位实时投影"),
    ("overlay_minimap_gps_enabled", "小地图 GPS 实时领航"),
    ("minimap_lane_enabled", "星图航道"),
    ("star_compass_enabled", "周身星弧罗盘"),
    ("special_kibo_radar_enabled", "特殊奇波方向提示"),
    ("auto_verify_kibo_puzzle", "奇波解谜 / 挑战自动核销"),
    ("auto_verify_chest_wumi", "脚下停步核销宝箱 / 乌咪"),
    ("auto_verify_astraxiom", "路过无反应自动核销星律"),
    ("hide_done", "隐藏已完成点位"),
    ("show_routes", "显示内置扫图路线"),
)
KEYS = (("M", "自动跟图"), ("F6", "大地图画 GPS 线"), ("R", "重跑本线"),
        ("N", "新开独立路线"), ("Tab", "切换路线"), ("F8", "鼠标点选 / 筛选"),
        ("F9", "打开独立星图"))
TABS = ("总控开关", "大地图图层", "操作与热键", "关于与数据源", "快捷领航", "账号与窗口")
PANEL_INSET = 10
PANEL_WIDTH = 430
STARTUP_NOTES_DELAY_MS = 450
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
    item.setCursor(Qt.PointingHandCursor)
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


class HotkeyButton(QPushButton):
    """Capture one key chord and release it on Escape or loss of focus."""

    def __init__(self, hub, field):
        super().__init__()
        self.hub, self.field = hub, field
        self.setObjectName("record")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(170, 31)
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
        if event.type() != QEvent.KeyPress or not self.isChecked():
            return super().event(event)
        key = event.key()
        if event.isAutoRepeat() or key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_AltGr, Qt.Key_Meta):
            return True
        if key == Qt.Key_Escape:
            self.restore()
            return True
        mods = event.modifiers()
        keys = [name for flag, name in ((Qt.ControlModifier, "Ctrl"), (Qt.AltModifier, "Alt"),
                                         (Qt.ShiftModifier, "Shift")) if mods & flag]
        name = next((k for k, code in KEY_CODES.items() if code == event.nativeVirtualKey()), None)
        keys.append(name or QKeySequence(key).toString(QKeySequence.PortableText))
        try:
            if mods & (Qt.MetaModifier | Qt.KeypadModifier):
                raise ValueError("请使用主键盘和 Ctrl、Alt、Shift 修饰键")
            value = normalize_hotkey("+".join(keys))
            self.hub.db.update_filters(**{self.field: value})
            self.hub.key_hint.setText(f"{value} 已生效，切回游戏即可使用")
        except (ValueError, OSError) as error:
            self.hub.key_hint.setText(str(error))
        self.restore()
        self.hub.refresh()
        return True


def combo(name):
    widget = QComboBox()
    widget.setAccessibleName(name)
    widget.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    widget.setMinimumContentsLength(4)
    widget.setMinimumHeight(30)
    return widget


class Switch(QCheckBox):
    def __init__(self, name, large=False):
        super().__init__()
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(48 if large else 34, 26 if large else 20)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(QPen(GOLD if self.hasFocus() else QColor("#536575"), 1))
        p.setBrush(MINT if self.isChecked() else QColor("#283742"))
        p.drawRoundedRect(QRectF(1, 1, w - 2, h - 2), h/2, h/2)
        p.setBrush(QColor("#f3fffb") if self.isChecked() else QColor("#9aabb6"))
        p.setPen(Qt.NoPen)
        d = h - 8
        p.drawEllipse(QRectF(w-d-4 if self.isChecked() else 4, 4, d, d))


class DiagnosticCheck(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor("#102430"), 1.7))
            mid = self.height() // 2
            p.drawLine(3, mid, 6, mid + 3)
            p.drawLine(6, mid + 3, 12, mid - 3)


class TitleBar(QWidget):
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.drag = event.globalPos() - self.window().frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.LeftButton and getattr(self, "drag", None) is not None:
            self.window().move(event.globalPos() - self.drag)

    def mouseReleaseEvent(self, event):
        self.drag = None


STYLE = """
QWidget { font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif; font-size: 13px; color: #edf4f6; }
QCheckBox[diagnostic="true"] {color:#c8d9e3; spacing:7px; font-size:12px;}
QCheckBox[diagnostic="true"]::indicator {width:13px; height:13px; border:1px solid #698398; background:#1b2b39; border-radius:3px;}
QCheckBox[diagnostic="true"]::indicator:checked {background:#89c6e3; border-color:#89c6e3;}
QCheckBox[diagnostic="true"]::indicator:focus {border-color:#e5b85c;}
QLabel { background: transparent; }
QLabel#brand {font-size: 15px; font-weight: bold;}
QLabel#title {font-size: 18px; font-weight: bold;}
QLabel#section {font-size: 14px; font-weight: bold;}
QLabel#quiet {color: #b3c3cb; font-size: 12px;}
QLabel#gold {color: #e5bd72; font-size: 12px;}
QLabel#badge {background: #19352f; color: #a1ebd3; border: 1px solid #386254; border-radius: 11px; padding: 4px 9px; font-size: 12px;}
QFrame#rule {background: rgba(149,187,190,48);}
QFrame#row {background: rgba(35,50,60,218); border: 1px solid #3c515a; border-radius: 8px;}
QSlider#minimap_lane_opacity {background:transparent;}
QSlider#minimap_lane_opacity::groove:horizontal {height:4px; background:#425861; border-radius:2px;}
QSlider#minimap_lane_opacity::sub-page:horizontal {background:#66d7b9; border-radius:2px;}
QSlider#minimap_lane_opacity::handle:horizontal {width:10px; margin:-3px 0; border-radius:5px; background:#c0f6e8;}
QSlider#minimap_lane_opacity::handle:horizontal:focus {background:#f5d692;}
QFrame#sidebar {background: rgba(23,36,45,228); border-right: 1px solid #35464c;}
QLabel#signal {background: #1d3234; color:#c3ddb8; border:1px solid #3b5955; border-radius:5px; padding:3px 8px; font-size:12px;}
QLabel#cap {background: #283842; border: 1px solid #506169; border-bottom: 2px solid #435158; border-radius: 5px; padding: 2px 6px; font-size: 12px; font-family: "Segoe UI", sans-serif;}
QPushButton, QComboBox {color:#e2ecec; background:#23373c; border:1px solid #46605f; border-radius:6px; padding:3px 8px;}
QPushButton:hover, QComboBox:hover {background:#30464a; border-color:#67b9a5;}
QPushButton#record {font-family:"Segoe UI","Microsoft YaHei UI"; font-weight:bold; color:#abead8;}
QPushButton#record:checked, QPushButton#daily {background:#20473f; color:#a3ffdf; border-color:#55bc9f;}
QPushButton#daily:hover {background:#27594d;}
QPushButton#segment {padding:3px 5px; font-weight:bold; font-size:13px;}
QPushButton#segment:checked {color:#0f302b; background:#77e8c9;}
QLineEdit {background:#243944; border:1px solid #56716f; border-radius:4px; padding:4px;}
QInputDialog, QMessageBox, QDialog#release_dialog {background:#16232c;}
QTextEdit#notes_body {background:#111d25; color:#c8dce2; border:1px solid #2b424d; border-radius:10px; padding:12px 14px; font-size:13px; selection-background-color:#2b5952;}
QTextEdit#notes_body QScrollBar:vertical {background:transparent; width:6px; margin:6px 2px 6px 0; border:none;}
QTextEdit#notes_body QScrollBar::handle:vertical {background:rgba(126,168,178,96); border-radius:3px; min-height:28px;}
QTextEdit#notes_body QScrollBar::handle:vertical:hover {background:rgba(74,242,194,175);}
QTextEdit#notes_body QScrollBar::add-line:vertical, QTextEdit#notes_body QScrollBar::sub-line:vertical {height:0px; background:none; border:none;}
QTextEdit#notes_body QScrollBar::add-page:vertical, QTextEdit#notes_body QScrollBar::sub-page:vertical {background:none; border:none;}
QLabel#dialog_title {font-size:17px; font-weight:bold; color:#f1f8fa;}
QLabel#dialog_title_gold {font-size:17px; font-weight:bold; color:#f5d692;}
QPushButton#dialog_primary {background:#4af2c2; color:#0c2923; border:0; border-radius:6px; padding:6px 18px; font-weight:bold;}
QPushButton#dialog_primary:hover {background:#83ffda;}
QPushButton#dialog_secondary {color:#e2ecec; background:#23373c; border:1px solid #46605f; border-radius:6px; padding:6px 16px;}
QPushButton#dialog_secondary:hover {background:#30464a; border-color:#67b9a5;}
QPushButton#update, QPushButton#release {font-size:12px; padding:2px 7px; border-radius:9px;}
QPushButton#release {background:#433a28; border-color:#b8995b; color:#f5d692;}
QPushButton#release:hover {background:#594a30; border-color:#edd19a;}
QPushButton:focus, QComboBox:focus {border-color:#e5b85c;}
QPushButton:disabled {color:#86989e; background:#203036; border-color:#36464d;}
QPushButton#area {border-radius:13px; padding:3px 8px; color:#b9c8cd;}
QPushButton#area:checked {background:#25483f; border-color:#66c9ad; color:#aff7de; font-weight:bold;}
QPushButton#nav {text-align:left; background:transparent; border:0; border-left:3px solid transparent; border-radius:4px; padding:6px 9px; color:#b9c8cd; font-size:14px;}
QPushButton#nav:checked {background:#293d45; border-left:3px solid #4af2c2; color:#77f5ce; font-weight:bold;}
QPushButton#nav:hover {background:#263840;}
QPushButton#primary {background:#4af2c2; color:#0c2923; border:0; padding:11px; font-weight:bold;}
QPushButton#primary:hover {background:#83ffda;}
QPushButton#workshop {background:#233e46; color:#f4d898; border:1px solid #9e8451; padding:8px 10px; font-weight:bold;}
QPushButton#workshop:hover {background:#2f4f57; border-color:#e5bd72; color:#ffe7ad;}
QPushButton#chrome {background:transparent; border:0; font:17px "Segoe UI"; padding:2px;}
QPushButton#chrome:hover {background:#35474d;}
QPushButton#pin {background:transparent; border:1px solid transparent; border-radius:5px; font-size:12px; color:#9eb3bc; padding:2px 8px;}
QPushButton#pin:hover {background:#2a3c43; color:#e2ecec;}
QPushButton#pin:checked {background:#1d3e37; border-color:#4fb69a; color:#8ef7d8; font-weight:bold;}
QComboBox QAbstractItemView, QMenu {background:#1a2b34; color:#effafa; selection-background-color:#385752;}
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
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setModal(False)
        self.setStyleSheet(STYLE)
        self.resize(590, 555)
        self.setMinimumSize(480, 360)

        root = box(self, margins=(22, 18, 22, 18), spacing=10)
        self.title_label = label(heading, "dialog_title_gold" if mode == "update_available" else "dialog_title")
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setWordWrap(True)
        root.addWidget(self.title_label)

        self.subtitle_label = label(subtitle, "quiet")
        self.subtitle_label.setTextFormat(Qt.PlainText)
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
        self.content_edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.content_edit.setLineWrapMode(QTextEdit.WidgetWidth)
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
        header_fmt.setForeground(QColor("#7ef5d2"))
        header_font = QFont(self.content_edit.font())
        header_font.setPixelSize(14)
        header_font.setWeight(QFont.DemiBold)
        header_fmt.setFont(header_font)

        bullet_fmt = QTextCharFormat()
        bullet_fmt.setForeground(QColor("#4af2c2"))
        bullet_fmt.setFontWeight(QFont.Bold)

        lead_fmt = QTextCharFormat()
        lead_fmt.setForeground(QColor("#f1f8fa"))
        lead_fmt.setFontWeight(QFont.DemiBold)

        body_fmt = QTextCharFormat()
        body_fmt.setForeground(QColor("#b8ced6"))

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
            bfmt.setLineHeight(138, QTextBlockFormat.ProportionalHeight)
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

        cursor.movePosition(cursor.Start)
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
                 show_startup_notes=None):
        super().__init__(None, Qt.Window | Qt.FramelessWindowHint)
        self.db, self.engine, self.gps = db, engine, gps
        self.web_url = QUrl(f"http://127.0.0.1:{web_port}/")
        self.workshop_url = QUrl(f"http://127.0.0.1:{web_port}/?tab=workshop")
        self.gpu_info = gpu_info or (lambda: {})
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle(meta.APP_NAME)
        lumi = QPixmap(str(meta.STATIC_DIR / "assets" / "lumi_icon.png"))
        self.setWindowIcon(QIcon(lumi))
        self.resize(940, 580)
        self.setMinimumSize(860, 540)
        self.setStyleSheet(STYLE)
        self.background = QPixmap(str(meta.STATIC_DIR / "assets" / "sifria_bg.jpg"))
        self.switches, self.groups, self.counts = {}, {}, {}
        self.stats_area_id = None
        self.nav = []
        self.last_version = self.last_gps = -1
        self._opacity_revision = db.profile_revision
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
        self.startup_check.setTimerType(Qt.PreciseTimer)
        self.startup_check.timeout.connect(partial(self.check_update, automatic=True))
        self.startup_notes_timer = QTimer(self, singleShot=True, interval=STARTUP_NOTES_DELAY_MS)
        self.startup_notes_timer.timeout.connect(self._show_startup_release_notes)
        root = box(self, margins=(1, 1, 1, 1))
        bar = TitleBar()
        bar.setFixedHeight(30)
        top = box(bar, True, (14, 0, 6, 0), 8)
        top.addStretch()
        self.pin_btn = button("置顶", self.toggle_pin, "pin")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setToolTip("保持领航台窗口置顶（配合无边框窗口可随时在游戏上方操作）")
        self.pin_btn.setFixedHeight(22)
        top.addWidget(self.pin_btn, 0, Qt.AlignVCenter)
        for glyph, name, action in (("−", "最小化", self.showMinimized), ("×", "关闭", self.close)):
            control = button(glyph, action, "chrome")
            control.setAccessibleName(name)
            control.setToolTip(name)
            control.setFixedSize(42, 30)
            top.addWidget(control)
        root.addWidget(bar)
        root.addWidget(rule())
        body = box(horizontal=True)
        root.addLayout(body, 1)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(182)
        self.sidebar = sidebar
        side = box(sidebar, margins=(12, 18, 12, 12), spacing=5)
        brand = box(horizontal=True, spacing=6)
        icon = QLabel()
        icon.setFixedSize(34, 34)
        pixels = round(34 * max(2, self.devicePixelRatioF()))
        brand_pixmap = lumi.scaled(pixels, pixels, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        brand_pixmap.setDevicePixelRatio(pixels / 34)
        icon.setPixmap(brand_pixmap)
        brand.addWidget(icon)
        brand.addWidget(label(meta.APP_NAME, "brand"))
        side.addLayout(brand)
        side.addSpacing(10)
        self.badge = label("", "badge")
        side.addWidget(self.badge, 0, Qt.AlignLeft)
        side.addSpacing(13)
        self.pages = QStackedWidget()
        for idx, (name, glyph) in enumerate(zip(TABS, ("☷", "◇", "⌘", "ⓘ", "➤", "◎"))):
            nav = button(f"{glyph}    {name}", partial(self.select_tab, idx), "nav")
            nav.setAccessibleName(name)
            nav.setCheckable(True)
            nav.setFixedHeight(36)
            self.nav.append(nav)
        for idx in (0, 1, 4, 2, 5, 3):
            side.addWidget(self.nav[idx])
        side.addStretch()
        side.addWidget(rule())
        side.addSpacing(10)
        open_atlas = button("打开独立星图", lambda: QDesktopServices.openUrl(self.web_url), "primary")
        open_atlas.setToolTip("在浏览器打开高清大地图，支持自由缩放、单选预设分段和精细画 GPS 路线（F9）")
        side.addWidget(open_atlas)
        open_workshop = button("路线创意工坊 ↗", lambda: QDesktopServices.openUrl(self.workshop_url), "workshop")
        open_workshop.setToolTip("直达在线路线创意工坊，浏览热门社区扫图路线或上传分享自己的手绘路线")
        side.addWidget(open_workshop)
        body.addWidget(sidebar)
        main = box()
        body.addLayout(main, 1)
        main.addWidget(self.pages, 1)
        main.addWidget(rule())
        foot = box(horizontal=True, margins=(12, 0, 12, 0))
        foot.addWidget(label(f"作者：{meta.AUTHOR_NAME}  ·  免费开源严禁倒卖", "gold"))
        foot.addStretch()
        foot.addWidget(label(meta.DATA_SOURCE_SUMMARY, "quiet"))
        footer = QWidget()
        footer.setFixedHeight(32)
        footer.setLayout(foot)
        main.addWidget(footer)
        for build in (self.home_page, self.layer_page, self.help_page, self.about_page,
                      self.navigation_page, self.profile_page):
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
        if tray_enabled and QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            self.tray.setToolTip(meta.APP_NAME)
            self.tray_menu = QMenu(self)
            self.tray_menu.addAction("显示主控台", self.restore)
            self.tray_menu.addAction("打开独立星图", lambda: QDesktopServices.openUrl(self.web_url))
            self.tray_menu.addAction("路线创意工坊", lambda: QDesktopServices.openUrl(self.workshop_url))
            self.tray_menu.addSeparator()
            self.tray_menu.addAction("导出诊断日志", self.export_logs)
            self.tray_menu.addAction("打开日志目录", self.open_logs)
            self.tray_menu.addSeparator()
            self.tray_menu.addAction("退出领航台", QApplication.instance().quit)
            self.tray.setContextMenu(self.tray_menu)
            self.tray.activated.connect(lambda reason: self.restore() if reason == QSystemTrayIcon.Trigger else None)
            self.tray.show()

    @property
    def hotkeys(self):
        return getattr(self, "_launcher_filter", None)

    @hotkeys.setter
    def hotkeys(self, launcher_filter):
        # The existing launcher hands its native filter to the hub on the registering
        # Qt thread. Release only its legacy fourth slot before the event loop runs.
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

    def toggle_pin(self):
        pinned = self.pin_btn.isChecked()
        self.pin_btn.setText("已置顶" if pinned else "置顶")
        hwnd = int(self.winId())
        # HWND_TOPMOST (-1) / HWND_NOTOPMOST (-2) in-place without recreating the Qt window handle.
        insert_after = -1 if pinned else -2
        ctypes.windll.user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        path = QPainterPath()
        path.addRoundedRect(r, 12, 12)
        p.setClipPath(path)
        p.fillRect(r, QColor("#18252e"))
        scene = QRectF(self.pages.rect())
        scene.moveTopLeft(self.pages.mapTo(self, self.pages.rect().topLeft()))
        art_left = scene.left() + PANEL_INSET + PANEL_WIDTH
        if not self.background.isNull():
            # The two figures occupy the right half of the original landscape.
            # Fit that half into the space beyond the controls, preserving its aspect ratio.
            art_width = min((scene.right() - art_left) / .50,
                            scene.height() * self.background.width() / self.background.height())
            art_height = art_width * self.background.height() / self.background.width()
            dest = QRectF(art_left - .455 * art_width, scene.center().y() - art_height / 2,
                          art_width, art_height)
            p.save()
            p.setClipRect(scene, Qt.IntersectClip)
            p.drawPixmap(dest, self.background, QRectF(self.background.rect()))
            edge = QLinearGradient(0, dest.top(), 0, dest.bottom())
            for pos, opacity in ((0, 255), (.075, 0), (.90, 0), (1, 255)):
                edge.setColorAt(pos, QColor(24, 37, 46, opacity))
            p.fillRect(dest, edge)
            p.restore()
        grad = QLinearGradient(scene.left(), 0, art_left + 24, 0)
        for x, alpha in ((0, 251), (.77, 242), (.91, 215), (.956, 90), (1, 0)):
            grad.setColorAt(x, QColor(11, 23, 31, alpha))
        p.fillRect(scene, grad)
        p.setPen(QPen(QColor("#506166"), 1))
        p.drawPath(path)

    def select_tab(self, index):
        self.pages.setCurrentIndex(index)
        for i, nav in enumerate(self.nav):
            nav.setChecked(i == index)

    def panel(self):
        page = QWidget()
        layout = box(page, True, (PANEL_INSET, 14, 0, 10))
        pane = QWidget()
        pane.setFixedWidth(PANEL_WIDTH)
        layout.addWidget(pane)
        layout.addStretch()
        return page, box(pane, spacing=5)

    def home_page(self):
        page, col = self.panel()
        header = box(horizontal=True, spacing=10)
        status = box(spacing=8)
        self.heading = label("", "title")
        self.signal = label("", "signal")
        status.addWidget(self.heading)
        signals = box(horizontal=True, spacing=6)
        signals.addWidget(self.signal)
        self.update_chip = button("发现新版", self.open_update, "release")
        self.update_chip.hide()
        signals.addWidget(self.update_chip)
        signals.addStretch()
        status.addLayout(signals)
        header.addLayout(status, 1)
        master = box(spacing=4)
        master.addWidget(label("悬浮层总开关", "quiet"), 0, Qt.AlignRight)
        master.addWidget(self.make_switch("overlay_enabled", "一键暂停或恢复大地图与小地图悬浮层", True), 0, Qt.AlignRight)
        header.addLayout(master)
        col.addLayout(header)
        col.addSpacing(9)
        col.addWidget(rule())
        col.addSpacing(5)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)
        grid.setColumnMinimumWidth(0, 214)
        grid.setColumnStretch(2, 1)
        grid.addWidget(label("核心功能开关", "section"), 0, 0)
        grid.addWidget(rule(True), 0, 1, len(CORE) + 1, 1)
        grid.addWidget(label("快捷操作速查", "section"), 0, 2)
        for i, (key, title) in enumerate(CORE, 1):
            frame = QFrame()
            frame.setObjectName("row")
            if key == "minimap_lane_enabled":
                frame.setFixedHeight(46)
                card = box(frame, margins=(8, 1, 8, 2))
                line = box(horizontal=True, spacing=5)
                card.addLayout(line)
                controls = box(horizontal=True, spacing=7)
                controls.addWidget(label("透明度", "quiet"))
                self.lane_opacity_slider = slider = QSlider(Qt.Horizontal)
                slider.setObjectName("minimap_lane_opacity")
                slider.setAccessibleName("航道透明度")
                slider.setToolTip("航道虚线透明度（15%～100%）")
                slider.setRange(15, 100)
                slider.setPageStep(5)
                slider.setFixedHeight(16)
                self.lane_opacity_value = label("", "quiet")
                self.lane_opacity_value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.lane_opacity_value.setMinimumWidth(self.lane_opacity_value.fontMetrics().horizontalAdvance("100%") + 2)
                controls.addWidget(slider, 1)
                controls.addWidget(self.lane_opacity_value)
                card.addLayout(controls)
                slider.sliderPressed.connect(self._begin_opacity_drag)
                slider.sliderReleased.connect(self._end_opacity_drag)
                slider.valueChanged.connect(self._preview_opacity)
            else:
                frame.setFixedHeight(27)
                line = box(frame, True, (8, 0, 8, 0), 5)
            line.addWidget(label(title))
            line.addStretch()
            line.addWidget(self.make_switch(key, title))
            grid.addWidget(frame, i, 0)
        self.switches["special_kibo_radar_enabled"].setToolTip("定位稳定后显示奇波方向与距离，首次发现时轻声提醒")
        for i, (hotkey, hint) in enumerate(KEYS, 1):
            keys = box(horizontal=True, spacing=6)
            keys.addWidget(label(hotkey, "cap"), 0, Qt.AlignVCenter)
            keys.addWidget(label(hint))
            keys.addStretch()
            grid.addLayout(keys, i, 2)
        col.addLayout(grid)
        col.addSpacing(6)
        links = box(horizontal=True, spacing=7)
        links.addWidget(button("快捷领航路线  →", partial(self.select_tab, 4), "daily"), 1)
        links.addWidget(button("录制快捷键", partial(self.select_tab, 2)), 1)
        col.addLayout(links)
        col.addStretch()
        return page

    def _begin_opacity_drag(self):
        self._opacity_drag_revision = self._opacity_revision

    def _end_opacity_drag(self):
        self._opacity_drag_revision = None
        self.last_version = -1
        self.refresh()

    def _preview_opacity(self, percent):
        revision = self._opacity_drag_revision if self._opacity_drag_revision is not None else self._opacity_revision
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
            self.db.update_filters(**{key: value})
        except OSError as error:
            QMessageBox.warning(self, "存档写入失败", str(error))
        self.last_version = -1
        self.refresh()

    def layer_page(self):
        page, col = self.panel()
        col.setSpacing(4)
        heading = box(horizontal=True)
        heading.addWidget(label(TABS[1], "title"))
        heading.addStretch()
        heading.addWidget(label("含任务节点与可刷新点", "quiet"))
        col.addLayout(heading)
        areas = box(horizontal=True, spacing=5)
        for aid in (None, *self.db.pois_by_area):
            name = self.db.areas[aid].name if aid is not None else "全图三区"
            chip = button(name, partial(self.select_stats_area, aid), "area")
            chip.setCheckable(True)
            chip.setAutoExclusive(True)
            chip.setChecked(aid is None)
            chip.setFixedHeight(27)
            areas.addWidget(chip, 1)
        col.addLayout(areas)
        presets = box(horizontal=True, spacing=7)
        presets.addWidget(label("探索点位", "section"))
        presets.addStretch()
        presets.addWidget(button("核心探索", partial(self.set_option, "active_groups",
                                                     [g["id"] for g in FILTER_GROUPS if g["default_on"]])))
        presets.addWidget(button("全开", partial(self.set_option, "active_groups",
                                                 [g["id"] for g in FILTER_GROUPS if g["id"] != "capturable_kibo"])))
        presets.addWidget(button("全关", lambda: self.route_action(
            self.db.update_filters, active_groups=[], selected_kibo_species=[])))
        col.addLayout(presets)
        grid = QGridLayout()
        grid.setSpacing(4)
        grid.setContentsMargins(0, 0, 0, 0)
        slot = 0
        for group in FILTER_GROUPS:
            key = group["id"]
            card = QFrame()
            card.setObjectName("row")
            card.setFixedHeight(32)
            row = box(card, True, (6, 0, 6, 0), 4)
            icon = QLabel()
            asset = QPixmap(str(RAW_APBM_DIR / "maps/poi/icons" / group["icon"])).scaled(
                44, 44, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            asset.setDevicePixelRatio(2)
            icon.setPixmap(asset)
            row.addWidget(icon)
            if key == "capturable_kibo":
                row.addWidget(label("按物种显示奇波"))
                row.addStretch()
                span = 2
                slot += slot % 2
                self.kibo_status = label("未选", "quiet")
                self.kibo_reset = button("清空", partial(self.set_option, "selected_kibo_species", []))
                self.kibo_reset.setAccessibleName("重置奇波物种筛选")
                self.kibo_reset.setFixedHeight(23)
                self.kibo_pick = button("去挑选", lambda: QDesktopServices.openUrl(self.web_url))
                self.kibo_pick.setFixedHeight(23)
                row.addWidget(self.kibo_status)
                row.addWidget(self.kibo_reset)
                row.addWidget(self.kibo_pick)
            else:
                row.addWidget(label(group["label"]))
                row.addStretch()
                span = 1
                count = label("", "quiet")
                row.addWidget(count)
                toggle = Switch(group["label"])
                toggle.clicked.connect(partial(self.toggle_group, key))
                row.addWidget(toggle)
                self.groups[key], self.counts[key] = toggle, count
            grid.addWidget(card, slot // 2, slot % 2, 1, span)
            slot += span
        col.addLayout(grid)
        progress = box(horizontal=True, spacing=8)
        self.undo = button("撤销最近核销", self.undo_auto)
        progress.addWidget(self.undo, 1)
        self.reset_daily = button("重置每日宝箱", self.confirm_reset_daily)
        progress.addWidget(self.reset_daily, 1)
        progress.addWidget(button("重置全部进度", self.confirm_reset_progress), 1)
        col.addLayout(progress)
        col.addSpacing(3)
        col.addWidget(rule())
        routes = box(horizontal=True, spacing=10)
        routes.addWidget(label("GPS 独立路线", "section"))
        self.route_select = QComboBox()
        self.route_select.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.route_select.setAccessibleName("切换 GPS 路线")
        self.route_select.activated[int].connect(self.switch_route)
        routes.addWidget(self.route_select, 1)
        routes.addWidget(button("网页精细画线 ↗",
                                lambda: QDesktopServices.openUrl(self.web_url.resolved(QUrl("?guide=gps")))))
        col.addLayout(routes)
        actions = box(horizontal=True, spacing=8)
        self.restart = button("重跑本线", partial(self.route_action, self.gps.restart_route))
        self.delete = button("删除本线", self.confirm_delete)
        for btn in (self.restart, button("新开独立线", partial(self.route_action, self.gps.start_new_route)), self.delete):
            actions.addWidget(btn)
        col.addLayout(actions)
        col.addStretch()
        return page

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
        if QMessageBox.question(self, "删除本线", f"删除「{self.gps.get_snapshot().route_name}」的全部航点？",
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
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
        if QMessageBox.question(self, "重置每日宝箱", "仅清空当前账号三区的每日宝箱记录？其他进度将保留。",
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
            self.route_action(self.db.reset_daily_chests)

    def confirm_reset_progress(self):
        answer = QMessageBox.question(
            self, "重置全部进度", "清空当前账号全部区域的点位完成记录、未完成标记和核销历史？\n"
            "此操作无法撤销。图层设置、功能开关和 GPS 路线将保留。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer == QMessageBox.Yes:
            self.route_action(self.db.clear_all_progress)

    @staticmethod
    def article(col, heading, body):
        col.addWidget(label(heading, "section"))
        paragraph = label(body)
        paragraph.setWordWrap(True)
        paragraph.setStyleSheet("color: #c7d6da;")
        col.addWidget(paragraph)
        col.addSpacing(2)
        col.addWidget(rule())

    def help_page(self):
        page, col = self.panel()
        header = box(horizontal=True)
        header.addWidget(label(TABS[2], "title"))
        header.addStretch()
        self.reset_keys = button("恢复默认", self.restore_keys)
        header.addWidget(self.reset_keys)
        col.addLayout(header)
        self.key_hint = label("点击右侧按键开始录制，切回游戏立即生效", "quiet")
        self.key_hint.setWordWrap(True)
        col.addWidget(self.key_hint)
        self.key_buttons = {}
        for field, title in zip(DEFAULT_HOTKEYS, ("核销附近 30 米内最近点位", "撤销自动或快捷键核销", "跳过当前 GPS 检查点")):
            row = box(horizontal=True, spacing=8)
            row.addWidget(label(title))
            row.addStretch()
            widget = self.key_buttons[field] = HotkeyButton(self, field)
            widget.setAccessibleName(title)
            row.addWidget(widget)
            col.addLayout(row)
        col.addSpacing(4)
        col.addWidget(rule())
        for title, body in (
            ("推荐：网页独立星图画线更清晰", "按 F9 打开独立星图，按类型筛选点位、单选一条扫图分段或点击「画线」连点加站。切回游戏后，左上角小地图会用箭头实时领航。"),
            ("游戏大地图与快捷画线", "按 M 开图，按 F6 画线。左键加站、右键撤回，R 重跑、N 开新线、Tab 切线。F8 可点选或筛选，关图后恢复鼠标穿透。"),
            ("小地图核销与撤回", "核销时只查找已开启图层的未完成点位。撤销后，离开观测区前暂停对此点的自动核销。每日宝箱为随机刷新池，每天 04:00 仅随机刷出部分候选点。"),
        ):
            self.article(col, title, body)
        col.addStretch()
        return page

    def restore_keys(self):
        try:
            self.db.update_filters(**DEFAULT_HOTKEYS)
            self.key_hint.setText("三组快捷键已恢复默认")
        except OSError as error:
            self.key_hint.setText(str(error))
        self.refresh()

    def navigation_page(self):
        page, col = self.panel()
        col.setSpacing(8)
        header = box(horizontal=True)
        header.addWidget(label("快捷领航路线", "title"))
        header.addStretch()
        self.preset_area = combo("选择领航区域")
        self.preset_area.setFixedWidth(156)
        header.addWidget(self.preset_area)
        col.addLayout(header)
        self.preset_pages = QStackedWidget()
        self.preset_buttons = {}
        for aid, routes in self.db.routes_by_area.items():
            if not routes:
                continue
            self.preset_area.addItem(self.db.areas[aid].name, aid)
            panel = QWidget()
            group = box(panel, spacing=7)
            for index, route in sorted(enumerate(routes), key=lambda entry: not entry[1]["id"].startswith("daily_chest_")):
                strokes = route["strokes"]
                title = route["name"].split("（")[0].split("·")[-1].strip()
                daily = route["id"].startswith("daily_chest_")
                if len(strokes) > 1:
                    group.addWidget(label(title, "section"))
                grid = QGridLayout()
                grid.setContentsMargins(0, 0, 0, 0)
                grid.setSpacing(5)
                for i, stroke in enumerate(strokes):
                    text = str(stroke["label"] or i+1)
                    if daily:
                        text = f"每日宝箱候选  ·  {len(stroke['points_native'])} 站     →"
                    elif len(strokes) == 1:
                        text = title
                    elif len(strokes) <= 3:
                        text = text + " 号线"
                    key = (aid, index, i)
                    btn = button(text, partial(self.activate_preset, key), "daily" if daily else "segment")
                    btn.setToolTip(f"{route['name']} · {stroke['label']}")
                    btn.setAccessibleName(btn.toolTip())
                    btn.setFixedHeight(34 if daily else 29)
                    self.preset_buttons[key] = btn
                    grid.addWidget(btn, i // 8, i % 8)
                group.addLayout(grid)
            group.addStretch()
            self.preset_pages.addWidget(panel)
        self.preset_area.currentIndexChanged[int].connect(self.preset_pages.setCurrentIndex)
        col.addWidget(self.preset_pages, 1)
        col.addWidget(rule())
        self.current_route = label("", "signal")
        col.addWidget(self.current_route)
        actions = box(horizontal=True, spacing=8)
        self.skip = button("跳过本站", lambda: self.route_action(skip_with_toast, self.gps, self.engine))
        self.replay = button("重跑本线", partial(self.route_action, self.gps.restart_route))
        actions.addWidget(self.skip, 1)
        actions.addWidget(self.replay, 1)
        actions.addWidget(button("管理独立路线", partial(self.select_tab, 1)), 1)
        col.addLayout(actions)
        nav_tip = label("点选路线从第 1 站领航。每日宝箱为随机刷新池，每天 04:00 仅刷出部分点位，没刷直接路过即可。", "quiet")
        nav_tip.setWordWrap(True)
        col.addWidget(nav_tip)
        return page

    def activate_preset(self, key):
        def activate():
            state = self.gps.load_preset_route(*key)
            if self.engine:
                self.engine.push_toast("已开启领航", f"{state.route_name} · {len(state.waypoints)} 站", kind="gps_step")
        self.route_action(activate)

    def profile_page(self):
        page, col = self.panel()
        col.setSpacing(9)
        col.addWidget(label("账号档案", "title"))
        self.profile_select = combo("切换账号")
        self.profile_select.activated[int].connect(
            lambda idx: self.route_action(self.db.switch_profile, self.profile_select.itemData(idx)))
        col.addWidget(self.profile_select)
        manage = box(horizontal=True, spacing=7)
        self.create_account = button("新建", partial(self.edit_profile, False))
        self.rename_account = button("重命名", partial(self.edit_profile, True))
        self.delete_account = button("删除账号", self.delete_profile)
        for b in (self.create_account, self.rename_account, self.delete_account):
            manage.addWidget(b, 1)
        col.addLayout(manage)
        transfer = box(horizontal=True, spacing=7)
        self.export_account = button("导出当前档案", self.export_profile)
        self.import_account = button("导入档案…", self.import_profile)
        transfer.addWidget(self.export_account, 1)
        transfer.addWidget(self.import_account, 1)
        col.addLayout(transfer)
        self.profile_hint = label("各账号独立保存点位进度和设置。GPS 路线由本机账号共用。", "quiet")
        self.profile_hint.setWordWrap(True)
        col.addWidget(self.profile_hint)
        col.addSpacing(8)
        col.addWidget(rule())
        col.addSpacing(4)
        col.addWidget(label("目标窗口（原生 / 云游戏）", "section"))
        modes = box(horizontal=True, spacing=7)
        self.capture_mode = combo("窗口绑定模式")
        self.capture_mode.addItem("原生客户端 · 自动识别", "auto")
        self.capture_mode.addItem("云游戏 / 远程桌面 · 手动选择", "manual")
        self.capture_mode.activated[int].connect(self.select_mode)
        self.refresh_windows = button("刷新窗口", self.enumerate_windows)
        self.pick_fg_btn = button("3秒锁定前台", self.start_pick_foreground)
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
        tip = label("云游戏建议开启高清或 1080P，浏览器按 F11 全屏；全屏远程桌面可直接点「3秒锁定前台」。", "gold")
        tip.setWordWrap(True)
        col.addWidget(tip)
        col.addStretch()
        self._profile_items = self._capture_state = None
        self._pick_fg_remaining = 0
        self._pick_fg_timer = QTimer(self)
        self._pick_fg_timer.setInterval(1000)
        self._pick_fg_timer.timeout.connect(self._tick_pick_foreground)
        return page

    def edit_profile(self, rename):
        title = "重命名账号" if rename else "新建账号"
        value, ok = QInputDialog.getText(self, title, "账号名（最多 32 个字符）",
                                         text=self.profile_select.currentText() if rename else "")
        if ok:
            if rename:
                self.route_action(self.db.rename_profile, self.db.active_profile_id, value)
            else:
                self.route_action(self.db.create_profile, value)

    def delete_profile(self):
        if QMessageBox.question(self, "删除账号", f"确定删除「{self.profile_select.currentText()}」的进度和设置？",
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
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
        new = dialog.addButton("导入为新账号", QMessageBox.AcceptRole)
        overwrite = dialog.addButton("覆盖当前账号", QMessageBox.DestructiveRole)
        dialog.addButton(QMessageBox.Cancel)
        dialog.setDefaultButton(new)
        dialog.exec_()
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
            self.profile_hint.setText("各账号独立保存点位进度和设置。GPS 路线由本机账号共用。")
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
            self.capture_hint.setText("窗口关闭或同名窗口无法区分时，请刷新后重选。" if manual
                                      else "自动模式仅跟随本机原生游戏窗口。")

    def select_mode(self, idx):
        self._stop_pick_foreground()
        if idx == 0:
            self._capture_state = None
            self.last_version = -1
            self.route_action(partial(self.db.update_filters, capture_mode="auto", capture_target_hwnd=0,
                                      capture_target_title="", capture_target_class=""))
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
            self.window_select.setItemData(self.window_select.count()-1, caption, Qt.ToolTipRole)
        self.capture_hint.setText("请选择游戏或远程桌面窗口（已最小化的全屏窗口也可直接选，切回画面即生效）。"
                                  if self.window_select.count() > 1
                                  else "暂无可用窗口，请先打开目标窗口后刷新，或点击「3秒锁定前台」。")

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
        self.route_action(partial(self.db.update_filters, capture_mode="manual", capture_target_hwnd=item["hwnd"],
                                  capture_target_title=item["title"], capture_target_class=item["class_name"]))
        if self.engine is not None:
            self.engine.push_toast("已锁定目标窗口", item["title"], kind="info")
        self.capture_hint.setText(f"已锁定窗口：{item['title']}")

    def bind_window(self, idx):
        self._stop_pick_foreground()
        item = self.window_select.itemData(idx)
        if item:
            self._capture_state = None
            self.last_version = -1
            self.route_action(partial(self.db.update_filters, capture_mode="manual", capture_target_hwnd=item["hwnd"],
                                      capture_target_title=item["title"], capture_target_class=item["class_name"]))

    def about_page(self):
        page, col = self.panel()
        col.setSpacing(3)
        title = box(horizontal=True, spacing=6)
        title.addWidget(label(TABS[3], "title"))
        title.addStretch()
        self.update_feedback = label("", "quiet")
        title.addWidget(self.update_feedback)
        col.addLayout(title)
        version = box(horizontal=True, spacing=5)
        self.version_label = label(f"{meta.APP_NAME} {meta.APP_VERSION}", "quiet")
        self.version_label.setToolTip(f"引擎 {meta.ENGINE_VERSION}")
        version.addWidget(self.version_label)
        version.addStretch()
        self.changelog_btn = button("更新日志", self.show_release_notes, "update")
        version.addWidget(self.changelog_btn)
        self.update_btn = button("检查更新", self.check_update, "update")
        version.addWidget(self.update_btn)
        col.addLayout(version)
        col.addWidget(rule())
        col.addWidget(label("作者与交流", "section"))
        col.addWidget(label(f"{meta.AUTHOR_NAME}  ·  {meta.QQ_GROUP_NAME}", "quiet"))
        actions = box(horizontal=True, spacing=8)
        actions.addWidget(button("访问 B 站主页", lambda: QDesktopServices.openUrl(QUrl(meta.RELEASE_URL))), 1)
        self._copy_qq_btn = button(f"复制群号 {meta.QQ_GROUP_NUMBER}", self._copy_qq_group)
        actions.addWidget(self._copy_qq_btn, 1)
        col.addLayout(actions)
        col.addSpacing(3)
        col.addWidget(rule())
        col.addWidget(label("免费与防倒卖声明", "section"))
        warn = label(meta.ANTI_RESALE_NOTICE)
        warn.setWordWrap(True)
        warn.setStyleSheet("color: #f7d486; font-weight: bold;")
        col.addWidget(warn)
        col.addWidget(rule())
        self.article(col, "地图与数据源", meta.DATA_SOURCE_DETAIL)
        self.article(col, "本机视觉识别", meta.CAPTURE_DETAIL)
        col.addWidget(label("故障诊断与日志", "section"))
        choices = box(horizontal=True, spacing=5)
        for key, title in (("debug_verbose_log", "详细调试日志（排障用）"),
                           ("debug_attach_crops", "导出附带脱敏识别小图"),
                           ("auto_check_update", "启动时检查更新")):
            check = DiagnosticCheck(title)
            check.setProperty("diagnostic", True)
            check.setObjectName(key)
            check.setCursor(Qt.PointingHandCursor)
            check.clicked.connect(partial(self.set_option, key))
            self.switches[key] = check
            choices.addWidget(check)
        self.switches["auto_check_update"].setToolTip(
            "启动后仅向轻量版本检查服务发送版本号和本机随机匿名编号，用于提示新版本。取消勾选即关闭更新检查。")
        col.addLayout(choices)
        logs = box(horizontal=True, spacing=8)
        self.export_btn = button("导出诊断日志", self.export_logs)
        logs.addWidget(self.export_btn, 1)
        logs.addWidget(button("打开日志目录", self.open_logs), 1)
        col.addLayout(logs)
        col.addStretch()
        return page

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
            self.update_btn.setText(self.update_btn.fontMetrics().elidedText(caption, Qt.ElideRight, text_width))
            self.update_btn.setObjectName("release")
            self.update_btn.setToolTip(caption)
            self.update_btn.style().polish(self.update_btn)
            self.update_chip.setToolTip(caption)
            self.update_chip.show()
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
                self._opacity_revision = self.db.profile_revision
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
                toggle.setChecked(filters[key])
            if not self.db.auto_check_update:
                self.startup_check.stop()
                self.update_results = SimpleQueue()
                self.update_busy = self.update_manual = False
                self.download_url = ""
                self.available_version = ""
                self.available_changelog = ""
                if self.release_dialog is not None and self.release_dialog.mode == "update_available":
                    self.release_dialog.close()
                self.update_chip.hide()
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
            self.restart.setEnabled(bool(gps.waypoints))
            self.skip.setEnabled(gps.active)
            self.replay.setEnabled(bool(gps.waypoints))
            count = len(gps.waypoints)
            status = "已完成" if gps.completed else f"第 {gps.active_idx+1}/{count} 站"
            text = f"{gps.route_name}    ·    {status}" if count else "尚未领航，选择上方路线即可出发"
            self.current_route.setText(self.current_route.fontMetrics().elidedText(text, Qt.ElideMiddle, PANEL_WIDTH-22))
            self.current_route.setToolTip(text)
            self.delete.setEnabled(bool(gps.waypoints))
            self.last_gps = gps.gps_version
        snap = self.engine.get_snapshot() if self.engine else None
        info = self.gpu_info()
        bound = bool(snap and snap.window_found)
        locked = bound and (snap.big_map_view is not None or snap.player_known)
        self.badge.setText("●  桌面直连 · 165Hz 锁相" if bound else "◌  等待游戏窗口")
        self.heading.setText("桌面模式已就绪 · 自动绑定游戏窗口")
        if self.db.capture_mode == "manual":
            self.badge.setText("●  云游戏 · 已绑定" if bound else "◌  等待目标窗口")
            self.heading.setText("云游戏 · 手动绑定目标窗口")
        self.signal.setText("D3D11  ·  目标 165 Hz")
        if not self.db.overlay_enabled:
            self.heading.setText("游戏内悬浮层已暂停")
            self.signal.setText("重新开启总开关即可恢复跟随")
        elif info.get("error"):
            self.signal.setText("显卡叠加层启动失败 · 可继续使用独立星图")
            self.signal.setToolTip(str(info["error"]))
        elif locked:
            fps = info.get("fps", 0)
            self.heading.setText("已锁定：" + snap.active_area_name + (f" ({fps:.0f} FPS)" if fps else ""))
            self.signal.setText("云游戏 · 正在跟随目标窗口" if self.db.capture_mode == "manual"
                                else "桌面直连 · 正在跟随游戏画面")
        elif bound:
            self.signal.setText("已绑定游戏窗口 · 正在识别地图")
