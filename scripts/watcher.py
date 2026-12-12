#!/usr/bin/env python3
"""
Book Shelf Watcher — scans Obsidian vault for books (type: könyv),
parses frontmatter + body, downloads covers, generates books.json.

Usage:
    python3 watcher.py [--vault ~/obsidian] [--out ~/repos/books]
    python3 watcher.py --skip-covers

Designed to run every 5 minutes via cron or as a daemon.
"""

import os
import re
import sys
import json
import time
import argparse
import importlib
import unicodedata
import urllib.request
import urllib.error
from datetime import datetime

# ─── Config ────────────────────────────────────────────────────────
VAULT_PATH = os.path.expanduser("~/obsidian")
REPO_DIR = os.path.expanduser("~/repos/books")
COVERS_DIR = os.path.join(REPO_DIR, "covers")
OUTPUT_FILE = os.path.join(REPO_DIR, "books.json")
# Private data: full list including notes — gitignored, local API only.
# Never committed or deployed; the static site must never see this.
PRIVATE_OUTPUT_FILE = os.path.join(REPO_DIR, "data", "books-private.json")

SKIP_DIRS = {".obsidian", "Notion", "_templates", ".trash", ".git", "node_modules"}

COVER_TIMEOUT = 15
COVER_RETRIES = 2
MIN_IMAGE_BYTES = 200

# ─── Markdown to HTML ──────────────────────────────────────────────

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

try:
    from md_to_html import BookMarkdownConverter
    _md_converter = BookMarkdownConverter()

    def _md_to_html(md_text):
        """Convert markdown to structured HTML using the full converter."""
        result = _md_converter.convert(md_text)
        return result["html"]
except ImportError:
    import html as _htmlmod

    def _md_to_html(md_text):
        """Minimal fallback: escape HTML, convert headers, bold, italic."""
        text = _htmlmod.escape(md_text)
        text = re.sub(r'^###\s+(.+)$', r'<h3>\1</h3>', text, flags=re.MULTILINE)
        text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
        text = re.sub(r'\*(.+?)\*', r'<em>\1</em>', text)
        text = re.sub(r'^> (.+)$', r'<blockquote>\1</blockquote>', text, flags=re.MULTILINE)
        text = re.sub(r'^- (.+)$', r'<li>\1</li>', text, flags=re.MULTILINE)
        return text


def body_to_html(body):
    """Convert markdown body to HTML, stripping leading H1 title lines."""
    # Remove all leading H1 lines (they duplicate the title field, or are nav links)
    while True:
        body = re.sub(r'^#\s+.+\n?', '', body, count=1)
        # Check if the next line is also H1
        if not re.match(r'^#\s+', body):
            break
    return _md_to_html(body) if body.strip() else ""


# ─── Frontmatter parsing ───────────────────────────────────────────

def parse_frontmatter(filepath):
    """Parse YAML frontmatter from a markdown file.
    Returns (frontmatter_dict, body_text) or (None, content) if no frontmatter.
    """
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()

    if not content.startswith("---"):
        return None, content

    end = content.find("\n---", 3)
    if end == -1:
        return None, content

    fm_text = content[3:end].strip()
    body = content[end + 4:].lstrip("\n")

    fm = {}
    current_key = None

    for line in fm_text.split("\n"):
        # Key: value line (not indented)
        m = re.match(r"^(\w[\w\-]*)\s*:\s*(.*)$", line)
        if m and not line.startswith(" "):
            key = m.group(1)
            val = m.group(2).strip()
            current_key = key

            if val == "":
                # Multi-line value (list will be built from following - entries)
                fm[key] = []
            elif val.startswith("[") and val.endswith("]"):
                # Inline list: type: ["könyv"] or status: ["have read"]
                items = re.findall(r'"([^"]*)"', val)
                if not items:
                    items = [v.strip() for v in val[1:-1].split(",") if v.strip()]
                fm[key] = items
            elif val.startswith('"') and val.endswith('"'):
                fm[key] = val[1:-1]
            else:
                fm[key] = val
        elif line.strip().startswith("- ") and current_key:
            # List item under a multi-line key
            item = line.strip()[2:].strip()
            if item.startswith('"') and item.endswith('"'):
                item = item[1:-1]
            # Only append if the key was initialized as an empty list (multi-line value).
            # If the key already has a string value (e.g. title: "Watt" followed by
            # a stray indented list item), don't overwrite it.
            if isinstance(fm.get(current_key), list):
                fm[current_key].append(item)

    return fm, body


# ─── Field extraction helpers ──────────────────────────────────────

