"""Render a structured quote locally with Chromium's paged-media engine."""
import argparse
from html import escape
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


def markup(data):
    def field(obj, key, required=False):
        value = obj.get(key, "")
        if not isinstance(value, str) or (required and not value.strip()):
            raise ValueError(f"Expected text for {key}")
        return escape(value.strip())

    issuer = field(data, "issuer", True)
    title = field(data, "title", True)
    recipient = field(data, "recipient", True)
    paper = data.get("paper", "Letter")
    if paper not in {"Letter", "A4"}:
        raise ValueError("Choose Letter or A4")
    if not isinstance(data.get("sections"), list) or not data["sections"]:
        raise ValueError("Include at least one section")
    # CSS string escapes keep even quotes, line breaks and markup literal.
    footer = " · ".join(filter(None, [data["issuer"], data.get("number")]))
    footer_css = "".join(f"\\{ord(char):x} " for char in footer)
    css = (Path(__file__).resolve().parents[1] / "quote.css").read_text()
    css = css.replace("__PAPER__", paper).replace("__FOOTER__", footer_css)
    contact = field(data, "contact")
    metadata = [("Prepared for", recipient + ("<br>" + contact if contact else ""))]
    for key, label in [("issued", "Issued"), ("valid_until", "Valid through")]:
        if value := field(data, key):
            metadata.append((label, value))
    number = field(data, "number")
    ref = "Quote" + (f" · {number}" if number else "")
    parts = [f'<!doctype html><meta charset="utf-8"><title>{title}</title><style>{css}</style>',
             f'<header><div class="brand"><span>{issuer}</span><span class="kind">{ref}</span></div>',
             f'<h1>{title}</h1><dl>']
    for label, value in metadata:
        parts.append(f"<div><dt>{label}</dt><dd>{value}</dd></div>")
    parts.append(f'</dl></header><p>{field(data, "intro")}</p>')
    for section in data["sections"]:
        heading = field(section, "heading", True)
        amount = field(section, "amount")
        page = ' class="new-page"' if section.get("new_page") else ""
        parts.append(f"<section{page}>")
        if amount:
            parts.append(f'<h2 class="with-price"><span>{heading}</span><span class="amount">{amount}</span></h2>')
        else:
            parts.append(f"<h2>{heading}</h2>")
        for item in section.get("items", []):
            label = field(item, "label")
            body = field(item, "text")
            price = field(item, "amount")
            detail = (f"<strong>{label}</strong> " if label else "") + body
            if price:
                parts.append(f'<div class="item with-price"><p>{detail}</p><strong class="amount">{price}</strong></div>')
            else:
                parts.append(f'<div class="item"><p>{detail}</p></div>')
        parts.append("</section>")
    if signer := field(data, "signer"):
        parts.append(f'<p class="sign"><strong>{signer}</strong><br>{issuer}</p>')
    return "\n".join(parts)


def browser():
    for executable in ("chromium", "google-chrome", "chromium-browser"):
        path = shutil.which(executable)
        if path:
            return path
    for applications in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("Google Chrome", "Chromium"):
            path = applications / f"{name}.app" / "Contents/MacOS" / name
            if path.is_file():
                return str(path)
    raise ValueError("Install Chromium or Google Chrome to render a quote PDF.")


def render(source, output):
    html = markup(json.loads(source.read_text(encoding="utf-8")))
    if output.suffix.lower() != ".pdf":
        raise ValueError("Choose a .pdf output file")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        work = Path(directory).resolve()
        (work / "quote.html").write_text(html, encoding="utf-8")
        pdf = work / "quote.pdf"
        subprocess.run([browser(), "--headless", "--disable-gpu", "--disable-extensions",
                        "--no-first-run", "--disable-background-networking",
                        f"--user-data-dir={work / 'profile'}", "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf}", (work / "quote.html").as_uri()],
                       check=True, timeout=60, stdout=subprocess.DEVNULL)
        if not pdf.is_file() or not pdf.stat().st_size:
            raise ValueError("Chromium produced no PDF")
        pdf.replace(output)
    print(f"Created PDF: {output.resolve()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    render(args.source, args.output)
