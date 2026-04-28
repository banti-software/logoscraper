"""
SportsLogos.net Recent Logo Scraper

Scrapes the most recently uploaded logos from sportslogos.net,
converts them to full-color SVG vectors using vtracer, uploads SVGs to
Google Drive, and generates designs via Nano Banana.

Requirements:
    pip install requests beautifulsoup4 Pillow vtracer google-api-python-client google-auth

Usage:
    # Basic run (scrape + vectorize + save locally)
    python logo_scraper.py

    # With Google Drive upload (needs credentials)
    python logo_scraper.py --drive-folder "Logo Vectors"

    # With Nano Banana design generation
    python logo_scraper.py --nano-banana --nano-banana-api-key YOUR_KEY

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
from typing import List, Dict, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image
import vtracer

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

def scrape_recent_logos(max_logos: int = 20) -> List[Dict]:
    """Fetch the most recently uploaded logos from sportslogos.net."""
    log.info("Scraping recent logos from %s", RECENT_URL)

    resp = SESSION.get(RECENT_URL, timeout=30)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    logos = []  # type: List[Dict]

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

def download_image(url, referer=None, fallback_url=None):
    # type: (str, Optional[str], Optional[str]) -> Optional[bytes]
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
# 3. Vectorize to SVG (full-color via vtracer)
# ---------------------------------------------------------------------------

def vectorize(image_bytes, color=True):
    # type: (bytes, bool) -> str
    """Convert a raster image to a full-color SVG using vtracer.

    vtracer performs color-aware tracing, preserving all color regions
    and fine detail — unlike potrace which only traces monochrome bitmaps.
    """
    import tempfile

    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")

    # Resize for consistent output while preserving detail
    max_dim = 2048
    if img.width > max_dim or img.height > max_dim:
        ratio = max_dim / max(img.width, img.height)
        img = img.resize(
            (int(img.width * ratio), int(img.height * ratio)),
            Image.LANCZOS,
        )

    # vtracer needs file paths for both input and output
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_in:
        img.save(tmp_in.name, format="PNG")
        in_path = tmp_in.name

    out_path = in_path.replace(".png", ".svg")

    try:
        vtracer.convert_image_to_svg_py(
            image_path=in_path,
            out_path=out_path,
            colormode="color",        # full color tracing
            hierarchical="stacked",   # layer paths for proper overlap
            mode="spline",            # smooth bezier curves
            filter_speckle=4,         # remove noise smaller than 4px
            color_precision=8,        # higher = more faithful colors (1-16)
            layer_difference=16,      # color difference threshold per layer
            corner_threshold=60,      # angle threshold for corners
            length_threshold=4.0,     # min path segment length
            max_iterations=10,        # curve fitting iterations
            splice_threshold=45,      # angle for path splicing
            path_precision=3,         # decimal precision in SVG paths
        )
        return Path(out_path).read_text()
    finally:
        Path(in_path).unlink(missing_ok=True)
        Path(out_path).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 4. Google Drive upload (OAuth2 refresh token for personal accounts)
# ---------------------------------------------------------------------------

def _get_drive_service():
    """Build a Google Drive API service using OAuth2 refresh token.

    Env vars:
        GOOGLE_CLIENT_ID      - OAuth2 client ID (Desktop app)
        GOOGLE_CLIENT_SECRET  - OAuth2 client secret
        GOOGLE_REFRESH_TOKEN  - refresh token from one-time auth flow
    """
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN")

    if not all([client_id, client_secret, refresh_token]):
        raise RuntimeError(
            "Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and GOOGLE_REFRESH_TOKEN.\n"
            "Run: python logo_scraper.py --auth"
        )

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=client_secret,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/drive.file"],
    )
    return build("drive", "v3", credentials=creds)


def upload_to_drive(file_path, folder_name):
    # type: (Path, str) -> str
    """Upload a file to Google Drive and return the file URL."""
    from googleapiclient.http import MediaFileUpload

    service = _get_drive_service()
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

    link = uploaded.get("webViewLink", "https://drive.google.com/file/d/%s" % uploaded["id"])
    log.info("Uploaded %s -> %s", file_path.name, link)
    return link


def _find_or_create_folder(service, name):
    # type: (object, str) -> str
    """Find a Drive folder by name, or create it."""
    query = "name='%s' and mimeType='application/vnd.google-apps.folder' and trashed=false" % name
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

def generate_nano_banana_design(svg_path, api_key=None):
    # type: (Path, Optional[str]) -> Optional[Dict]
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
# 6. Email status report via Resend
# ---------------------------------------------------------------------------

def send_status_email(results):
    # type: (list) -> None
    """Send a status email with scrape results via Resend.

    Env vars:
        RESEND_API_KEY  - Resend API key
        EMAIL_TO        - comma-separated recipient emails
        EMAIL_FROM      - sender email (must be verified domain in Resend)
    """
    api_key = os.environ.get("RESEND_API_KEY")
    email_to = os.environ.get("EMAIL_TO", "")
    email_from = os.environ.get("EMAIL_FROM", "Logo Scraper <onboarding@resend.dev>")

    if not api_key or not email_to:
        log.warning("RESEND_API_KEY or EMAIL_TO not set — skipping email.")
        return

    recipients = [e.strip() for e in email_to.split(",") if e.strip()]
    ok = sum(1 for r in results if "svg_path" in r)
    uploaded = sum(1 for r in results if "drive_link" in r)
    failed = len(results) - ok

    # Build HTML body
    logo_rows = ""
    for r in results:
        name = r.get("alt", r.get("name", "Unknown"))
        status = "Uploaded" if r.get("drive_link") else "Failed" if r.get("error") else "Vectorized"
        color = "#22c55e" if status == "Uploaded" else "#ef4444" if status == "Failed" else "#eab308"
        link = r.get("drive_link", r.get("page_url", "#"))
        logo_rows += (
            '<tr>'
            '<td style="padding:8px 12px;border-bottom:1px solid #eee;">'
            '<a href="%s" style="color:#2563eb;text-decoration:none;">%s</a></td>'
            '<td style="padding:8px 12px;border-bottom:1px solid #eee;">'
            '<span style="color:%s;font-weight:600;">%s</span></td>'
            '</tr>' % (link, name, color, status)
        )

    html = """
    <div style="font-family:-apple-system,sans-serif;max-width:600px;margin:0 auto;">
      <h2 style="color:#1e293b;">Logo Scraper Report</h2>
      <p style="color:#64748b;">Scraped <strong>%d</strong> logos &mdash;
         <span style="color:#22c55e;">%d uploaded</span>,
         <span style="color:#ef4444;">%d failed</span></p>
      <table style="width:100%%;border-collapse:collapse;margin-top:16px;">
        <tr style="background:#f8fafc;">
          <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Logo</th>
          <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Status</th>
        </tr>
        %s
      </table>
    </div>
    """ % (len(results), uploaded, failed, logo_rows)

    payload = {
        "from": email_from,
        "to": recipients,
        "subject": "Logo Scraper: %d logos scraped, %d uploaded" % (len(results), uploaded),
        "html": html,
    }

    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": "Bearer %s" % api_key,
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        log.info("Status email sent to %s", ", ".join(recipients))
    except Exception as exc:
        log.error("Failed to send email: %s", exc)


def do_oauth_flow():
    """One-time interactive OAuth2 flow to get a refresh token for personal Drive."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")

    if not client_id or not client_secret:
        print("\n=== Google Drive OAuth Setup ===")
        print("1. Go to https://console.cloud.google.com/apis/credentials")
        print("2. Create an OAuth 2.0 Client ID (type: Desktop app)")
        print("3. Enable the Google Drive API for your project")
        print("4. Set env vars and re-run:")
        print("   export GOOGLE_CLIENT_ID=your_client_id")
        print("   export GOOGLE_CLIENT_SECRET=your_client_secret")
        print("   python logo_scraper.py --auth")
        return

    flow = InstalledAppFlow.from_client_config(
        {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
        scopes=["https://www.googleapis.com/auth/drive.file"],
    )
    creds = flow.run_local_server(port=0)

    print("\n=== Success! ===")
    print("Set these env vars on Railway:")
    print("  GOOGLE_REFRESH_TOKEN=%s" % creds.refresh_token)
    print("  GOOGLE_CLIENT_ID=%s" % client_id)
    print("  GOOGLE_CLIENT_SECRET=%s" % client_secret)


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
    max_logos=20,
    drive_folder=None,
    nano_banana=False,
    nano_banana_api_key=None,
):
    # type: (int, Optional[str], bool, Optional[str]) -> list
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
            svg_content = vectorize(image_bytes)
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
                link = upload_to_drive(svg_path, drive_folder)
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

    # 6. Send status email
    send_status_email(results)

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
        "--drive-folder", type=str, default=None,
        help="Google Drive folder name to upload SVGs to"
    )
    parser.add_argument(
        "--auth", action="store_true",
        help="Run one-time OAuth2 flow to get a Google refresh token"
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

    if args.auth:
        do_oauth_flow()
        return

    run(
        max_logos=args.max_logos,
        drive_folder=args.drive_folder,
        nano_banana=args.nano_banana,
        nano_banana_api_key=args.nano_banana_api_key,
    )


if __name__ == "__main__":
    main()