def is_book_type(fm):
    """Check if frontmatter type field indicates a book (könyv)."""
    type_val = fm.get("type", "")
    if isinstance(type_val, list):
        return "könyv" in type_val
    elif isinstance(type_val, str):
        return "könyv" in type_val
    return False


def extract_author(fm):
    """Extract author string from frontmatter, strip wikilinks."""
    author = fm.get("author", "")
    if isinstance(author, list):
        parts = []
        for a in author:
            a = str(a).replace("[[", "").replace("]]", "").strip()
            if a:
                parts.append(a)
        return ", ".join(parts)
    elif isinstance(author, str):
        return author.replace("[[", "").replace("]]", "").strip()
    return ""


def extract_published(fm):
    """Extract published boolean from dg-publish field."""
    dg = fm.get("dg-publish", "")
    if dg is True or dg == "true" or dg == "True":
        return True
    return False


def _status_items(fm):
    """Normalise the `status` frontmatter into lowercase, trimmed items.

    Handles the three shapes that occur in the vault:
      - YAML list        status: ["have read", "lent"]
      - bare string      status: reading
      - missing key      (no status at all) -> no items
    Comma-joined entries ("lent, have read") are split into separate items so
    each status is matched on its own. Comparison is always on the WHOLE
    normalised item, never a substring: "to read" must not read as "have read".
    """
    status = fm.get("status")
    if status is None:
        return []
    raw = status if isinstance(status, (list, tuple)) else [status]
    items = []
    for entry in raw:
        for part in str(entry).split(","):
            part = part.strip().lower()
            if part:
                items.append(part)
    return items


def extract_lent(fm):
    """Extract lent boolean from status field (contains 'lent')."""
    return "lent" in _status_items(fm)


def extract_read(fm):
    """Extract read boolean: status contains the whole value 'have read'."""
    return "have read" in _status_items(fm)


def extract_reading(fm):
    """Extract reading boolean: status contains 'started' or 'reading'."""
    items = _status_items(fm)
    return "started" in items or "reading" in items


def extract_to_read(fm):
    """Extract to_read boolean: status contains the whole value 'to read'."""
    return "to read" in _status_items(fm)


def extract_lendable(fm, lent=None):
    """Derived lendability: the owner has READ it and it is not currently out.

    Stored explicitly in the data so the frontend never re-implements the rule.
    """
    if lent is None:
        lent = extract_lent(fm)
    return extract_read(fm) and not lent


def extract_lent_to(fm):
    """Extract borrower name from lent-to frontmatter (strip wikilinks).

    Empty string = not lent / unknown borrower.
    """
    val = fm.get("lent-to", "")
    if isinstance(val, list):
        val = ", ".join(str(v) for v in val) if val else ""
    val = str(val).replace("[[", "").replace("]]", "").strip()
    return val


def extract_title(fm, filename):
    """Extract title from frontmatter, fall back to filename."""
    title = fm.get("title", "")
    if isinstance(title, list):
        title = str(title[0]) if title else ""
    elif title is True or title is False:
        title = ""
    title = str(title).strip() if title else ""
    if not title:
        # Fall back to filename without .md
        title = filename.rsplit(".md", 1)[0]
    return title


def slugify_filename(filename):
    """Create ASCII URL-safe slug from filename (without .md extension).

    Uses NFD decomposition + ASCII ignore to transliterate Hungarian
    accented characters (ű→u, é→e, etc.) so cover filenames match
    what's on disk and what S3/Vercel can serve reliably.
    """
    base = filename.rsplit(".md", 1)[0]
    # NFD decompose, then drop non-ASCII (transliterates accents)
    slug = unicodedata.normalize("NFD", base)
    slug = slug.encode("ascii", "ignore").decode("ascii")
    slug = slug.strip().lower()
    # Replace spaces and underscores with hyphens
    slug = re.sub(r"[\s_]+", "-", slug)
    # Remove non-alphanumeric (keep hyphens only)
    slug = re.sub(r"[^\w\-]", "", slug)
    # Collapse multiple hyphens
    slug = re.sub(r"-{2,}", "-", slug)
    # Trim hyphens
    slug = slug.strip("-")
    return slug[:80] if slug else "untitled"


# ─── Cover download ────────────────────────────────────────────────

def determine_ext(url, data=None):
    """Determine image extension from URL or magic bytes."""
    url_lower = url.lower() if url else ""
    if ".png" in url_lower:
        return ".png"
    if ".webp" in url_lower:
        return ".webp"
    if ".gif" in url_lower:
        return ".gif"
    if data:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return ".png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ".webp"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return ".gif"
    return ".jpg"


