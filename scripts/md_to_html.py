#!/usr/bin/env python3
"""
Markdown-to-HTML converter for book notes.

Uses the standard Python `markdown` library with extensions for tables,
fenced code, and smart typography. Handles Obsidian-specific syntax
(wikilinks, inline fields, idézet:: quotes) and wraps the output in a
div per section so it can be embedded in the 3D book page.

Sections recognised (Hungarian headings in the vault):
  ### Idézetek     → <div class="book-section" data-section="quotes">
  ### Vélemény     → <div class="book-section" data-section="opinion">
  ### Említések    → <div class="book-section" data-section="mentions">
  ### Idegen szavak→ <div class="book-section" data-section="foreign-words">
  ### (other)      → <div class="book-section" data-section="other">

Usage:
    from md_to_html import BookMarkdownConverter
    conv = BookMarkdownConverter()
    html = conv.convert(body_markdown)
    # → {"html": "<div class=\"book-content\">...</div>",
    #    "sections": {"quotes": "...", "opinion": "...", ...}}
"""

import re
import html as html_lib
import markdown


# Map Hungarian section headers to English keys
SECTION_MAP = {
    "idézetek": "quotes",
    "vélemény": "opinion",
    "említések": "mentions",
    "idegen szavak": "foreign-words",
    "ami megfogott benne": "highlights",
}

# Hungarian section headers → display labels
SECTION_LABELS = {
    "quotes": "Idézetek",
    "opinion": "Vélemény",
    "mentions": "Említések",
    "foreign-words": "Idegen szavak",
    "highlights": "Amit megfogott",
}


_WIKILINK_RE = re.compile(r'!?\[\[([^\[\]]+?)\]\]')
_WIKILINK_TOKEN_RE = re.compile(r'⟦WIKI(\d+)⟧')


def _preprocess_wikilinks(md_text, targets=None):
    """Lift Obsidian [[wikilinks]] / ![[embeds]] out to placeholder tokens.

    Returns (text_with_tokens, targets). Tokens let the other pre-processors
    escape their own text without escaping HTML we generated ourselves; see
    _preprocess_obsidian_syntax for the restore step.
    """
    if targets is None:
        targets = []

    def stash(m):
        alias = m.group(1)
        label = alias.split("|", 1)[1] if "|" in alias else alias
        targets.append(label.strip() or alias.strip())
        return f'⟦WIKI{len(targets) - 1}⟧'

    return _WIKILINK_RE.sub(stash, md_text), targets


def _restore_wikilinks(md_text, targets):
    """Turn wikilink placeholder tokens into span HTML (never escaped again)."""
    def restore(m):
        idx = int(m.group(1))
        label = targets[idx] if idx < len(targets) else ""
        return f'<span class="wikilink">{html_lib.escape(label)}</span>'

    return _WIKILINK_TOKEN_RE.sub(restore, md_text)


def _preprocess_obsidian_syntax(md_text):
    """Run the Obsidian pre-processors in an order that never escapes our HTML.

    Wikilinks and transclusions are stashed as tokens first, so the inline-field
    and idézet pre-processors can escape their own text while the generated
    spans stay intact. Tokens are restored by _restore_wikilinks *after* the
    markdown pass, so a wikilink that lands inside a code block is still
    rendered as a span (never as escaped tag text).

    A transclusion (![[x]]) renders as the same plain wikilink span as [[x]]:
    the reader shows the target name, never a stray "!" prefix.

    Returns (text_with_tokens, targets).
    """
    md_text, targets = _preprocess_wikilinks(md_text)
    md_text = _normalise_tab_lists(md_text)
    md_text = _preprocess_inline_fields(md_text)
    # A line that holds nothing but a wikilink/transclusion is its own line in
    # the note; keep it its own paragraph instead of letting it merge with the
    # next line.
    md_text = re.sub(r'^(⟦WIKI\d+⟧)\s*$', r'\1\n', md_text, flags=re.MULTILINE)
    md_text = _preprocess_idezet_quotes(md_text)
    return md_text, targets


def _normalise_tab_lists(md_text):
    """Turn tab-indented list items into space-indented ones.

    Obsidian accepts tabs for list indentation, but Python-Markdown reads a
    tab-indented line after a blank line as an indented code block, which turns
    a real nested bullet into a <pre> block. Two spaces per tab is enough for
    Markdown to see a list item again.
    """
    return re.sub(r'^(\t+)([-*+]\s)', lambda m: "  " * len(m.group(1)) + m.group(2),
                  md_text, flags=re.MULTILINE)


def _preprocess_inline_fields(md_text):
    """Convert key:: value lines to styled spans.

    Each inline field is a line of its own in the note, so the span keeps a
    blank line before the next line: Markdown would otherwise glue consecutive
    lines (and the transclusion that usually follows) into one run-on
    paragraph, which is not what the note says.
    """
    def replacer(m):
        key = html_lib.escape(m.group(1))
        value = html_lib.escape(m.group(2))
        return f'<span class="inline-field"><b>{key}</b>: {value}</span>\n'
    return re.sub(r'^(\w+)::\s*(.+)$', replacer, md_text, flags=re.MULTILINE)


