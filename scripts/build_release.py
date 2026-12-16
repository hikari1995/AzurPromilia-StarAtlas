"""Check and build the Windows portable release using an explicit public asset manifest."""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ap_map_overlay.app_meta import APP_NAME, APP_VERSION
from ap_map_overlay.database import AREA_KEY_TO_ID, BOSS_PORTRAIT_ICONS, FILTER_GROUPS, MapDatabase
from ap_map_overlay.workshop_client import service_url

RAW = Path("raw_apbm")
ICONS = RAW / "maps/poi/icons"
STATIC = Path("ap_map_overlay/static")
KIBO_PIXELS = STATIC / "assets/kibo_pixels"
COLLECT_ICONS = STATIC / "assets/collect_icons"
STATIC_MODULES = STATIC / "modules"
README = "README_发布说明.txt"
POI_COUNT = 12239
PRIVATE_DIRS = {"ops_cloudflare", "state", "logs", "design_reference"}
PRIVATE_MARKERS = ("ops_cloudflare", "admin_key", "private_secret_")
PRIVATE_BYTES = tuple(s.encode(enc) for s in PRIVATE_MARKERS for enc in ("ascii", "utf-16-le", "utf-16-be"))


SUPPORTED_QT_MINOR_PREFIX = "6.12."
WIN10_SUPPORTED_OS_GUID = b"8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a"


def verify_qt6_runtime():
    from PyQt6.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

    if not str(QT_VERSION_STR).startswith(SUPPORTED_QT_MINOR_PREFIX):
        raise ValueError(
            f"构建环境 Qt 版本为 {QT_VERSION_STR}，未匹配已验证零 D3D9 探测的 {SUPPORTED_QT_MINOR_PREFIX}x 基线；"
            "升级 Qt 次版本前须先实跑 tests/test_diagnostics.py 的真 Windows 平台 IAT 计数测试。"
        )
    return {"qt_version": str(QT_VERSION_STR), "pyqt_version": str(PYQT_VERSION_STR)}


def kibo_pixel_files():
    folder = ROOT / KIBO_PIXELS
    manifest_path = folder / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("发布资源缺少奇波像素图鉴 manifest.json")
    files = {KIBO_PIXELS / p.name for p in folder.glob("*.png") if p.is_file()}
    catalog = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in catalog.values():
        if entry.get("is_pixel") and KIBO_PIXELS / entry["file"] not in files:
            raise ValueError(f"奇波图鉴引用了缺失的像素图：{entry['file']}")
    return files | {KIBO_PIXELS / "manifest.json"}


def collect_icon_files():
    folder = ROOT / COLLECT_ICONS
    manifest_path = folder / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("发布资源缺少采集物图鉴 manifest.json")
    files = {COLLECT_ICONS / p.name for p in folder.glob("*.png") if p.is_file()}
    catalog = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in catalog.values():
        if entry.get("file") and COLLECT_ICONS / entry["file"] not in files:
            raise ValueError(f"采集物图鉴引用了缺失的图标：{entry['file']}")
    return files | {COLLECT_ICONS / "manifest.json"}


def static_module_files():
    folder = ROOT / STATIC_MODULES
    if not folder.is_dir():
        return set()
    return {
        STATIC_MODULES / p.name
        for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in {".js", ".css"}
    }


