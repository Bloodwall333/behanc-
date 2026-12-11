"""Deterministic research routes, without invented findings or AI credentials."""
from __future__ import annotations

import hashlib
import json
import io
from pathlib import Path
import re
import textwrap
from urllib.parse import quote_plus

from .common import domain_name, stamp

TOOLS = [
    {"name": "DorkSearch PRO (query builder)", "url": "https://dorksearch.pro/", "use": "Browser-side Google operator builder, not an automated news API. Use only indexed public records."},
    {"name": "Boitatá OSINT (source directory)", "url": "https://boitata.app.br/osint", "use": "Curated directory of third-party public OSINT sources; check availability, privacy and permission separately."},
    {"name": "Sherlock", "url": "https://github.com/sherlock-project/sherlock", "use": "Public username candidates; run /sherlock USERNAME."},
    {"name": "Maigret", "url": "https://github.com/soxoj/maigret", "use": "Independent username cross-check; review matches manually."},
    {"name": "SpiderFoot", "url": "https://github.com/smicallef/spiderfoot", "use": "Public-source correlation; select passive modules only."},
    {"name": "theHarvester", "url": "https://github.com/laramies/theHarvester", "use": "Public domain/source discovery; respect each source's terms."},
    {"name": "dnspython", "url": "https://github.com/rthalley/dnspython", "use": "DNS verification; /domain provides a built-in passive route."},
]


def make_plan(objective):
    objective = " ".join(objective.split())[:240]
    if len(objective) < 3:
        raise ValueError("Describe the investigation in at least three characters.")
    lowered = objective.casefold()
    try:
        domain = domain_name(objective)
    except ValueError:
        domain = ""
    kind = "domain" if domain else ("fraud" if any(x in lowered for x in ("golp", "scam", "fraud")) else "topic")
    exact = objective.replace('"', " ").strip()
    match = re.search(r"(?:ex[- ]?presidente|presidente|senador|deputado|ministro|empres[aá]rio|juiz|jornalista)\s+(?:do\s+|da\s+)?([A-ZÀ-Ý][\wÀ-ÿ]+(?:\s+[A-ZÀ-Ý][\wÀ-ÿ]+){1,5})", objective)
    subject = match.group(1).strip() if match else exact
    if len(subject) < 3:
        subject = exact
    queries = [f'"{subject}"', f'"{subject}" site:gov.br', f'"{subject}" filetype:pdf',
               f'"{subject}" site:github.com', f'"{subject}" (report OR comunicado OR alerta)']
    if domain:
        queries = [f'site:{domain}', f'"{domain}"', f'"{domain}" site:github.com', f'"{domain}" (alert OR alerta)']
    branches = [
        {"name": "Scope and hypotheses", "steps": ["Define the question and time window.", "Use 5W1H (who, what, where, when, why, how) and a bounded scope.", "Use ACH: competing hypotheses, disconfirming tests, and unknowns."]},
        {"name": "Public identifiers", "steps": ["Extract public names, aliases, organisations, domains and relationships; label unverified links.", "Run /sherlock for an exact username or /domain for a domain.", "A shared username is a candidate, never proof of identity."]},
        {"name": "Sources and search", "steps": ["Prioritize primary records, official releases, source diversity and publication dates.", "Use DorkSearch PRO to build public-index queries; Boitatá is a source directory, not an automated API.", "Use only public pages; respect denied or rate-limited sources."]},
        {"name": "Timeline and evidence", "steps": ["Build a time-ordered event ledger with source URL, publication date and retrieval time.", "Preserve original files and compute a SHA-256 fingerprint.", "Build a timeline; label gaps and changes explicitly."]},
        {"name": "Correlation", "steps": ["Construct a public entity-relation graph: node, connection, supporting URL, confidence.", "Record corroboration and contradictions separately.", "Do not infer an identity from a username or location alone."]},
        {"name": "Review and conclusion", "steps": ["Apply SIFT / CRAAP checks to claims: origin, recency, relevance and independent corroboration.", "Mark blocked, missing or uncertain results as inconclusive.", "Export the case and record the reason for closure."]},
    ]
    if kind == "fraud":
        branches[2]["steps"].insert(0, "Check official consumer/regulator alerts; an allegation is not a finding.")
        branches[3]["steps"].append("Keep payment receipts and personal contact details private; do not publish them.")
    frameworks = [
        {"name": "OSINT intelligence cycle", "phase": "Define -> Collect -> Process -> Analyse -> Verify -> Report", "status": "planned"},
        {"name": "5W1H", "phase": "Who / What / Where / When / Why / How", "status": "planned"},
        {"name": "ACH", "phase": "Competing hypotheses; collect disconfirming evidence", "status": "planned"},
        {"name": "SIFT", "phase": "Stop, investigate the source, find coverage, trace claims", "status": "planned"},
        {"name": "Link analysis", "phase": "Public entities, source-backed relations, unknown edges", "status": "planned"},
    ]
    return {"objective": objective, "subject": subject, "kind": kind, "created": stamp(), "branches": branches,
            "frameworks": frameworks, "limits": {"depth": 2, "max_sources": 40, "max_hypotheses": 4},
            "queries": queries, "tools": TOOLS, "method": "Rule-based public-source plan; no automated allegation or identity attribution."}


