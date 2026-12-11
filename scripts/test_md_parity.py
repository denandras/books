#!/usr/bin/env python3
"""Parity test: every book note → sectioned HTML → reader block list.

The reader renders less than a note contains if either conversion layer drops
or escapes a construct. This test runs the *production* pipeline over every
book note in the vault:

    markdown body --scripts/md_to_html.py--> sectioned HTML
    sectioned HTML --extractContentBlocks() lifted from index.html--> blocks

and fails when a construct that is really in the note does not survive.

Checks per note:
  - no escaped generated HTML ("&lt;span", "&quot;wikilink")
  - no stray "!" before a wikilink span (transclusion rendering)
  - every "## ", "### ", "#### " source line produced a heading block
  - nested list items keep their parent and children distinguishable
  - "- [ ]" / "- [x]" produce a checkbox marker, never a literal "[ ]"
  - emphasised text (**bold**, *italic*) survives as run-level emphasis

Run:  python3 scripts/test_md_parity.py
Needs: playwright with chromium (the block extractor is real page JS).
Exit: 0 = all notes pass, 1 = parity failure, 2 = harness problem.
"""

import os
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(SCRIPT_DIR)
VAULT_DIR = os.path.expanduser("~/obsidian")
INDEX_HTML = os.path.join(REPO_DIR, "index.html")

sys.path.insert(0, SCRIPT_DIR)

from watcher import SKIP_DIRS, body_to_html, is_book_type, parse_frontmatter  # noqa: E402
from md_to_html import SECTION_LABELS, SECTION_MAP  # noqa: E402

HEADING_RE = re.compile(r"^(#{2,4})\s+(.+?)\s*#*\s*$")
WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
CHECKBOX_SRC_RE = re.compile(r"^\s*[-*+]\s\[[ xX]\]", re.MULTILINE)
BOLD_SRC_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*")
ITALIC_SRC_RE = re.compile(r"(?<!\*)\*(?!\*)(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")

BLOCK_READER_START = "const CHECKBOX_PREFIX_RE"
BLOCK_READER_FN = "function extractContentBlocks(html)"


# ─── Discovery ─────────────────────────────────────────────────────

def find_book_notes(vault=VAULT_DIR):
    """Every note the watcher would turn into a book (same rules, same dirs)."""
    notes = []
    for root, dirs, files in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in sorted(files):
            if not fname.endswith(".md"):
                continue
            path = os.path.join(root, fname)
            try:
                fm, body = parse_frontmatter(path)
            except OSError:
                continue
            if fm is not None and is_book_type(fm):
                notes.append((path, body))
    return notes


# ─── Source-side expectations ──────────────────────────────────────

def _plain(text):
    """Strip Obsidian/markdown markup so source and rendered text compare."""
    text = WIKILINK_RE.sub(lambda m: (m.group(2) or m.group(1)), text)
    text = re.sub(r"[*_`~]", "", text)
    return text.strip()


def _norm(text):
    return re.sub(r"[^0-9a-záéíóöőúüű]+", "", _plain(text).lower())


def source_headings(body):
    """Display text each "##"/"###"/"####" line should produce, fences skipped."""
    headings = []
    in_fence = False
    for line in body.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = HEADING_RE.match(line)
        if not m:
            continue
        header = _plain(m.group(2))
        if m.group(1) == "###":
            key = SECTION_MAP.get(header.lower())
            label = SECTION_LABELS.get(key) if key else None
            if label:
                header = label
        headings.append(header)
    return headings


# ─── Reader-side harness ───────────────────────────────────────────

def reader_js_source():
    """The production block extractor plus the helpers it calls."""
    with open(INDEX_HTML, "r", encoding="utf-8") as f:
        src = f.read()
    start = src.index(BLOCK_READER_START)
    fn_start = src.index(BLOCK_READER_FN, start)
    i = src.index("{", fn_start)
    depth = 0
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1
    raise RuntimeError("unterminated extractContentBlocks in index.html")


READER_CALL = """([src, html]) => {
  const factory = new Function(src + "\\nreturn extractContentBlocks;");
  const extract = factory();
  const probe = document.createElement("div");
  probe.innerHTML = html;
  // A list item's own text = its text minus nested lists / pre blocks, which
  // the reader lifts out as separate blocks.
  const ownText = (li) => {
    const clone = li.cloneNode(true);
    clone.querySelectorAll("ul, ol, pre, h1, h2, h3, h4, h5, h6").forEach((node) => node.remove());
    return clone.textContent.trim();
  };
  const items = Array.from(probe.querySelectorAll("li"));
  const headings = Array.from(probe.querySelectorAll("h1,h2,h3,h4,h5,h6"));
  return {
    blocks: extract(html),
    li: items.filter(ownText).length,
    nestedLi: items.filter((li) => li.parentElement.closest("li") && ownText(li)).length,
    headings: headings.filter((h) => h.textContent.trim()).length,
    checkboxes: (probe.textContent.match(/\\[[ xX]\\]/g) || []).length,
  };
}"""