def manifest():
    files = {STATIC / name for name in ("app.js", "style.css", "index.html", "assets/sifria_bg.jpg",
                                        "assets/lumi_icon.png", "assets/lumi_icon.ico", "assets/special_kibo_compass.png",
                                        "assets/rare_kibo_egg_template.png")}
    files.update(kibo_pixel_files())
    files.update(collect_icon_files())
    files.update(static_module_files())
    files.update(RAW / "assets" / name for name in ("app.ico", "app.png", "game_boundary.json", "special_kibo_minimap.png"))
    files.add(RAW / "maps/poi/region-exploration-data.js")
    files.add(RAW / "maps/native/tex_minimap_200000.webp")
    # Keep the visual reference for the player home in addition to the three POI regions.
    for name in ("map.json", "reference.jpg"):
        files.add(Path("native_atlas/701001") / name)
    for key, aid in AREA_KEY_TO_ID.items():
        for name in ("map.json", "reference.jpg"):
            files.add(Path("native_atlas") / str(aid) / name)
        files.add(RAW / f"maps/poi/tc-{aid}.js")
        for scale in ("d2", "d8"):
            files.add(RAW / f"maps/cache/{key}_z7_{scale}.png")
    for route in ("fls-1-full", "fls-2-mini", "fls-3-boss", "xysg-1-full", "xysg-2-mini", "xysg-3-boss", "xysg-4-butterfly-bat"):
        files.add(RAW / f"assets/routes/gzhzr-{route}.apbroute.json")

    with tempfile.TemporaryDirectory(prefix="atlas-release-") as temp:
        db = MapDatabase(state_file=Path(temp) / "user_progress.json")
        rows = [poi for region in db.pois_by_area.values() for poi in region]
        portraits = {p.icon_rel for p in rows if p.category == "boss"}
        if (len(rows), len(portraits), sum(map(len, db.routes_by_area.values()))) != (POI_COUNT, 27, 7):
            raise ValueError("点位、首领立绘或路线数量不符")
        icons = {p.icon_rel for p in rows} | {g["icon"] for g in FILTER_GROUPS} | set(BOSS_PORTRAIT_ICONS.values())
        icons.update(("game/mapnode_boss_sjbg.png", "game/mapnode_godboss_02.png", "game/mapnode_boss_02.png",
                      "kibo-puzzle.png", "check.png"))
        # Include the companion atlas' static icon vocabulary as well as dynamically resolved POI icons.
        for icon in (ROOT / ICONS).rglob("*"):
            if icon.suffix.lower() in {".png", ".svg"}:
                icons.add(icon.relative_to(ROOT / ICONS).as_posix())
        files.update(ICONS / icon for icon in icons)
    # Development worktrees share the read-only raw asset tree via a junction.
    raw_root = (ROOT / RAW).resolve()
    for path in [*files, Path(README), Path("run_overlay.py")]:
        check_public_name(path)
        source = ROOT / path
        allowed_root = raw_root if path.is_relative_to(RAW) else ROOT
        if not source.resolve().is_relative_to(allowed_root) or not source.is_file() or source.stat().st_size == 0:
            raise ValueError(f"发布资源缺失或无效：{path}")
    return sorted(files)


def check_public_name(name):
    name = str(name).casefold().replace("\\", "/")
    if PRIVATE_DIRS.intersection(name.split("/")) or any(marker in name for marker in PRIVATE_MARKERS):
        raise ValueError("发布目录或归档含有私密路径（已隐藏文件名）")


def check_public_bytes(data):
    data = data.lower()
    if any(marker in data for marker in PRIVATE_BYTES):
        raise ValueError("发布内容含有私密标记（已隐藏内容）")


def verify_isolation(dest):
    if dest.is_symlink() or dest.is_junction() or not dest.is_dir():
        raise ValueError("发布路径无效")
    for path in dest.rglob("*"):
        check_public_name(path.relative_to(dest))
        if path.is_symlink() or path.is_junction():
            raise ValueError("发布目录含有外部链接")
        if path.is_file():
            check_public_bytes(path.read_bytes())
            if path.suffix.lower() == ".zip":
                with zipfile.ZipFile(path) as archive:
                    for entry in archive.infolist():
                        check_public_name(entry.filename)
                        check_public_bytes(archive.read(entry))
    # PyInstaller compresses both the entry script and the collected Python modules.
    exe_path = dest / (APP_NAME + ".exe")
    if exe_path.is_file():
        try:
            from PyInstaller.archive.readers import CArchiveReader
        except ImportError:
            return
        archive = CArchiveReader(str(exe_path))
        for name in archive.toc:
            check_public_name(name)
            if name.lower().endswith(".pyz"):
                modules = archive.open_embedded_archive(name)
                for module in modules.toc:
                    check_public_name(module)
                    check_public_bytes(modules.extract(module, raw=True) or b"")
            else:
                check_public_bytes(archive.extract(name))