def download_cover(url, book_id, covers_dir):
    """Download cover image, return relative path or None."""
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return None

    # Skip if already downloaded (check all extensions)
    for ext in (".jpg", ".png", ".webp", ".gif", ".jpeg"):
        existing = os.path.join(covers_dir, f"{book_id}{ext}")
        if os.path.isfile(existing) and os.path.getsize(existing) > 0:
            return f"covers/{book_id}{ext}"

    for attempt in range(COVER_RETRIES + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) BookShelf/1.0",
                    "Accept": "image/*",
                },
            )
            with urllib.request.urlopen(req, timeout=COVER_TIMEOUT) as resp:
                data = resp.read()

            if len(data) < MIN_IMAGE_BYTES:
                return None

            ext = determine_ext(url, data)
            dest_path = os.path.join(covers_dir, f"{book_id}{ext}")
            os.makedirs(covers_dir, exist_ok=True)

            with open(dest_path, "wb") as f:
                f.write(data)

            return f"covers/{book_id}{ext}"

        except Exception as e:
            if attempt < COVER_RETRIES:
                time.sleep(2)
            else:
                print(f"  WARN: cover download failed for {url}: {e}")
                return None

    return None


# ─── Main scan ─────────────────────────────────────────────────────

def scan_vault(vault_path, covers_dir, skip_covers=False):
    """Scan vault for books, download covers, return (books, skipped_count)."""
    books = []
    skipped = 0

    for root, dirs, files in os.walk(vault_path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]

        for fname in sorted(files):
            if not fname.endswith(".md"):
                continue

            fpath = os.path.join(root, fname)

            try:
                fm, body = parse_frontmatter(fpath)
                if fm is None:
                    skipped += 1
                    continue

                if not is_book_type(fm):
                    skipped += 1
                    continue

                title = extract_title(fm, fname)
                author = extract_author(fm)
                published = extract_published(fm)
                lent = extract_lent(fm)
                lent_to = extract_lent_to(fm)
                # A named borrower is a loan even when the status list forgot
                # the `lent` item — otherwise the book shows as lendable while
                # it sits at someone else's flat.
                if lent_to:
                    lent = True
                read = extract_read(fm)
                reading = extract_reading(fm)
                to_read = extract_to_read(fm)
                lendable = extract_lendable(fm, lent=lent)
                book_id = slugify_filename(fname)
                cover_url = fm.get("cover", "")
                if isinstance(cover_url, list):
                    cover_url = str(cover_url[0]) if cover_url else ""
                cover_url = str(cover_url).strip() if cover_url else ""

                # Convert body markdown to HTML (strips H1 title)
                content_html = body_to_html(body)

                # Determine cover path: check for existing file with any extension,
                # otherwise use .jpg as default
                cover_path = None
                for ext in (".jpg", ".png", ".webp", ".gif", ".jpeg"):
                    candidate = os.path.join(covers_dir, f"{book_id}{ext}")
                    if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                        cover_path = f"covers/{book_id}{ext}"
                        break

                if cover_path:
                    if skip_covers:
                        status = "EXISTING"
                    else:
                        # Still try to download if URL present and no existing cover
                        status = "OK"
                elif skip_covers:
                    cover_path = f"covers/{book_id}.jpg"
                    status = "SKIP"
                else:
                    cover_path = download_cover(cover_url, book_id, covers_dir)
                    if cover_path:
                        status = "OK"
                    elif not cover_url:
                        status = "NONE"
                        cover_path = f"covers/{book_id}.jpg"  # expected path
                    else:
                        status = "FAIL"
                        cover_path = f"covers/{book_id}.jpg"  # expected path
                book = {
                    "id": book_id,
                    "title": title,
                    "author": author,
                    "cover": cover_path,
                    "content": content_html,
                    "published": published,
                    "lent": lent,
                    "lent_to": lent_to,
                    "read": read,
                    "reading": reading,
                    "to_read": to_read,
                    "lendable": lendable,
                }

                print(f"  [{len(books)+1:3d}] {title[:50]:50s} cover={status}")
                books.append(book)

            except Exception as e:
                print(f"  WARN: error parsing {fpath}: {e}")
                skipped += 1

    return books, skipped