def extract_blocks(js_source, html_docs):
    """Run the reader's own extractor over each HTML document."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP: playwright is not installed (pip install playwright)", file=sys.stderr)
        raise SystemExit(2)

    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content("<!doctype html><html><body></body></html>")
        for html in html_docs:
            results.append(page.evaluate(READER_CALL, [js_source, html]))
        browser.close()
    return results


# ─── Checks ────────────────────────────────────────────────────────

def check_note(path, body, html, blocks, dom):
    """Return a list of human-readable parity failures for one note."""
    failures = []
    name = os.path.basename(path)

    # (a) generated HTML must never be escaped into literal tag text.
    for needle, label in (("&lt;span", "&lt;span"), ("&quot;wikilink", "&quot;wikilink")):
        if needle in html:
            failures.append("escaped tag leak: %s x%d" % (label, html.count(needle)))

    # (b) a transclusion must not leave its "!" behind.
    if re.search(r'!\s*<span class="wikilink"', html):
        failures.append("stray '!' before a wikilink span")

    # (c) every source heading must reach the reader as a heading block.
    heading_blocks = [b for b in blocks if b.get("type") in ("heading-lg", "heading-sm")]
    heading_texts = [_norm(b.get("text", "")) for b in heading_blocks]
    expected = source_headings(body)
    for header in expected:
        key = _norm(header)
        if key and not any(key in seen for seen in heading_texts):
            failures.append("lost heading: %r" % header)
    if len(heading_blocks) < len(expected):
        failures.append("heading blocks %d < source headings %d"
                        % (len(heading_blocks), len(expected)))
    if len(heading_blocks) != dom.get("headings", len(heading_blocks)):
        failures.append("reader headings %d != HTML headings %d (H2/H3/H4 dropped?)"
                        % (len(heading_blocks), dom.get("headings")))

    # (d) nested list items keep their parent, their children and their depth.
    list_blocks = [b for b in blocks if b.get("type") == "list"]
    nested = [b for b in list_blocks if (b.get("level") or 0) > 0]
    if len(list_blocks) != dom.get("li", len(list_blocks)):
        failures.append("reader list blocks %d != HTML <li> %d"
                        % (len(list_blocks), dom.get("li")))
    if len(nested) < dom.get("nestedLi", len(nested)):
        failures.append("nested depth lost: %d nested <li> in HTML, %d nested blocks"
                        % (dom.get("nestedLi"), len(nested)))
    if nested:
        for index, child in enumerate(list_blocks):
            if (child.get("level") or 0) == 0:
                continue
            parent_text = None
            for previous in reversed(list_blocks[:index]):
                if (previous.get("level") or 0) < (child.get("level") or 0):
                    parent_text = _norm(previous.get("text", ""))
                    break
            child_text = _norm(child.get("text", ""))
            if parent_text and child_text and child_text in parent_text:
                failures.append("nested item merged into its parent: %r"
                                % child.get("text", "")[:60])
                break
        if not any((b.get("level") or 0) == 0 for b in list_blocks):
            failures.append("nested list has no level-0 parent block")

    # (e) checkboxes: a real marker, never literal "[ ]" text.
    if CHECKBOX_SRC_RE.search(body):
        for block in blocks:
            text = block.get("text", "")
            if "[ ]" in text or text.lstrip().lower().startswith("[x]"):
                failures.append("literal checkbox text: %r" % text[:60])
                break
        if not any(b.get("marker") in ("checkbox", "checkbox-done") for b in blocks):
            failures.append("checkbox items produced no checkbox marker")

    # (f) emphasis survives as run-level styling.
    if BOLD_SRC_RE.search(body):
        bold_text = [_norm(m.group(1)) for m in BOLD_SRC_RE.finditer(body)]
        if not any(run.get("bold") for block in blocks
                   for run in (block.get("runs") or [])):
            failures.append("bold text lost (%d source occurrences)" % len(bold_text))
    italic_hits = [m for m in ITALIC_SRC_RE.finditer(body) if m.group(1).strip()]
    if italic_hits:
        italic_text = [_norm(m.group(1)) for m in italic_hits]
        if not any(run.get("italic") for block in blocks
                   for run in (block.get("runs") or [])):
            failures.append("italic text lost (%d source occurrences)" % len(italic_text))

    # (g) no markup fragments anywhere in reader text.
    markup_re = re.compile(r"</?[a-zA-Z][^<>]*>|&lt;|&quot;|&amp;lt;")
    for block in blocks:
        text = block.get("text", "")
        if markup_re.search(text):
            failures.append("markup in block text: %r" % text[:60])
            break

    return failures, {
        "blocks": len(blocks),
        "headings": len(expected),
        "lists": len(list_blocks),
        "nested": len(nested),
        "checkboxes": sum(1 for b in blocks
                          if b.get("marker") in ("checkbox", "checkbox-done")),
    }


def main():
    notes = find_book_notes()
    if not notes:
        print("FAIL: no book notes found under %s" % VAULT_DIR, file=sys.stderr)
        return 2

    js_source = reader_js_source()
    docs = [body_to_html(body) for _, body in notes]
    probes = extract_blocks(js_source, docs)

    print("%-58s %6s %8s %6s  %s" % ("note", "blocks", "headings", "nested", "result"))
    print("-" * 88)

    failures = 0
    totals = {"blocks": 0, "headings": 0, "lists": 0, "nested": 0, "checkboxes": 0}
    for (path, body), html, probe in zip(notes, docs, probes):
        blocks = probe["blocks"]
        problems, stats = check_note(path, body, html, blocks, probe)
        for key in totals:
            totals[key] += stats[key]
        label = os.path.basename(path)
        if len(label) > 58:
            label = label[:55] + "..."
        status = "PASS" if not problems else "FAIL"
        print("%-58s %6d %8d %6d  %s" % (label, stats["blocks"], stats["headings"],
                                         stats["nested"], status))
        for problem in problems[:5]:
            print("    - %s" % problem)
        if problems:
            failures += 1

    print("-" * 88)
    print("notes: %d   passed: %d   failed: %d"
          % (len(notes), len(notes) - failures, failures))
    print("blocks: %d   headings: %d   lists: %d   nested: %d   checkboxes: %d"
          % (totals["blocks"], totals["headings"], totals["lists"],
             totals["nested"], totals["checkboxes"]))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
