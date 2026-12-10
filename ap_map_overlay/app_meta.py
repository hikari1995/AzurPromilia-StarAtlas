"""Player-facing release identity and paths shared by the desktop and local atlas."""
from pathlib import Path
import sys

APP_NAME = "蓝色星原领航台"
APP_SHORT_NAME = "星图"
APP_VERSION = "v1.0.1"
ENGINE_VERSION = "1.0-d3d11-165hz-desktop"

# Author & community metadata
AUTHOR_NAME = "天之圣杯hikari"
RELEASE_URL = "https://space.bilibili.com/587247"
HOMEPAGE_PLACEHOLDER = "https://space.bilibili.com/587247"
QQ_GROUP_NAME = "星图交流群"
QQ_GROUP_NUMBER = "535714492"
QQ_GROUP = f"{QQ_GROUP_NAME}（{QQ_GROUP_NUMBER}）"
ANTI_RESALE_NOTICE = "本工具完全免费开源，严禁任何形式的倒卖与付费打包；如果你是花钱买的，请立即退款并举报！"

OVERLAY_TITLE = f"{APP_SHORT_NAME} v1.0 · 桌面165Hz"
DATA_SOURCE_SUMMARY = "离线数据源自开源社区共享地图数据 · 纯本地零侵入视觉识别"
DATA_SOURCE_DETAIL = (
    "内置地图与探索点位源自开源社区共享数据，涵盖新芽山谷、弗利斯城邦与夏露露村三大区域点位、"
    "首领立绘与常用扫图路线。所有地图、图标与探索进度均在本机离线保存与使用。"
)
CAPTURE_DETAIL = "通过 Windows Graphics Capture 采集游戏窗口，使用 D3D11 在透明窗口绘制图层。纯视觉识别，零进程注入、零内存读写。"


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