def validate_release(dest, files):
    import pefile

    exe = dest / (APP_NAME + ".exe")
    verify_isolation(dest)
    entries = list(dest.rglob("*"))
    if sum(not path.is_relative_to(KIBO_PIXELS) and not path.is_relative_to(COLLECT_ICONS)
           and not path.is_relative_to(STATIC_MODULES) for path in files) != 125:
        raise ValueError("基础离线资源应为 125 份")
    for rel in files:
        if (ROOT / rel).read_bytes() != (dest / "_internal" / rel).read_bytes():
            raise ValueError(f"离线资源校验失败：{rel}")
    if (ROOT / README).read_bytes() != (dest / README).read_bytes():
        raise ValueError("发布说明与源码不一致")

    # Compare the PE's actual RT_GROUP_ICON and RT_ICON payloads with the Lumi ICO.
    ico = (ROOT / STATIC / "assets/lumi_icon.ico").read_bytes()
    expected = {}
    for n in range(struct.unpack_from("<H", ico, 4)[0]):
        w, h, _, _, _, _, size, offset = struct.unpack_from("<BBBBHHII", ico, 6 + n*16)
        expected[w or 256, h or 256] = ico[offset:offset+size]
    manifest_admin_ok = False
    manifest_win10_guid_ok = False
    with pefile.PE(str(exe), fast_load=True) as pe:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        resources = {entry.id: entry.directory.entries for entry in pe.DIRECTORY_ENTRY_RESOURCE.entries}
        def payload(entry):
            data = entry.directory.entries[0].data.struct
            return pe.get_data(data.OffsetToData, data.Size)
        images = {entry.id: payload(entry) for entry in resources[3]}
        group, = resources[14]
        group = payload(group)
        if 24 in resources:
            manifests = [payload(entry) for entry in resources[24]]
            manifest_admin_ok = any(b"requireAdministrator" in m for m in manifests)
            manifest_win10_guid_ok = any(WIN10_SUPPORTED_OS_GUID in m.lower() for m in manifests)
        actual = {}
        for n in range(struct.unpack_from("<H", group, 4)[0]):
            w, h, _, _, _, _, _, image_id = struct.unpack_from("<BBBBHHIH", group, 6+n*14)
            actual[w or 256, h or 256] = images[image_id]
    if not manifest_admin_ok:
        raise ValueError("可执行文件缺少 requireAdministrator 管理员清单，将导致管理员游戏内 F6 / F8 热键被 UIPI 拦截")
    if not manifest_win10_guid_ok:
        raise ValueError("可执行文件缺少 Win10/11 supportedOS 清单 GUID，将触发系统旧版兼容层降级")
    internal_names = [p.name.lower() for p in (dest / "_internal").rglob("*") if p.is_file()]
    if any("pyqt5" in n or "qt5core" in n or "qt5widgets" in n for n in internal_names):
        raise ValueError("发布目录混入了旧版 PyQt5 / Qt5 运行库文件")
    if "qwindows.dll" not in internal_names:
        raise ValueError("发布目录缺少 Qt6 Windows 平台插件 qwindows.dll")
    sizes = [16, 24, 32, 48, 64, 128, 256]
    if actual != expected or set(actual) != {(n, n) for n in sizes}:
        raise ValueError("可执行文件的露米图标与七档源图不符")
    return dict(file_count=sum(p.is_file() for p in entries),
                bytes=sum(p.stat().st_size for p in entries if p.is_file()),
                assets_verified=len(files), embedded_lumi_icon_sizes=sizes, private_content_verified=True,
                exe_sha256=hashlib.sha256(exe.read_bytes()).hexdigest())


