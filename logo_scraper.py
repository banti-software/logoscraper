"""
SportsLogos.net Recent Logo Scraper

Scrapes the most recently uploaded logos from sportslogos.net,
converts them to SVG vectors using potrace, uploads SVGs to
Google Drive, and generates designs via Nano Banana.

Requirements:
    pip install requests beautifulsoup4 Pillow potrace google-api-python-client google-auth

Usage:
    # Basic run (scrape + vectorize + save locally)
    python scripts/logo_scraper.py

    # With Google Drive upload (needs credentials)
    python scripts/logo_scraper.py --drive-folder "Logo Vectors"

    # With Nano Banana design generation
    python scripts/logo_scraper.py --nano-banana --nano-banana-api-key YOUR_KEY

Environment variables:
    GOOGLE_SERVICE_ACCOUNT_FILE  - path to Google service account JSON key
    NANO_BANANA_API_KEY          - API key for Nano Banana design generation
"""

import argparse
import io
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image

try:
    import potrace
except ImportError:
    potrace = None  # type: ignore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "https://www.sportslogos.net"
RECENT_URL = f"{BASE_URL}/new-logos/"
# LOGO_SCRAPER_OUTPUT_DIR env var lets the caller (Trigger.dev task) point writes
# at a tmp path when the bundled code dir isn't writable in production.
OUTPUT_DIR = Path(
    os.environ.get("LOGO_SCRAPER_OUTPUT_DIR")
    or (Path(__file__).resolve().parent.parent / "output" / "logos")
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/*,*/*;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


# ---------------------------------------------------------------------------
# 1. Scrape recent logos
# ---------------------------------------------------------------------------

def scrape_recent_logos(max_logos: int = 20) -> list[dict]:
    """Fetch the most recently uploaded logos from sportslogos.net."""
    log.info("Scraping recent logos from %s", RECENT_URL)

    resp = SESSION.get(RECENT_URL, timeout=30)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    logos: list[dict] = []

    # sportslogos.net /new-logos/ page has <a href="/logos/view/..."> with
    # <img src="https://content.sportslogos.net/logos/.../thumbs/..."> inside
    for link in soup.find_all("a", href=True):
        if len(logos) >= max_logos:
            break

        href = link.get("href", "")
        if "/logos/view/" not in href:
            continue

        img_tag = link.find("img")
        if not img_tag:
            continue

        src = img_tag.get("src") or img_tag.get("data-src") or ""
        if not src or "content.sportslogos.net" not in src:
            continue

        # Convert thumbnail URL to full-size by removing /thumbs/ and -thumb suffix
        full_src = src.replace("/thumbs/", "/full/").split("-thumb")[0]
        # Keep the original extension
        orig_ext = src.rsplit(".", 1)[-1].split("?")[0]
        if not full_src.endswith(f".{orig_ext}"):
            full_src += f".{orig_ext}"

        name = (
            img_tag.get("alt", "").strip()
            or img_tag.get("title", "").strip()
            or f"logo_{len(logos)}"
        )
        page_url = urljoin(BASE_URL, href)

        logos.append({
            "name": _safe_filename(name),
            "image_url": full_src,
            "thumb_url": src,  # keep thumb as fallback
            "page_url": page_url,
            "alt": name,
        })

    log.info("Found %d logos", len(logos))
    return logos


# ---------------------------------------------------------------------------
# 2. Download images
# ---------------------------------------------------------------------------

def download_image(url: str, referer: Optional[str] = None, fallback_url: Optional[str] = None) -> bytes | None:
    """Download an image and return raw bytes. Falls back to fallback_url on failure."""
    headers = {**HEADERS}
    if referer:
        headers["Referer"] = referer
    try:
        resp = SESSION.get(url, headers=headers, timeout=30)
        resp.raise_for_status()
        return resp.content
    except requests.RequestException as exc:
        if fallback_url and fallback_url != url:
            log.warning("Full-size failed (%s), trying thumbnail: %s", exc, fallback_url)
            try:
                resp = SESSION.get(fallback_url, headers=headers, timeout=30)
                resp.raise_for_status()
                return resp.content
            except requests.RequestException as exc2:
                log.error("Thumbnail also failed: %s", exc2)
                return None
        log.error("Failed to download %s: %s", url, exc)
        return None


# ---------------------------------------------------------------------------
# 3. Vectorize to SVG
# ---------------------------------------------------------------------------

def image_to_svg(image_bytes: bytes, color: bool = False) -> str:
    """Convert a raster image to SVG using potrace (matches the TS implementation)."""
    if potrace is None:
        raise RuntimeError(
            "potrace not installed. Run: pip install potrace\n"
            "Also ensure libpotrace-dev is installed on your system."
        )

    # Resize to max 1024px wide with Pillow, convert to bitmap
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")

    # Composite onto white background
    bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
    bg.paste(img, mask=img)
    img = bg.convert("L")  # grayscale

    # Resize for consistent output
    max_dim = 1024
    if img.width > max_dim or img.height > max_dim:
        ratio = max_dim / max(img.width, img.height)
        img = img.resize(
            (int(img.width * ratio), int(img.height * ratio)),
            Image.LANCZOS,
        )

    w, h = img.size

    # Create bitmap for potrace. Don't pass turnpolicy — the constant name
    # differs across potrace/potracer package versions and the library default
    # is fine for logo vectorization.
    bmp = potrace.Bitmap(img)
    path = bmp.trace(
        turdsize=2,
        alphamax=1.0,
        opticurve=True,
        opttolerance=0.2,
    )

    # Build SVG from traced paths
    svg_parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {w} {h}" width="{w}" height="{h}">',
    ]

    for curve in path:
        svg_d = []
        start = curve.start_point
        svg_d.append(f"M{start.x:.1f},{start.y:.1f}")
        for segment in curve.segments:
            if segment.is_corner:
                svg_d.append(f"L{segment.c.x:.1f},{segment.c.y:.1f}")
                svg_d.append(f"L{segment.end_point.x:.1f},{segment.end_point.y:.1f}")
            else:
                svg_d.append(
                    f"C{segment.c1.x:.1f},{segment.c1.y:.1f} "
                    f"{segment.c2.x:.1f},{segment.c2.y:.1f} "
                    f"{segment.end_point.x:.1f},{segment.end_point.y:.1f}"
                )
        svg_d.append("Z")
        svg_parts.append(f'  <path d="{" ".join(svg_d)}" fill="black" />')

    svg_parts.append("</svg>")
    return "\n".join(svg_parts)