def _preprocess_idezet_quotes(md_text):
    """Convert > idézet:: text blockquotes into styled blockquote elements.
    
    Obsidian format:
        > idézet:: Some quote text here.
    
    Becomes:
        <blockquote class="book-quote"><p>Some quote text here.</p></blockquote>
    """
    lines = md_text.split('\n')
    result = []
    in_quote = False
    quote_buffer = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith('>'):
            content = re.sub(r'^>\s*', '', line)
            # Remove "idézet::" prefix if present
            content = re.sub(r'^idézet::\s*', '', content)
            content = content.strip()
            if content:
                quote_buffer.append(content)
            in_quote = True
        else:
            if in_quote and quote_buffer:
                quote_html = html_lib.escape(' '.join(quote_buffer))
                # Convert markdown emphasis inside quotes: *text* → <em>text</em>, **text** → <strong>text</strong>
                quote_html = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', quote_html)
                quote_html = re.sub(r'\*(.+?)\*', r'<em>\1</em>', quote_html)
                result.append(f'\n\n<blockquote class="book-quote"><p>{quote_html}</p></blockquote>\n\n')
                quote_buffer = []
                in_quote = False
            result.append(line)

    if quote_buffer:
        quote_html = html_lib.escape(' '.join(quote_buffer))
        quote_html = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', quote_html)
        quote_html = re.sub(r'\*(.+?)\*', r'<em>\1</em>', quote_html)
        result.append(f'\n\n<blockquote class="book-quote"><p>{quote_html}</p></blockquote>\n\n')

    return '\n'.join(result)


def _split_sections(md_text):
    """Split markdown body into sections by ### headers.
    
    Returns list of (section_key, section_label, content_md).
    Preamble (before first ###) is returned with key=None.
    """
    parts = re.split(r'^###\s+(.+)$', md_text, flags=re.MULTILINE)
    
    sections = []
    # parts[0] = preamble, then alternating (header, content)
    if parts[0].strip():
        sections.append((None, None, parts[0].strip()))
    
    for i in range(1, len(parts) - 1, 2):
        header = parts[i].strip()
        content = parts[i + 1].strip() if i + 1 < len(parts) else ""
        header_lower = header.lower().strip()
        section_key = SECTION_MAP.get(header_lower, header_lower)
        sections.append((section_key, header, content))
    
    return sections


def _markdown_to_clean_html(md_text):
    """Convert markdown to clean HTML using the standard markdown library."""
    md = markdown.Markdown(
        extensions=[
            "fenced_code",
            "tables",
            "smarty",
            "sane_lists",
        ],
        output_format="html5",
    )
    html = md.convert(md_text)
    # Reset for next use (Markdown is stateful)
    md.reset()
    return html


class BookMarkdownConverter:
    """Convert book note markdown to structured HTML for the 3D page."""
    
    def convert(self, body_md):
        """
        Convert the body markdown of a book note.
        
        Returns a dict:
            {
                "html": "<div class='book-content'>...</div>",  # full HTML
                "sections": {  # per-section HTML
                    "quotes": "<div ...>...</div>",
                    "opinion": "<div ...>...</div>",
                    ...
                }
            }
        """
        sections_md = _split_sections(body_md)
        
        full_html_parts = ['<div class="book-content">']
        section_htmls = {}
        
        for section_key, label, content_md in sections_md:
            if not content_md and section_key is None:
                continue
            
            # Preprocess Obsidian-specific syntax
            content_md, wiki_targets = _preprocess_obsidian_syntax(content_md)
            
            # Convert to HTML
            section_html = _markdown_to_clean_html(content_md)
            # Restore wikilink tokens after markdown so generated spans are
            # never escaped by the converter.
            section_html = _restore_wikilinks(section_html, wiki_targets)
            
            if section_key is None:
                # Preamble — wrap without a data-section attribute
                full_html_parts.append(
                    f'<div class="book-section book-preamble">{section_html}</div>'
                )
            else:
                label_display = SECTION_LABELS.get(section_key, label)
                wrapped = (
                    f'<div class="book-section" data-section="{html_lib.escape(section_key)}">'
                    f'<h3 class="book-section-title">{html_lib.escape(label_display)}</h3>'
                    f'{section_html}'
                    f'</div>'
                )
                full_html_parts.append(wrapped)
                section_htmls[section_key] = wrapped
        
        full_html_parts.append('</div>')
        
        return {
            "html": '\n'.join(full_html_parts),
            "sections": section_htmls,
        }


def convert_markdown_to_html(body_md):
    """Convenience function: returns just the full HTML string."""
    conv = BookMarkdownConverter()
    return conv.convert(body_md)["html"]


if __name__ == "__main__":
    import sys
    import json
    
    if len(sys.argv) > 1:
        with open(sys.argv[1], "r", encoding="utf-8") as f:
            md = f.read()
        conv = BookMarkdownConverter()
        result = conv.convert(md)
        print(result["html"])
        print("\n--- SECTIONS ---", file=sys.stderr)
        for key, html in result["sections"].items():
            print(f"  {key}: {len(html)} chars", file=sys.stderr)
    else:
        print("Usage: python3 md_to_html.py <file.md>", file=sys.stderr)