def workshop_hook(work):
    """Inject deployment settings only into this build's temporary hook."""
    url = service_url(os.environ.get("AP_WORKSHOP_API_URL"), os.environ.get("AP_UPDATE_CHECK_URL"))
    if not url:
        return []
    hook = work / "workshop_runtime.py"
    hook.write_text(f"from ap_map_overlay import workshop_client\nworkshop_client.WORKSHOP_API_URL = {url!r}\n",
                    encoding="utf-8")
    return ["--runtime-hook", str(hook)]


def main():
    parser = argparse.ArgumentParser(description=f"构建 {APP_NAME} {APP_VERSION}")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--replace", action="store_true", help="校验新包后替换旧的纯发布目录")
    args = parser.parse_args()
    qt_runtime = verify_qt6_runtime()
    files = manifest()
    dest = ROOT / "dist" / APP_NAME
    if args.check and dest.exists():
        verify_isolation(dest)
    print(json.dumps({"app": APP_NAME, "version": APP_VERSION, **qt_runtime, "resource_count": len(files),
                      "release_isolation_verified": bool(args.check and dest.exists()),
                      "areas": list(AREA_KEY_TO_ID.values()), "pois": POI_COUNT, "boss_portraits": 27,
                      "routes": 7, "resources": [p.as_posix() for p in files]}, ensure_ascii=False))
    if args.check:
        return
    if dest.exists() and not args.replace:
        raise SystemExit(f"输出目录已存在，使用 --replace 可重新编译：{dest}")
    dest.parent.mkdir(exist_ok=True)
    if dest.exists():
        if dest.resolve() != dest or {p.name for p in dest.iterdir()} != {APP_NAME+".exe", README, "_internal"}:
            raise SystemExit("目标目录包含非发布内容，已保留原目录")
        if any(p.is_symlink() or p.is_junction() or p.name.casefold() in PRIVATE_DIRS
               for p in dest.rglob("*")):
            raise SystemExit("目标目录包含运行数据或链接，已保留原目录")
    work = dest.parent / f".atlas-build-{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=False)
    try:
        stage = work / "release" / APP_NAME
        cmd = [sys.executable, "-m", "PyInstaller", "--onedir", "--windowed", "--noupx", "--uac-admin", "--name", APP_NAME,
               "--workpath", str(work / "work"), "--specpath", str(work),
               "--distpath", str(stage.parent), "--icon", str(ROOT / STATIC / "assets/lumi_icon.ico"),
               "--collect-submodules", "uvicorn", "--exclude-module", "PyQt5",
               "--exclude-module", "tests", "--exclude-module", "ops_cloudflare"]
        cmd += workshop_hook(work)
        # Stage explicit manifest assets under work/datas so PyInstaller receives a few
        # directory --add-data arguments instead of exceeding Windows' 32 KB command-line limit.
        staged_datas = work / "datas"
        for rel in files:
            dst = staged_datas / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dst)
        for top in sorted({rel.parts[0] for rel in files}):
            cmd += ["--add-data", f"{staged_datas / top};{top}"]
        subprocess.run([*cmd, str(ROOT / "run_overlay.py")], cwd=ROOT, check=True,
                       env={**os.environ, "PYINSTALLER_CONFIG_DIR": str(work / "cache")})
        shutil.copy2(ROOT / README, stage / README)
        result = validate_release(stage, files)
        # Keep the previous directory intact until compilation and verification succeed.
        previous = dest.parent / (work.name + "-previous")
        if dest.exists():
            dest.rename(previous)
        try:
            stage.rename(dest)
        except OSError:
            if previous.exists():
                previous.rename(dest)
            raise
        if previous.exists():
            shutil.rmtree(previous)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"发布目录：{dest}")


if __name__ == "__main__":
    main()
