<div align="center">
  <img src="ap_map_overlay/static/assets/lumi_icon.png" width="96" height="96" alt="StarAtlas Icon" />
  <h1>StarAtlas (星图) v1.1.1 — Azur Promilia Visual Map Overlay</h1>
  <p><b>Free, Open-Source, Pure Computer-Vision Desktop Map & Minimap GPS Overlay for <i>Azur Promilia</i></b></p>
  <p>
    <a href="README.md">简体中文</a> ·
    <b>English</b> ·
    <a href="README_JA.md">日本語</a> ·
    <a href="README_KO.md">한국어</a>
  </p>
  <p>
    <sub>Author: <b>天之圣杯hikari</b> · MIT License · Forever Free & Open-Source · No Resale Allowed</sub>
  </p>
</div>

---

> **100% Pure Visual & Zero-Intrusion Guarantee**:
> - **NO process injection · NO memory reading · NO game file modification · NO automated inputs/macros.**
> - StarAtlas works strictly by reading the game window via standard Windows graphics APIs (WGC / DXGI / PrintWindow) and drawing markers on a separate transparent D3D11 overlay window.
> - **Language Note**: The desktop UI is currently in Simplified Chinese (multi-language UI / i18n is planned — translation PRs are very welcome!). Because big-map tracking and minimap localization rely purely on **terrain image matching (zero OCR)**, core overlay tracking works across client languages.

## Highlights in v1.1.x

- **v1.1.1 (Latest)**: Fixed an issue on Windows 11 borderless fullscreen where hidden helper windows could cause the foreground overlay to hide; the Star Compass now also shows the active GPS checkpoint number alongside distance.

### 149 Pixel Kibo Species Atlas & In-Game Habitat Labels
Filter by element or species in the companion atlas; both the web map and in-game `M` big-map overlay render crisp pixel Kibo sprites, species counts, and non-overlapping anchor leader lines.
![149 Pixel Kibo Atlas](docs/images/v110_kibo_atlas.jpg)

### Online Route Workshop & 50m Detection Range Preview (Opt-in)
Browse, preview (with 40m lane & 50m detection radius), and load community farming/exploration routes into your minimap with one click, or publish your own hand-drawn routes. Core map features remain 100% offline unless you open the Workshop tab.
![Online Route Workshop](docs/images/v110_workshop_range.jpg)

### 40m Star Lane & Amber Off-Route Return Anchor
Displays a soft 40m-wide dashed guide lane and ghost waypoints inside the native circular minimap. Detour for a fight or shiny Kibo? An amber return marker pins where you left the lane (and hugs the minimap rim if you wander further), with a live 15%–100% opacity slider.
![40m Star Lane and Return Marker](docs/images/v110_xingtu_lane.jpg)

### 165Hz Character Star Compass & Rare/Special Kibo Radar
A lightweight, non-intrusive 165Hz arc around your character points to the next GPS checkpoint (with index & distance), while the minimap radar detects rare/special Kibo icons (including rim appearances) with directional indicators and a gentle chime. Both can be toggled independently.
![165Hz Star Compass and Rare Kibo Radar](docs/images/v110_star_compass.jpg)

<details>
<summary>More Screenshots: In-Game Big Map / Minimap GPS / Control Hub / Profiles & Hotkeys</summary>

![In-Game Minimap GPS](docs/images/ingame_minimap_gps.jpg)
![In-Game 165Hz Big-Map Overlay](docs/images/ingame_bigmap.jpg)

| Control Hub v1.1 (Lane Opacity & Direct Workshop Button) | Multi-Account Profiles / Window Binding / Custom Hotkeys |
| :---: | :---: |
| ![Control Hub](docs/images/v110_hub_home.jpg) | ![Profiles and Hotkeys](docs/images/v110_profiles_hotkeys.jpg) |

</details>

## Core Features

- **Invisible During Exploration, Instant on Press `M`**: No cluttered floating map windows blocking your scenery. Press `M` to open the in-game big map and markers lock on smoothly at up to 165Hz via native D3D11/DirectComposition; close the map and everything vanishes immediately.
- **12,942 Offline Points Across 3 Major Regions**: Includes chests, Kibo puzzles, challenges, Astraxioms, Wumis, eggs, 27 native boss portraits, 77 side-quest start points, 149 pixel Kibo habitats, 7 multi-segment farming routes, and 3 daily-chest candidate routes — all stored offline locally.
- **Two Ways to Draw Routes + Community Workshop**: Quick-draw directly on the in-game big map (`F6`), or open the local HD Web Atlas (`F9`) to search, preview color-coded route segments, draw with 50m radius guides, or browse the opt-in Route Workshop.
- **Auto Checkpoint Relay & Visual Auto-Checkoff**: Automatically advances to the next waypoint as you pass through, and visually marks completed puzzles/challenges/chests/Wumis in the background. Supports `Alt+E` to mark the nearest POI within 30m and `Ctrl+Alt+Z` to undo.
- **Multi-Account & Cloud Gaming Ready**: Manage separate progress/filter/hotkey profiles per account with JSON export/import, window pin-on-top, and manual target window binding (with 3-second foreground lock) for cloud gaming or remote desktop setups.

## Quick Start (Windows 10 / 11)

### Option 1: Portable Release (Recommended)
1. Download `AzurPromilia-StarAtlas-v1.1.1-win64.zip` from **[GitHub Releases](../../releases)** and extract the entire folder to a writable directory.
2. Run **`蓝色星原领航台.exe`** (UAC admin prompt is requested so hotkeys work reliably when the game runs elevated; if Windows SmartScreen appears for an unsigned indie build, click *More info -> Run anyway*).
3. Run *Azur Promilia* in **Borderless Windowed** or **Windowed** mode (16:9 / 16:10 / 21:9 supported automatically).

> **Upgrading from an older version?** Exit the old version first and copy the `state/` folder next to the new executable to keep 100% of your progress and custom routes.

### Option 2: Run from Source (Developers)
```bash
pip install -r requirements.txt
python -X utf8 run_overlay.py
```
> The open-source build makes **zero network requests by default**. Optional update checks or a self-hosted workshop backend can be configured via `AP_UPDATE_CHECK_URL` / `AP_WORKSHOP_API_URL`.

## Default Hotkeys (Customizable in Control Hub)

| Hotkey | Action |
| :--- | :--- |
| `M` | Open/close in-game big map to show/hide 165Hz projected markers |
| `F6` | Quick-draw GPS route on the in-game big map (Left-click add / Right-click undo / `R` restart / `N` new / `Tab` switch) |
| `F8` (or `Alt+M`) | Toggle big-map mouse interaction & filter mode (auto-restores click-through when map closes) |
| `F9` | Open local HD Web Atlas (149 pixel Kibo atlas, search, route drawing & Workshop) |
| `Alt+E` | Mark nearest unfinished POI within 30m in-game (customizable) |
| `Alt+N` | Skip current GPS checkpoint (customizable) |
| `Ctrl+Alt+Z` | Undo last auto or hotkey mark (customizable) |

## Community & Contributing

- **Issues & PRs**: Bug reports, resolution/language feedback, and **i18n translation PRs** are warmly welcome!
- **Author**: [天之圣杯hikari](https://space.bilibili.com/587247) · QQ Group: `535714492`
- **Credits**: Offline map and POI baseline data originate from open-source community efforts.

## Disclaimer

- Unofficial, free, open-source fan-made visual overlay with no affiliation to the game's developers or publishers.
- Performs only read-only window capture and external transparent drawing — no memory access, no code injection, no input simulation.
- Licensed under the [MIT License](LICENSE).
