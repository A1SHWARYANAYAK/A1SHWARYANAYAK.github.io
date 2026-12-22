"""Build papers.json from the PDFs in the research_notes repository.

Usage: python scripts/sync_papers.py <notes_dir> [papers.json]

Expected PDF layout (the one already used for papers 1-10):
    6. Topic heading                      <- bold, numbered
    Paper: Title of the paper
    Summary paragraph...
    Overall Research Theme                <- optional
    Paragraph...
    Original Research Links               <- optional, numbered, clickable

Month for each set: a month in the file name ("... Jan 2027.pdf") wins, then the
month already published, then the date the PDF was first added to the notes repo.
Any problem stops the run before papers.json is touched.
"""
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pymupdf

MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
HEADING = re.compile(r"^(\d+)\.\s*(.+)$")
RANGE = re.compile(r"(\d+)\s*[-\u2013]\s*(\d+)")


class NotesError(Exception):
    pass


def rows(doc):
    """Text lines in reading order; pieces on the same baseline are joined."""
    out = []
    for page in doc:
        found = []
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                spans = [s for s in line["spans"] if s["text"].strip()]
                if spans:
                    found.append((line["bbox"], spans))
        found.sort(key=lambda f: (f[0][1], f[0][0]))
        page_rows = []
        for box, spans in found:
            middle = (box[1] + box[3]) / 2
            if page_rows and page_rows[-1]["top"] < middle < page_rows[-1]["bottom"]:
                page_rows[-1]["spans"] += [(box[0], s) for s in spans]
            else:
                page_rows.append({"page": page.number, "top": box[1], "bottom": box[3],
                                  "spans": [(box[0], s) for s in spans]})
        links = [l for l in page.get_links() if l.get("uri")]
        for row in page_rows:
            spans = [s for _, s in sorted(row["spans"], key=lambda p: p[1]["bbox"][0])]
            text = re.sub("[\u200b\u200c\u200d\u2060\ufeff\u00ad]", "", " ".join(s["text"] for s in spans))  # invisible characters
            row["text"] = re.sub(r"\s+", " ", text).strip()
            row["bold"] = all("bold" in s["font"].lower() or s["flags"] & 16 for s in spans)
            row["italic"] = all(re.search("italic|oblique", s["font"].lower()) or s["flags"] & 2 for s in spans)
            row["size"] = max(s["size"] for s in spans)
            row["link"] = next((clean_link(l["uri"]) for l in links
                                if row["top"] < (l["from"].y0 + l["from"].y1) / 2 < row["bottom"]), None)
        out += page_rows
    return out


def clean_link(uri):
    parsed = urlparse(uri)
    if parsed.netloc.endswith("google.com") and parsed.path == "/url":
        uri = parse_qs(parsed.query).get("q", [uri])[0]
    return uri if urlparse(uri).scheme in ("http", "https") else None


def join(parts):
    text = ""
    for part in parts:
        # A line ending in a hyphen is a split compound ("real-" + "world").
        text += part if not text or re.search(r"\w-$", text) else " " + part
    return text.strip()


def parse(path):
    with pymupdf.open(path) as doc:
        lines = rows(doc)
    papers, theme, links = [], [], {}
    state, link_number, previous = None, None, None
    for row in lines:
        text, heading = row["text"], HEADING.match(row["text"])
        gap = (previous is None or row["page"] != previous["page"]
               or row["top"] - previous["bottom"] > row["size"] * 0.8)
        previous = row
        if re.match(r"overall research theme", text, re.I):
            state = "theme"
        elif re.match(r"original research links?", text, re.I):
            state = "links"
        elif state == "links":
            if heading:
                link_number = int(heading[1])
            if link_number and row["link"]:
                links.setdefault(link_number, row["link"])
        elif row["bold"] and heading:
            papers.append({"number": int(heading[1]), "topic": [heading[2]], "title": [], "summary": []})
            state = "topic"
        elif state == "topic" and re.match(r"paper\s*:", text, re.I):
            papers[-1]["title"].append(re.sub(r"^paper\s*:\s*", "", text, flags=re.I))
            papers[-1]["link"] = row["link"]
            title_italic = row["italic"]
            state = "title"
        elif state == "topic" and row["bold"]:
            papers[-1]["topic"].append(text)
        elif state == "title" and (row["italic"] if title_italic else not gap):
            papers[-1]["title"].append(text)
        elif state in ("title", "summary"):
            state = "summary"
            papers[-1]["summary"].append(text)
        elif state == "theme":
            theme.append(text)
    for p in papers:
        for key in ("topic", "title", "summary"):
            p[key] = join(p[key])
            if not p[key]:
                raise NotesError(f"{path.name}: paper {p['number']} has no {key}. Check it follows the usual layout.")
        p["link"] = links.get(p["number"]) or p.get("link")
    return papers, join(theme)


def month_in_name(name):
    m = re.search(r"(" + "|".join(MONTHS) + r")[a-z]*[\s_,-]*(20\d\d)", name, re.I)
    return f"{m[2]}-{MONTHS.index(m[1].lower()) + 1:02d}" if m else None


def month_added(path):
    log = subprocess.run(["git", "log", "--follow", "--diff-filter=A", "--format=%aI", "--", path.name],
                         cwd=path.parent, capture_output=True, text=True, check=True).stdout.split()
    if not log:
        raise NotesError(f"{path.name}: could not find when it was added.")
    return datetime.fromisoformat(log[-1]).astimezone(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m")


def build(notes_dir, old):
    known_month = {p["number"]: s["month"] for s in old["sets"] for p in s["papers"]}
    known_link = {p["number"]: p.get("link") for s in old["sets"] for p in s["papers"]}
    sets, seen = {}, {}
    for path in sorted(Path(notes_dir).rglob("*.pdf")):
        papers, theme = parse(path)
        expected = RANGE.search(path.stem)
        if not papers and not expected:
            print(f"Skipped {path.name}: no numbered papers in it.")
            continue
        numbers = [p["number"] for p in papers]
        if expected and numbers != list(range(int(expected[1]), int(expected[2]) + 1)):
            raise NotesError(f"{path.name}: the name says {expected[0]} but I found papers {numbers}.")
        for n in numbers:
            if n in seen:
                raise NotesError(f"Paper {n} is in both {seen[n]} and {path.name}.")
            seen[n] = path.name
        month = month_in_name(path.stem) or known_month.get(numbers[0]) or month_added(path)
        for p in papers:
            p["link"] = p["link"] or known_link.get(p["number"])
        entry = sets.setdefault(month, {"month": month, "theme": "", "papers": []})
        entry["theme"] = (entry["theme"] + " " + theme).strip()
        entry["papers"] += papers
        print(f"{path.name}: papers {numbers[0]}-{numbers[-1]} -> {month}")
    if not sets:
        raise NotesError("No paper PDFs found, so the site was left alone.")
    for entry in sets.values():
        entry["papers"].sort(key=lambda p: p["number"])
    return {"sets": [sets[m] for m in sorted(sets, reverse=True)]}


def main():
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "papers.json")
    old = json.loads(out.read_text("utf-8")) if out.exists() else {"sets": []}
    try:
        new = build(sys.argv[1], old)
    except NotesError as e:
        sys.exit(f"::error::{e}")
    out.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", "utf-8")


if __name__ == "__main__":
    main()
