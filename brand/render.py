"""Rebuild the link preview cards and icons in public/ from brand/cards.html and public/favicon.svg.
Needs Google Chrome or Chromium (set CHROME to its path) and a network connection for the font. Run: python3 brand/render.py"""
import os, shutil, struct, subprocess, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = ROOT / "public"
CARDS = (ROOT / "brand" / "cards.html").as_uri()
CHROME = os.environ.get("CHROME") or shutil.which("google-chrome") or shutil.which("chromium") or "chromium"

def shot(url, out, w, h, profile, clear=False):
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [CHROME, "--headless=new", f"--user-data-dir={profile}", "--hide-scrollbars", "--force-device-scale-factor=1",
           f"--window-size={w},{h}", "--virtual-time-budget=8000", f"--screenshot={out}"]
    if clear: cmd.append("--default-background-color=00000000")
    subprocess.run(cmd + [url], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)

def favicon_png(size, tmp):
    """The browser tab icon at one size, on a clear background (Chrome windows have a minimum size, so it sits in an exact box)."""
    page = tmp / f"f{size}.html"
    page.write_text(f'<body style="margin:0"><img src="{(PUBLIC / "favicon.svg").as_uri()}" width="{size}" height="{size}" style="display:block">')
    out = tmp / f"f{size}.png"
    shot(page.as_uri(), out, size, size, tmp / "profile", clear=True)
    return out.read_bytes()

def ico(images):
    """An .ico that holds PNG images: [(size, bytes)]."""
    head, body, at = struct.pack("<HHH", 0, 1, len(images)), b"", 6 + 16 * len(images)
    for size, png in images:
        head += struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(png), at + len(body)); body += png
    return head + body

def main():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); profile = tmp / "profile"
        for c in ("home", "pulse", "pay"): shot(f"{CARDS}?card={c}", PUBLIC / "og" / f"{c}.png", 1200, 630, profile)
        shot(f"{CARDS}?icon=plain", PUBLIC / "apple-touch-icon.png", 180, 180, profile)
        shot(f"{CARDS}?icon=plain", PUBLIC / "icon-192.png", 192, 192, profile)
        shot(f"{CARDS}?icon=plain", PUBLIC / "icon-512.png", 512, 512, profile)
        shot(f"{CARDS}?icon=padded", PUBLIC / "icon-maskable.png", 512, 512, profile)
        (PUBLIC / "favicon.ico").write_bytes(ico([(s, favicon_png(s, tmp)) for s in (16, 32, 48)]))

if __name__ == "__main__":
    main()
