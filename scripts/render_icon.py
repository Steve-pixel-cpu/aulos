"""生成 Aulos 薄荷风灵图标。先运行 npm ci 安装项目锁定的 Tauri CLI。

    python scripts/render_icon.py          更新桌面端、Web 和官网图标
    python scripts/render_icon.py --check  只检查已提交的图标是否与母版一致
"""

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 以 1024 为设计坐标，双尾风灵高约 59%。完整保留底板外的透明圆角。
MINT_SPIRIT = """<svg xmlns="http://www.w3.org/2000/svg" width="4096" height="4096" viewBox="0 0 1024 1024">
  <defs>
    <linearGradient id="mint" gradientUnits="userSpaceOnUse" x1="168" y1="0" x2="820" y2="1024">
      <stop stop-color="#5CF7CE"/>
      <stop offset="0.48" stop-color="#0EF1BE"/>
      <stop offset="1" stop-color="#00DFA9"/>
    </linearGradient>
    <linearGradient id="ink" x1="0" y1="0" x2="0.47" y2="1">
      <stop stop-color="#00252A"/>
      <stop offset="1" stop-color="#001A21"/>
    </linearGradient>
  </defs>
  <path fill="url(#mint)" d="M340 0H684
    C804 0 862 0 920 34 C949 51 973 75 990 104 C1024 162 1024 220 1024 340
    V684 C1024 804 1024 862 990 920 C973 949 949 973 920 990 C862 1024 804 1024 684 1024
    H340 C220 1024 162 1024 104 990 C75 973 51 949 34 920 C0 862 0 804 0 684
    V340 C0 220 0 162 34 104 C51 75 75 51 104 34 C162 0 220 0 340 0Z"/>
  <g transform="translate(523 501) scale(.788) translate(-630 -640)">
    <path fill="url(#ink)" d="M265 776
      C265 588 469 351 760 351
      C872 351 943 319 982 260
      C986 254 990 256 992 264
      C1009 353 961 437 882 461
      C838 475 812 498 808 523
      C851 538 917 523 948 493
      C953 488 956 491 956 497
      C955 546 932 594 890 629
      C847 665 883 708 883 776
      C883 917 730 1024 566 1024
      C401 1024 265 919 265 776Z"/>
    <g fill="#FFFCF3">
      <rect x="418" y="593" width="100" height="196" rx="50" transform="rotate(6 468 691)"/>
      <rect x="636" y="593" width="100" height="196" rx="50" transform="rotate(6 686 691)"/>
    </g>
  </g>
</svg>
"""

# Tauri 的 1024px 母版和派生文件共用一张映射表，避免把移动端产物带入仓库。
# static 下的运行副本与出厂图标须逐字节相同，否则服务端会触发旧版图标迁移。
OUTPUTS = {
    "1024x1024.png": ("build/icon-1024.png", "src-tauri/icons/icon@2x.png"),
    "icon.png": (
        "src-tauri/icons/icon.png",
        "static/icon.png",
        "static/icon-default.png",
        "website/assets/icon-default.png",
    ),
    "128x128@2x.png": ("src-tauri/icons/128x128@2x.png", "static/icon-256.png"),
    "128x128.png": ("src-tauri/icons/128x128.png",),
    "32x32.png": ("src-tauri/icons/32x32.png",),
    "icon.ico": ("src-tauri/icons/icon.ico", "build/icon.ico"),
    "icon.icns": ("src-tauri/icons/icon.icns",),
}


def stable_icns(data: bytes) -> bytes:
    """按正稿的顺序排列 ICNS 数据块，消除 Tauri 每次打包的随机顺序。"""
    order = (b"ic13", b"ic08", b"ic11", b"il32", b"l8mk", b"ic12",
             b"ic07", b"ic14", b"ic09", b"ic10", b"is32", b"s8mk")
    if data[:4] != b"icns" or int.from_bytes(data[4:8], "big") != len(data):
        raise ValueError("无效的 ICNS 文件头")
    blocks = {}
    offset = 8
    while offset < len(data):
        tag = data[offset : offset + 4]
        size = int.from_bytes(data[offset + 4 : offset + 8], "big")
        if size < 8 or offset + size > len(data) or tag in blocks:
            raise ValueError(f"无效的 ICNS 数据块 {tag!r}")
        blocks[tag] = data[offset : offset + size]
        offset += size
    if blocks.keys() != set(order):
        raise ValueError("ICNS 尺寸或格式已改变，请检查 Tauri CLI 版本和输出")
    return data[:8] + b"".join(blocks[tag] for tag in order)


def render_icons() -> dict[str, bytes]:
    npx = shutil.which("npx")
    if not npx or not (ROOT / "node_modules/@tauri-apps/cli/package.json").is_file():
        raise SystemExit("需要 Node.js 和本地 Tauri CLI，请先在项目根目录运行 npm ci。")

    with tempfile.TemporaryDirectory(prefix="aulos-icons-") as tmp:
        folder = Path(tmp)
        svg = folder / "mint-spirit.svg"
        svg.write_text(MINT_SPIRIT, encoding="utf-8")
        cli = [npx, "--offline", "@tauri-apps/cli", "icon", "--output", folder]
        subprocess.run([*cli, "--png", "1024", svg], cwd=ROOT, check=True)
        subprocess.run([*cli, folder / "1024x1024.png"], cwd=ROOT, check=True)
        # 全部生成并读取成功后再更新仓库，命令失败时保留原有文件。
        icons = {name: (folder / name).read_bytes() for name in OUTPUTS}
        icons["icon.icns"] = stable_icns(icons["icon.icns"])
        return icons


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 Aulos 薄荷风灵应用图标")
    parser.add_argument("--check", action="store_true", help="只检查差异，不写入仓库")
    args = parser.parse_args()

    changed = 0
    for name, data in render_icons().items():
        for relative in OUTPUTS[name]:
            path = ROOT / relative
            if path.is_file() and path.read_bytes() == data:
                continue
            changed += 1
            if args.check:
                print(f"需要更新 {relative}")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                print(f"已更新 {relative}")

    if not changed:
        print("所有图标均与薄荷风灵母版一致。")
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    raise SystemExit(main())