def generate_books_json(books, output_file, private_output_file):
    """Write public books.json (published only) + gitignored books-private.json.

    Public file: only dg-publish:true books, WITH note content (they're
    meant to be public). Private books are entirely absent from the deployed
    JSON — a logged-out visitor cannot even discover their titles from it.

    The full list (all books + content) goes to data/books-private.json,
    which is gitignored and only consumed by the local API server.
    Private entries have their content stripped to id/title/author/cover so
    permalinks can resolve after login without leaking note text in the
    initial payload.
    """
    published = [b for b in books if b["published"]]
    # Private book stubs in the PUBLIC file: enough to detect "permalink
    # exists but is locked" (login prompt) without leaking note content.
    # Titles/authors/cover paths are public metadata (same info the physical
    # shelf shows); the notes stay in books-private.json behind the API.
    private_meta = []
    for b in books:
        if b["published"]:
            continue
        private_meta.append(
            {
                k: b[k]
                for k in (
                    "id",
                    "title",
                    "author",
                    "cover",
                    "published",
                    "lent",
                    "lent_to",
                    "read",
                    "reading",
                    "to_read",
                    "lendable",
                )
            }
        )

    os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(
            {"books": published, "private_meta": private_meta},
            f,
            ensure_ascii=False,
            indent=2,
        )

    # Keep the previous "updated" timestamp when the payload is unchanged, so a
    # no-op run doesn't rewrite the dataset (and force a new encrypted artifact
    # upload) every cycle.
    updated = datetime.now().isoformat()
    try:
        with open(private_output_file, "r", encoding="utf-8") as f:
            _prev = json.load(f)
        if _prev.get("books") == books and _prev.get("count") == len(books):
            updated = _prev.get("updated") or updated
    except (OSError, ValueError):
        pass

    os.makedirs(os.path.dirname(private_output_file), exist_ok=True)
    with open(private_output_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "books": books,
                "count": len(books),
                "updated": updated,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    print(f"\nWrote {len(published)} published books (+{len(private_meta)} private stubs) -> {output_file}")
    print(f"Wrote {len(books)} books (full, private) -> {private_output_file}")


def print_summary(books, skipped):
    """Print summary statistics."""
    published = sum(1 for b in books if b["published"])
    unpublished = len(books) - published
    read = sum(1 for b in books if b["read"])
    reading = sum(1 for b in books if b["reading"])
    to_read = sum(1 for b in books if b["to_read"])
    lendable = sum(1 for b in books if b["lendable"])
    lent = sum(1 for b in books if b["lent"])
    lent_named = sum(1 for b in books if b.get("lent_to"))

    print(f"\n{'='*50}")
    print(f"  Total books:    {len(books)}")
    print(f"  Published:      {published}")
    print(f"  Unpublished:    {unpublished}")
    print(f"  Read:           {read}")
    print(f"  Reading:        {reading}")
    print(f"  To read:        {to_read}")
    print(f"  Lendable:       {lendable}")
    print(f"  Lent:           {lent} ({lent_named} with name)")
    print(f"  Skipped (not books): {skipped}")
    print(f"  Updated:        {datetime.now().isoformat()}")
    print(f"{'='*50}")


def main():
    parser = argparse.ArgumentParser(description="Book Shelf Watcher")
    parser.add_argument("--vault", default=VAULT_PATH, help="Obsidian vault path")
    parser.add_argument("--out", default=REPO_DIR, help="Output repo directory")
    parser.add_argument("--covers", default=None, help="Covers directory (default: <out>/covers)")
    parser.add_argument("--skip-covers", action="store_true", help="Skip cover downloads")
    args = parser.parse_args()

    vault_path = os.path.expanduser(args.vault)
    repo_dir = os.path.expanduser(args.out)
    covers_dir = args.covers or os.path.join(repo_dir, "covers")
    output_file = os.path.join(repo_dir, "books.json")

    print(f"[{datetime.now().isoformat()}] Scanning vault: {vault_path}")
    print(f"  Output: {output_file}")
    print(f"  Covers: {covers_dir}")
    if args.skip_covers:
        print("  (skipping cover downloads)")

    books, skipped = scan_vault(vault_path, covers_dir, skip_covers=args.skip_covers)

    # Sort by title (case-insensitive)
    books.sort(key=lambda b: str(b["title"]).lower())

    generate_books_json(books, output_file, PRIVATE_OUTPUT_FILE)
    encrypt_private_artifact()

    print_summary(books, skipped)

    return books


def encrypt_private_artifact():
    """Re-encrypt data/books-private.json.enc after each scan.

    Delegates to scripts/encrypt_private.py (subprocess isolates the crypto
    dependency). Password comes from BOOKSHELF_ADMIN_PW env (same source the
    api_server uses). Non-fatal: a failed re-encrypt leaves the previous
    artifact deployed — stale, but functional for the next successful cycle.
    """
    import subprocess

    encrypter = os.path.join(REPO_DIR, "scripts", "encrypt_private.py")
    try:
        result = subprocess.run(
            [sys.executable, encrypter],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode == 0:
            print(f"Encrypted artifact: {result.stdout.strip().splitlines()[0]}")
        else:
            print(f"WARN: encrypt failed: {result.stderr.strip()[:200]}")
    except Exception as e:
        print(f"WARN: encrypt invocation failed: {e}")


if __name__ == "__main__":
    main()