def search_url(query):
    return "https://www.google.com/search?q=" + quote_plus(query)


def _font(size, bold=False):
    from PIL import ImageFont
    choices = (["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/system/fonts/Roboto-Bold.ttf"] if bold else
               ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/system/fonts/Roboto-Regular.ttf"])
    for path in choices:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def render_map(case, path):
    """Local exact PNG; no external diagram service receives the investigation."""
    from PIL import Image, ImageDraw
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    image = Image.new("RGB", (1440, 1500), "#03050a")
    draw = ImageDraw.Draw(image)
    title_font, body_font, small_font = _font(30, True), _font(23), _font(19)
    draw.text((60, 34), "MEDIAGUARD / PUBLIC RESEARCH ROUTE", font=small_font, fill="#82c9ef")
    draw.rounded_rectangle((230, 105, 1210, 275), radius=24, fill="#0b1222", outline="#45a9d6", width=3)
    title, line = [], ""
    for char in case["title"]:
        if draw.textlength(line + char, font=title_font) > 880:
            title.append(line)
            line = ""
        line += char
    if line:
        title.append(line)
    title = title[:3]
    for i, line in enumerate(title):
        draw.text((275, 177 - 19 * (len(title) - 1) + 39 * i), line, font=title_font, fill="white")
    branches = case["payload"]["plan"]["branches"][:6]
    draw.line([(720, 275), (720, 1320)], fill="#1e4b6c", width=4)
    for i, branch in enumerate(branches):
        col, row = i % 2, i // 2
        x, y = 45 + col * 700, 335 + row * 335
        draw.line([(720, y + 125), (x + (650 if col == 0 else 0), y + 125)], fill="#82c9ef", width=3)
        draw.rounded_rectangle((x, y, x + 650, y + 285), radius=18, fill="#0a1425", outline="#244761", width=2)
        draw.text((x + 24, y + 18), f'{i+1:02d}  {branch["name"]}', font=_font(25, True), fill="#82c9ef")
        lines = []
        for step in branch["steps"][:3]:
            lines.extend(textwrap.wrap(step, 44)[:2])
            lines.append("")
        for j, line in enumerate(lines[:8]):
            draw.text((x + 24, y + 63 + j * 25), line, font=body_font, fill="#dbe5f1")
    draw.text((60, 1375), f'CASE {case["id"]}  |  {case["state"].upper()}  |  REVISION {case["payload"]["revision"]}  |  PUBLIC SOURCES {len(case["payload"]["evidence"])}', font=small_font, fill="#82c9ef")
    draw.text((60, 1430), "A route is a plan. Only linked, verified evidence supports a conclusion.", font=small_font, fill="#adbecb")
    image.save(path, optimize=True)
    return path


def case_markdown(case):
    data = case["payload"]
    lines = [f'# {case["title"]}', f'Case: {case["id"]} | State: {case["state"]}',
             f'Revision: {data["revision"]} | Exported: {stamp()}', "", data["plan"]["method"]]
    for branch in data["plan"]["branches"]:
        lines += ["", "## " + branch["name"]] + ["- " + step for step in branch["steps"]]
    lines += ["", "## Queries"] + ["- " + q for q in data["plan"]["queries"]]
    lines += ["", "## Evidence"]
    for item in data["evidence"]:
        lines += [f'- {item.get("title", "Source")}: {item["url"]}', f'  Retrieved: {item.get("retrieved", "unrecorded")}']
    lines += ["", "## Private notes (excluded from public Telegraph pages)"]
    lines += ["- " + n["text"] for n in data["notes"]]
    return "\n".join(lines) + "\n"


def export_case(case, folder):
    import zipfile
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    png = render_map(case, folder / (case["id"] + ".png"))
    files = {"case.json": json.dumps(case, ensure_ascii=False, indent=2).encode(),
             "report.md": case_markdown(case).encode(), "mindmap.png": png.read_bytes()}
    checksums = "".join(hashlib.sha256(body).hexdigest() + "  " + name + "\n" for name, body in files.items())
    dest = folder / (case["id"] + ".zip")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
        archive.writestr("SHA256SUMS", checksums)
    return dest


def synthesise_case(case):
    """Deterministic evidence/unknown matrix, not an invented AI conclusion."""
    from urllib.parse import urlsplit
    data = case["payload"]
    evidence = data.get("evidence", [])
    hosts, validated = set(), 0
    timeline = []
    for item in evidence:
        raw = item.get("url", "")
        host = urlsplit(raw).hostname or ""
        if host:
            hosts.add(host.lower())
        if item.get("source", "").lower().find("not independently") == -1 and item.get("verified") is True:
            validated += 1
        timeline.append({"date": item.get("published", "unknown"), "source": host,
                         "title": item.get("title", "Public source"), "url": raw,
                         "status": "verified" if item.get("verified") is True else "unverified"})
    return {"case": case["id"], "revision": data["revision"], "total_sources": len(evidence),
            "domains": len(hosts), "independently_verified": validated,
            "status": "NOT ASSESSED" if validated == 0 else "PARTIALLY DOCUMENTED",
            "claims": [], "hypotheses": [{"label": "Hypothesis not yet specified", "status": "untested"}],
            "timeline": timeline, "gaps": [
                "State at least two competing hypotheses and disconfirming observations.",
                "Confirm publication dates and archive primary evidence.",
                "Corroborate key claims with independent primary sources.",
            ], "confidence": "NOT ESTABLISHED"}


def render_dashboard(case=None, cases=None):
    """Dark, locally rendered Telegram dashboard PNG; never sends data to a diagram service."""
    from PIL import Image, ImageDraw
    import textwrap
    img = Image.new("RGB", (1100, 720), "#04060c")
    draw = ImageDraw.Draw(img)
    heading, normal, small = _font(35, True), _font(24), _font(18)
    draw.rounded_rectangle((30, 30, 1070, 690), radius=28, fill="#0a1020", outline="#263951", width=2)
    draw.rectangle((65, 78, 1035, 84), fill="#1aa7d6")
    draw.text((65, 43), "MEDIAGUARD  /  INTELLIGENCE WORKSPACE", font=small, fill="#8ec9e8")
    if case:
        data = case["payload"]
        draw.text((65, 116), "INVESTIGATION  /  " + case["state"].upper(), font=heading, fill="#e8f3ff")
        for j, line in enumerate(textwrap.wrap(case["title"], 54)[:2]):
            draw.text((65, 174+j*33), line, font=normal, fill="#c9d8eb")
        draw.text((65, 264), f'CASE {case["id"]}   /   REV {data["revision"]}   /   SOURCES {len(data["evidence"])}', font=small, fill="#65c6ef")
        boxes = [(68, 349, "SCOPE"), (386, 349, "COLLECTION"), (704, 349, "EVIDENCE"),
                 (68, 505, "ANALYSIS"), (386, 505, "VERIFICATION"), (704, 505, "REPORT")]
        for i, (x,y,name) in enumerate(boxes):
            draw.rounded_rectangle((x,y,x+272,y+116), radius=14, fill="#101c30", outline="#315573", width=2)
            draw.text((x+18,y+18), f'{i+1:02d}   {name}', font=small, fill="#76cdeb")
            status = ("ACTIVE" if i == 0 else ("SAVED" if i == 2 and data["evidence"] else "PLANNED"))
            draw.text((x+20,y+59), status, font=normal, fill="#d9e4f3")
    else:
        draw.text((65, 125), "OSINT  /  SAVED CASES", font=heading, fill="#e8f3ff")
        draw.text((65, 191), "SELECT AN INVESTIGATION BELOW", font=normal, fill="#8ec9e8")
        for idx, row in enumerate((cases or [])[:6]):
            label = f'{idx + 1:02d}  {row["state"].upper()}   {row["title"]}'
            draw.text((72, 266 + idx * 61), textwrap.shorten(label, 65, placeholder="..."), font=normal, fill="#d8e4f1")
    draw.text((65, 657), "PUBLIC EVIDENCE ONLY   /   PLAN IS NOT A FINDING   /   ORIGINAL SOURCES REQUIRED", font=small, fill="#8194af")
    output = io.BytesIO()
    img.save(output, "PNG", optimize=True)
    return output.getvalue()