def image_to_svg_cli_fallback(image_bytes: bytes, color: bool = False) -> str:
    """Fallback: use the potrace CLI binary for high-quality vectorization."""
    import subprocess
    import tempfile

    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
    bg.paste(img, mask=img)
    gray = bg.convert("L")

    # Use higher resolution for better quality traces
    max_dim = 2048
    if gray.width > max_dim or gray.height > max_dim:
        ratio = max_dim / max(gray.width, gray.height)
        gray = gray.resize(
            (int(gray.width * ratio), int(gray.height * ratio)),
            Image.LANCZOS,
        )

    # potrace CLI expects PBM/BMP input
    with tempfile.NamedTemporaryFile(suffix=".bmp", delete=False) as tmp_in:
        gray.save(tmp_in.name, format="BMP")
        tmp_in_path = tmp_in.name

    tmp_out_path = tmp_in_path.replace(".bmp", ".svg")

    try:
        # High-quality potrace settings:
        #   -s         = SVG output
        #   -O 0.2     = curve optimization tolerance (tighter = more accurate)
        #   -t 4       = suppress speckles smaller than 4px
        #   --alphamax 1.0 = smoothing (0=polygon, 1.34=smooth)
        #   --tight    = remove whitespace around image
        cmd = [
            "potrace", tmp_in_path, "-s", "-o", tmp_out_path,
            "-O", "0.2",
            "-t", "4",
            "--alphamax", "1.0",
            "--tight",
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        return Path(tmp_out_path).read_text()
    finally:
        Path(tmp_in_path).unlink(missing_ok=True)
        Path(tmp_out_path).unlink(missing_ok=True)


def vectorize(image_bytes: bytes, color: bool = False) -> str:
    """Vectorize with Python binding, fall back to CLI."""
    if potrace is not None:
        return image_to_svg(image_bytes, color=color)
    log.info("Python potrace not available — trying CLI fallback")
    return image_to_svg_cli_fallback(image_bytes, color=color)


# ---------------------------------------------------------------------------
# 4. Google Drive upload
# ---------------------------------------------------------------------------

def upload_to_drive(
    file_path: Path,
    folder_name: str,
    credentials_file: Optional[str] = None,
) -> str:
    """Upload a file to Google Drive and return the file URL."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds_file = credentials_file or os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    if not creds_file:
        raise RuntimeError(
            "Set GOOGLE_SERVICE_ACCOUNT_FILE env var or pass --credentials-file"
        )

    creds = service_account.Credentials.from_service_account_file(
        creds_file, scopes=["https://www.googleapis.com/auth/drive"]
    )
    service = build("drive", "v3", credentials=creds)

    # Find or create the target folder
    folder_id = _find_or_create_folder(service, folder_name)

    media = MediaFileUpload(str(file_path), mimetype="image/svg+xml")
    file_metadata = {
        "name": file_path.name,
        "parents": [folder_id],
    }

    uploaded = (
        service.files()
        .create(body=file_metadata, media_body=media, fields="id,webViewLink")
        .execute()
    )

    link = uploaded.get("webViewLink", f"https://drive.google.com/file/d/{uploaded['id']}")
    log.info("Uploaded %s -> %s", file_path.name, link)
    return link


def _find_or_create_folder(service, name: str) -> str:
    """Find a Drive folder by name, or create it."""
    query = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    results = service.files().list(q=query, spaces="drive", fields="files(id)").execute()
    files = results.get("files", [])
    if files:
        return files[0]["id"]

    folder_meta = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    folder = service.files().create(body=folder_meta, fields="id").execute()
    log.info("Created Drive folder: %s", name)
    return folder["id"]


# ---------------------------------------------------------------------------
# 5. Nano Banana design generation
# ---------------------------------------------------------------------------

def generate_nano_banana_design(
    svg_path: Path,
    api_key: Optional[str] = None,
) -> dict | None:
    """
    Generate a design using Nano Banana for the given SVG.

    TODO: Replace this stub with the actual Nano Banana API integration.
          The API endpoint, request format, and response handling need to
          be filled in once the Nano Banana docs/credentials are available.

    Expected flow:
        1. Upload the SVG to Nano Banana
        2. Request design generation (e.g. merchandise mockups)
        3. Download and return the generated design assets
    """
    key = api_key or os.environ.get("NANO_BANANA_API_KEY")
    if not key:
        log.warning(
            "Nano Banana API key not set — skipping design generation for %s. "
            "Set NANO_BANANA_API_KEY or pass --nano-banana-api-key.",
            svg_path.name,
        )
        return None

    # --- STUB: Replace with real Nano Banana API calls ---
    #
    # Example (hypothetical):
    #
    # resp = SESSION.post(
    #     "https://api.nanobanana.com/v1/designs",
    #     headers={"Authorization": f"Bearer {key}"},
    #     files={"image": open(svg_path, "rb")},
    #     data={"template": "merchandise", "format": "png"},
    # )
    # resp.raise_for_status()
    # result = resp.json()
    #
    # design_url = result["design_url"]
    # design_bytes = SESSION.get(design_url).content
    # out_path = svg_path.with_suffix(".design.png")
    # out_path.write_bytes(design_bytes)
    #
    # return {"design_path": str(out_path), "design_url": design_url}

    log.info("[STUB] Nano Banana design generation called for %s", svg_path.name)
    return {"status": "stub", "message": "Replace with real Nano Banana API integration"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _safe_filename(name: str) -> str:
    """Sanitize a string for use as a filename."""
    return "".join(c if c.isalnum() or c in " -_()" else "_" for c in name).strip()[:100]


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def run(
    max_logos: int = 20,
    color: bool = False,
    drive_folder: Optional[str] = None,
    credentials_file: Optional[str] = None,
    nano_banana: bool = False,
    nano_banana_api_key: Optional[str] = None,
):
    """End-to-end pipeline: scrape -> vectorize -> upload -> generate designs."""

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    raster_dir = OUTPUT_DIR / "raster"
    svg_dir = OUTPUT_DIR / "svg"
    raster_dir.mkdir(exist_ok=True)
    svg_dir.mkdir(exist_ok=True)

    # 1. Scrape
    logos = scrape_recent_logos(max_logos=max_logos)
    if not logos:
        log.error("No logos found. The page structure may have changed.")
        sys.exit(1)

    results = []

    for i, logo in enumerate(logos, 1):
        log.info("[%d/%d] Processing: %s", i, len(logos), logo["alt"])
        entry: dict = {**logo}

        # 2. Download
        image_bytes = download_image(
            logo["image_url"],
            referer=logo["page_url"],
            fallback_url=logo.get("thumb_url"),
        )
        if not image_bytes:
            entry["error"] = "download_failed"
            results.append(entry)
            continue

        # Save raster
        ext = logo["image_url"].rsplit(".", 1)[-1].split("?")[0][:4] or "png"
        raster_path = raster_dir / f"{logo['name']}.{ext}"
        raster_path.write_bytes(image_bytes)
        entry["raster_path"] = str(raster_path)

        # 3. Vectorize
        try:
            svg_content = vectorize(image_bytes, color=color)
            svg_path = svg_dir / f"{logo['name']}.svg"
            svg_path.write_text(svg_content)
            entry["svg_path"] = str(svg_path)
            log.info("  Vectorized -> %s", svg_path.name)
        except Exception as exc:
            log.error("  Vectorization failed: %s", exc)
            entry["error"] = f"vectorize_failed: {exc}"
            results.append(entry)
            continue

        # 4. Upload to Google Drive
        if drive_folder:
            try:
                link = upload_to_drive(svg_path, drive_folder, credentials_file)
                entry["drive_link"] = link
            except Exception as exc:
                log.error("  Drive upload failed: %s", exc)
                entry["drive_error"] = str(exc)

        # 5. Nano Banana design generation
        if nano_banana:
            design_result = generate_nano_banana_design(svg_path, nano_banana_api_key)
            if design_result:
                entry["nano_banana"] = design_result

        results.append(entry)

        # Rate-limit between requests
        time.sleep(1)

    # Write summary
    summary_path = OUTPUT_DIR / "results.json"
    summary_path.write_text(json.dumps(results, indent=2))
    log.info("Done! %d logos processed. Summary: %s", len(results), summary_path)

    # Print quick stats
    ok = sum(1 for r in results if "svg_path" in r)
    fail = len(results) - ok
    log.info("  Vectorized: %d | Failed: %d", ok, fail)
    if drive_folder:
        uploaded = sum(1 for r in results if "drive_link" in r)
        log.info("  Uploaded to Drive: %d", uploaded)

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Scrape recent logos from sportslogos.net, vectorize, and upload."
    )
    parser.add_argument(
        "--max-logos", type=int, default=20, help="Max logos to process (default: 20)"
    )
    parser.add_argument(
        "--color", action="store_true", help="Use color vectorization (multi-layer)"
    )
    parser.add_argument(
        "--drive-folder", type=str, default=None,
        help="Google Drive folder name to upload SVGs to"
    )
    parser.add_argument(
        "--credentials-file", type=str, default=None,
        help="Path to Google service account JSON key"
    )
    parser.add_argument(
        "--nano-banana", action="store_true",
        help="Generate designs via Nano Banana API"
    )
    parser.add_argument(
        "--nano-banana-api-key", type=str, default=None,
        help="Nano Banana API key (or set NANO_BANANA_API_KEY env var)"
    )
    args = parser.parse_args()

    run(
        max_logos=args.max_logos,
        color=args.color,
        drive_folder=args.drive_folder,
        credentials_file=args.credentials_file,
        nano_banana=args.nano_banana,
        nano_banana_api_key=args.nano_banana_api_key,
    )


if __name__ == "__main__":
    main()
