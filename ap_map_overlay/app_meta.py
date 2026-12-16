"""Player-facing release identity and paths shared by the desktop and local atlas."""
from pathlib import Path
import sys

APP_NAME = "蓝色星原领航台"
APP_SHORT_NAME = "星图"
APP_VERSION = "v1.2.0"
ENGINE_VERSION = "1.0-d3d11-165hz-desktop"
BUILD_TAG = "v1.2.0-pyqt6"

# Author & community metadata
AUTHOR_NAME = "天之圣杯hikari"
RELEASE_URL = "https://space.bilibili.com/587247"
HOMEPAGE_PLACEHOLDER = "https://space.bilibili.com/587247"
QQ_GROUP_NAME = "星图交流群"
QQ_GROUP_NUMBER = "535714492"
QQ_GROUP = f"{QQ_GROUP_NAME}（{QQ_GROUP_NUMBER}）"
ANTI_RESALE_NOTICE = "本工具完全免费开源，严禁任何形式的倒卖与付费打包；如果你是花钱买的，请立即退款并举报！"

OVERLAY_TITLE = f"{APP_SHORT_NAME} v1.2 · 桌面165Hz"
DATA_SOURCE_SUMMARY = "离线数据源自开源社区共享地图数据 · 纯本地零侵入视觉识别"
DATA_SOURCE_DETAIL = (
    "内置地图与探索点位源自开源社区共享数据，涵盖新芽山谷、弗利斯城邦与夏露露村三大区域点位、"
    "首领立绘与常用扫图路线。所有地图、图标与探索进度均在本机离线保存与使用。"
)
CAPTURE_DETAIL = (
    "Windows 11 优先用 WGC 采集游戏窗口。Windows 10 前台用 DXGI 采集游戏区域，后台用 PrintWindow 读取窗口画面。"
    "图层由 D3D11 绘制，零进程注入、零内存读写。"
)

RELEASE_NOTES: tuple[dict[str, object], ...] = (
    {
        "version": "v1.2.0",
        "date": "2026-12-16",
        "title": "路线编辑增强、扫图足迹与 PyQt6 架构升级",
        "items": (
            "七页签主控台与网页悬浮设置抽屉：桌面主控台升级为七页签清晰分区，网页星图新增侧滑悬浮设置抽屉，三端同步显示高可见度新版提醒。",
            "路线编辑与工坊管理全面增强：支持任意路线一键反向、改名与单点拖拽插删、传送断点分段合集、50m/80m/100m 探测范围调节，以及工坊作者自主更新与删除。",
            "扫图足迹、自由跟跑罗盘与静默纯净模式：大地图半透明记录本趟扫图轨迹与特殊奇波发现点；支持精准踩点/宽松过站/自由底线三种跟跑与罗盘微调；新增静默模式隐藏顶部状态提示条。",
            "采集物原版图标与全图点位深度清洗：采集物升级为按种类原版图标并支持「单个点位 / 密集片区」双模式；清洗剔除内部相机脏点、补齐典籍信件阅读物，奇波雷达升级柔和星铃音并消除骑乘误报。",
            "PyQt6 架构升级与 Win10/Win11 稳定性加固：全面升级 PyQt6 根治 Intel 核显 D3D9on12 启动闪退，支持浏览器主控自动兜底、单实例防多开，并修复 Win10/Win11 全屏置顶与 165Hz 跨带隐藏掉底。",
        ),
    },
    {
        "version": "v1.1.1",
        "date": "2026-12-11",
        "title": "Win11 无边框全屏修复与罗盘序号显示",
        "items": (
            "Win11 前台隐身修复：修复 Windows 11 无边框全屏与隐藏辅助窗口误触发前台遮罩隐身的问题，游戏切屏与前台显示更稳固。",
            "星弧罗盘显示站号：周身星弧罗盘同步显示当前 GPS 检查点序号与距离，跑图一眼对应站号更直观。",
        ),
    },
    {
        "version": "v1.1.0",
        "date": "2026-12-10",
        "title": "奇波图鉴、星弧罗盘与路线工坊大更新",
        "items": (
            "149 种像素奇波图鉴：独立星图支持按物种勾选筛选，游戏大地图同步显示像素小人、名称数量与锚点引线。",
            "165Hz 星弧罗盘与奇波雷达：角色周身星弧实时指路，自动识别小地图内及边缘稀有奇波并轻声提醒。",
            "星图航道与返航标：小地图显示 40 米航道虚线、偏航琥珀返航标与幽灵站号，主控台可调 15%～100% 透明度。",
            "在线路线创意工坊：侧边栏与托盘新增「路线创意工坊 ↗」直达入口，按需联网浏览、一键载入或分享手绘路线。",
            "自定义热键与多账号：支持自由改绑热键，新增 Alt+E 核销 30 米最近点与 Alt+N 跳站；支持多账号独立进度及 JSON 导入导出。",
            "每日宝箱与 Win11 优化：新增每日宝箱独立分组与三区候选路线、窗口置顶/手动选窗；重构 Win11 采集链路，解决高分双屏切屏隐身问题。",
        ),
    },
    {
        "version": "v1.0.1",
        "date": "2026-12-09",
        "title": "首个公开稳定版",
        "items": (
            "提供大地图点位实时投影、小地图 GPS 实时领航与奇波/宝箱/星律自动核销，纯本地视觉识别零侵入。",
            "内置新芽山谷、弗利斯城邦与夏露露村离线地图、首领立绘与常用扫图路线，按 F9 可打开独立网页星图。",
            "主控台支持按区域统计探索进度、一键导出脱敏诊断日志包与轻量版本更新检查。",
        ),
    },
)


def _norm_version(version: str) -> str:
    return version.strip().lstrip("vV") if isinstance(version, str) else ""


def get_release_note(version: str = APP_VERSION) -> dict[str, object] | None:
    target = _norm_version(version)
    if not target:
        return None
    for entry in RELEASE_NOTES:
        if _norm_version(str(entry.get("version", ""))) == target:
            return entry
    return None


def format_release_notes(*, version: str | None = None, include_header: bool = True) -> str:
    entries = (get_release_note(version),) if version else RELEASE_NOTES
    blocks: list[str] = []
    for entry in entries:
        if not entry:
            continue
        lines: list[str] = []
        if include_header:
            ver = str(entry.get("version", "")).strip()
            date = str(entry.get("date", "")).strip()
            title = str(entry.get("title", "")).strip()
            header = ver
            if date:
                header = f"{header}（{date}）"
            if title:
                header = f"{header} · {title}"
            lines.append(header)
        for item in entry.get("items", ()):
            text = str(item).strip()
            if text:
                lines.append(f"• {text}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def resource_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parents[1]


def state_dir() -> Path:
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else resource_root()
    return base / "state"


def metadata() -> dict[str, str]:
    return dict(
        app_name=APP_NAME,
        app_short_name=APP_SHORT_NAME,
        app_version=APP_VERSION,
        engine_version=ENGINE_VERSION,
        author_name=AUTHOR_NAME,
        release_url=RELEASE_URL,
        qq_group=QQ_GROUP,
        anti_resale_notice=ANTI_RESALE_NOTICE,
        data_source_summary=DATA_SOURCE_SUMMARY,
        data_source_detail=DATA_SOURCE_DETAIL,
        capture_detail=CAPTURE_DETAIL,
    )


STATIC_DIR = resource_root() / "ap_map_overlay" / "static"
