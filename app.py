import hashlib
import hmac
import json
import os
import re
import shutil
import urllib.request
import io
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from xml.sax.saxutils import escape as xml_escape

from flask import Flask, jsonify, request, send_file, send_from_directory, abort

import db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Library upload/delete is password protected. Only the SHA-256 hash of the
# password is stored here (never the plaintext); override with the
# LIBRARY_PASSWORD_HASH environment variable to change it.
LIBRARY_PASSWORD_HASH = os.environ.get(
    "LIBRARY_PASSWORD_HASH",
    "5264b98a226ef88f597e666b5922d2128452457d3bede86e897931bb03e7b70a",
)

FORBIDDEN_WORD = "amolea"
REPLACEMENT = "Process Media"

app = Flask(__name__, static_folder="static", static_url_path="/static")

db.init_db()


def seed_library():
    """Import any files in library-seed/ into the Library (and as wiki chapters)
    on first start, so shipped standards are available immediately."""
    seed_dir = os.path.join(BASE_DIR, "library-seed")
    if not os.path.isdir(seed_dir):
        return
    conn = db.get_db()
    if conn.execute("SELECT COUNT(*) FROM library_files").fetchone()[0] > 0:
        conn.close()
        return
    for fn in sorted(os.listdir(seed_dir)):
        full = os.path.join(seed_dir, fn)
        if not os.path.isfile(full):
            continue
        stored = "seed_" + re.sub(r"[^A-Za-z0-9._-]", "_", fn)
        shutil.copy(full, os.path.join(UPLOAD_DIR, stored))
        size = os.path.getsize(os.path.join(UPLOAD_DIR, stored))
        cur = conn.execute(
            "INSERT INTO library_files(filename, stored_name, uploaded_by, size) VALUES (?,?,?,?)",
            (fn, stored, "system", size))
        content = extract_text(fn, full)
        if content:
            conn.execute("INSERT INTO wiki_chapters(title, source_file_id, content) VALUES (?,?,?)",
                         (os.path.splitext(fn)[0], cur.lastrowid, content))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- helpers

def sanitize(obj):
    if isinstance(obj, str):
        return re.sub(FORBIDDEN_WORD, REPLACEMENT, obj, flags=re.IGNORECASE)
    if isinstance(obj, list):
        return [sanitize(x) for x in obj]
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    return obj


def body():
    data = request.get_json(force=True, silent=True) or {}
    return sanitize(data)


def user():
    return request.headers.get("X-User-Name", "anonymous")


def rows_to_dicts(rows):
    return [dict(r) for r in rows]


def bump_rev(conn):
    conn.execute("UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE key = 'rev'")


def audit(conn, project_id, entity, entity_id, action, detail=""):
    conn.execute(
        "INSERT INTO audit(project_id, entity, entity_id, action, detail, changed_by)"
        " VALUES (?,?,?,?,?,?)",
        (project_id, entity, str(entity_id), action, detail, user()))


def get_project_or_404(conn, pid):
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
    if row is None:
        abort(404)
    return row


def check_library_password():
    supplied = request.headers.get("X-Library-Password", "")
    digest = hashlib.sha256(supplied.encode()).hexdigest()
    return hmac.compare_digest(digest, LIBRARY_PASSWORD_HASH)


def parse_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def module_shift_weeks(milestone_no, module_idx):
    # Modules share the same timeline until M6 completes; after that each
    # succeeding module is produced 4 weeks after the previous one.
    if module_idx <= 0 or milestone_no <= 6:
        return 0
    return 4 * module_idx


def milestone_due_date(contract_date, week_offset, module_idx=0, milestone_no=0):
    base = parse_date(contract_date)
    if base is None:
        return ""
    return (base + timedelta(weeks=week_offset + module_shift_weeks(milestone_no, module_idx))).isoformat()


def due_date_for_week(contract_date, week_offset):
    base = parse_date(contract_date)
    if base is None:
        return ""
    return (base + timedelta(weeks=week_offset)).isoformat()


def _wbs_mno(code):
    """WBS milestone code suffix is the timeline milestone number (e.g. 5.5.14 -> 14)."""
    try:
        return int(str(code).split(".")[-1])
    except (ValueError, IndexError):
        return None


def sync_timeline_from_wbs_row(conn, pid, wbs_row):
    """WBS is the source of truth: a milestone's actual/planned date moves the timeline due date."""
    if not wbs_row or wbs_row["item_type"] != "milestone":
        return
    mno = _wbs_mno(wbs_row["code"])
    if mno is None:
        return
    due = wbs_row["actual_date"] or wbs_row["planned_date"] or ""
    if due:
        conn.execute("UPDATE timeline SET due_date = ? WHERE project_id = ? AND milestone_no = ?",
                     (due, pid, mno))


def sync_wbs_from_timeline_row(conn, pid, mno, due_date):
    """Timeline due date edit -> matching WBS milestone planned_date (keeps both views in sync)."""
    for r in conn.execute("SELECT id, code FROM wbs WHERE project_id = ? AND item_type = 'milestone'",
                          (pid,)).fetchall():
        if _wbs_mno(r["code"]) == mno:
            conn.execute("UPDATE wbs SET planned_date = ? WHERE id = ?", (due_date or "", r["id"]))
            return


def days_between(start, due):
    a, b = parse_date(start), parse_date(due)
    if a and b:
        return (b - a).days
    return None


W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def extract_text(filename, path):
    """Extract readable text from an uploaded library file (docx/txt/md)."""
    lower = filename.lower()
    try:
        if lower.endswith(".docx"):
            with zipfile.ZipFile(path) as z:
                root = ET.fromstring(z.read("word/document.xml").decode("utf-8"))
            lines = []
            for para in root.iter(W_NS + "p"):
                style = ""
                ppr = para.find(W_NS + "pPr")
                if ppr is not None:
                    ps = ppr.find(W_NS + "pStyle")
                    if ps is not None:
                        style = ps.get(W_NS + "val", "")
                text = "".join(t.text or "" for t in para.iter(W_NS + "t")).strip()
                if text:
                    if style.startswith("Heading"):
                        level = style.replace("Heading", "") or "1"
                        lines.append("\n" + "#" * min(int(level) + 1, 6) + " " + text)
                    else:
                        lines.append(text)
            return "\n".join(lines)
        if lower.endswith((".txt", ".md", ".csv", ".json")):
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read()
    except Exception:
        return ""
    return ""


# ---------------------------------------------------------------- static

@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ---------------------------------------------------------------- global

@app.route("/api/rev")
def rev():
    conn = db.get_db()
    r = conn.execute("SELECT value FROM meta WHERE key = 'rev'").fetchone()
    b = conn.execute("SELECT value FROM meta WHERE key = 'last_backup'").fetchone()
    conn.close()
    return jsonify({"rev": int(r["value"]), "last_backup": b["value"] if b else None})


@app.route("/api/log")
def global_log():
    conn = db.get_db()
    rows = conn.execute(
        "SELECT a.*, p.name AS project_name FROM audit a"
        " LEFT JOIN projects p ON p.id = a.project_id"
        " ORDER BY a.id DESC LIMIT 200").fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/tool-todos")
def tool_todos_list():
    conn = db.get_db()
    rows = rows_to_dicts(conn.execute(
        "SELECT * FROM tool_todos ORDER BY CASE status WHEN 'Open' THEN 0 ELSE 1 END, id DESC").fetchall())
    conn.close()
    return jsonify(rows)


@app.route("/api/tool-todos", methods=["POST"])
def tool_todo_add():
    d = body()
    desc = sanitize(str(d.get("description", "")).strip())
    conn = db.get_db()
    if not desc:
        conn.close()
        return jsonify({"error": "Description is required"}), 400
    cur = conn.execute("INSERT INTO tool_todos(description, status, added_by) VALUES (?, 'Open', ?)",
                       (desc, user()))
    tid = cur.lastrowid
    bump_rev(conn)
    audit(conn, None, "tool_todo", tid, "create", json.dumps({"description": desc}))
    conn.commit()
    conn.close()
    return jsonify({"id": tid}), 201


@app.route("/api/tool-todos/<int:tid>", methods=["PUT", "DELETE"])
def tool_todo_edit(tid):
    conn = db.get_db()
    row = conn.execute("SELECT * FROM tool_todos WHERE id = ?", (tid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    if request.method == "DELETE":
        conn.execute("DELETE FROM tool_todos WHERE id = ?", (tid,))
        bump_rev(conn)
        audit(conn, None, "tool_todo", tid, "delete", row["description"])
    else:
        d = body()
        status = d.get("status", row["status"])
        if status not in ("Open", "Done", "Dismissed"):
            status = row["status"]
        marking_done = status == "Done" and row["status"] != "Done"
        done_by = user() if marking_done else row["done_by"]
        done_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if marking_done else row["done_at"]
        desc = sanitize(str(d.get("description", row["description"])).strip()) or row["description"]
        conn.execute("UPDATE tool_todos SET description=?, status=?, done_by=?, done_at=? WHERE id=?",
                     (desc, status, done_by, done_at, tid))
        bump_rev(conn)
        audit(conn, None, "tool_todo", tid, "update",
              json.dumps({"status": status, "description": desc}))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/wiki")
def wiki():
    conn = db.get_db()
    links = rows_to_dicts(conn.execute("SELECT * FROM lazydog_links ORDER BY id").fetchall())
    files = rows_to_dicts(conn.execute(
        "SELECT id, filename, uploaded_by, uploaded_at, size FROM library_files ORDER BY id DESC").fetchall())
    chapters = rows_to_dicts(conn.execute(
        "SELECT id, title, source_file_id, content, created_at FROM wiki_chapters ORDER BY id DESC").fetchall())
    conn.close()
    content = {
        "gdpr": {
            "title": "GDPR Checklist",
            "items": [
                "Identify what personal data the project processes and why (data mapping).",
                "Confirm a lawful basis for each processing activity (consent, contract, legal obligation...).",
                "Minimise data: only collect what the project needs.",
                "Inform data subjects with a clear privacy notice.",
                "Set retention periods and delete data when no longer needed.",
                "Restrict access to personal data on a need-to-know basis.",
                "Use encryption and secure transfer for personal data (TLS, encrypted storage).",
                "Have Data Processing Agreements (DPA) with any sub-processor handling personal data.",
                "Handle data subject requests (access, erasure, rectification) within 30 days.",
                "Record breaches and notify the supervisory authority within 72 hours where required.",
            ],
        },
        "class_approvals": {
            "title": "Class Approvals",
            "items": [
                "Identify the class society for the project (ABS, RINA, Lloyd's, DNV...) from the contract.",
                "Prepare the Design Basis document and submit the Plan Approval Request early (gate 1).",
                "Track all class comments in the OPL and close them before the relevant gate.",
                "Schedule the ITP (Inspection & Test Plan) review with class before manufacturing.",
                "Book onsite surveys (FAT witness, installation, commissioning) at least 4 weeks ahead.",
                "Keep certificates for all class-relevant components in the Documents tab.",
            ],
        },
        "ce_approvals": {
            "title": "CE Approvals",
            "items": [
                "Identify applicable EU directives (Machinery Directive 2006/42/EC, EMC, LVD, PED as applicable).",
                "Perform and document the risk assessment (EN ISO 12100).",
                "Compile the Technical File: drawings, calculations, FMEA, test reports.",
                "Issue the Declaration of Conformity and affix the CE marking.",
                "Keep the Technical File for 10 years after last placing on the market.",
            ],
        },
    }
    return jsonify({"content": content, "lazydog": links, "library_files": files,
                    "chapters": chapters})


@app.route("/api/lazydog", methods=["POST"])
def lazydog_add():
    d = body()
    conn = db.get_db()
    cur = conn.execute(
        "INSERT INTO lazydog_links(name, description, location, link) VALUES (?,?,?,?)",
        (d.get("name", ""), d.get("description", ""), d.get("location", ""), d.get("link", "")))
    bump_rev(conn)
    audit(conn, None, "lazydog", cur.lastrowid, "create", d.get("name", ""))
    conn.commit()
    conn.close()
    return jsonify({"id": cur.lastrowid})


@app.route("/api/lazydog/<int:lid>", methods=["PUT", "DELETE"])
def lazydog_edit(lid):
    conn = db.get_db()
    if request.method == "DELETE":
        conn.execute("DELETE FROM lazydog_links WHERE id = ?", (lid,))
        audit(conn, None, "lazydog", lid, "delete")
    else:
        d = body()
        conn.execute("UPDATE lazydog_links SET name=?, description=?, location=?, link=? WHERE id=?",
                     (d.get("name", ""), d.get("description", ""), d.get("location", ""),
                      d.get("link", ""), lid))
        audit(conn, None, "lazydog", lid, "update", d.get("name", ""))
    bump_rev(conn)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- library

@app.route("/api/library")
def library_list():
    conn = db.get_db()
    rows = conn.execute(
        "SELECT id, filename, uploaded_by, uploaded_at, size FROM library_files ORDER BY id DESC").fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/library/upload", methods=["POST"])
def library_upload():
    if not check_library_password():
        return jsonify({"error": "Invalid library password"}), 403
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "Empty filename"}), 400
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(f.filename))
    stored = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{safe}"
    full = os.path.join(UPLOAD_DIR, stored)
    f.save(full)
    size = os.path.getsize(full)
    conn = db.get_db()
    cur = conn.execute(
        "INSERT INTO library_files(filename, stored_name, uploaded_by, size) VALUES (?,?,?,?)",
        (safe, stored, user(), size))
    fid = cur.lastrowid
    content = extract_text(safe, full)
    chapter_id = None
    if content:
        cc = conn.execute(
            "INSERT INTO wiki_chapters(title, source_file_id, content) VALUES (?,?,?)",
            (os.path.splitext(safe)[0], fid, content))
        chapter_id = cc.lastrowid
    bump_rev(conn)
    audit(conn, None, "library", fid, "upload", safe)
    conn.commit()
    conn.close()
    return jsonify({"id": fid, "filename": safe, "wiki_chapter_id": chapter_id})


@app.route("/api/library/file/<int:fid>")
def library_download(fid):
    conn = db.get_db()
    row = conn.execute("SELECT * FROM library_files WHERE id = ?", (fid,)).fetchone()
    conn.close()
    if row is None:
        abort(404)
    return send_from_directory(UPLOAD_DIR, row["stored_name"], as_attachment=True,
                               download_name=row["filename"])


@app.route("/api/library/<int:fid>", methods=["DELETE"])
def library_delete(fid):
    if not check_library_password():
        return jsonify({"error": "Invalid library password"}), 403
    conn = db.get_db()
    row = conn.execute("SELECT * FROM library_files WHERE id = ?", (fid,)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    try:
        os.remove(os.path.join(UPLOAD_DIR, row["stored_name"]))
    except OSError:
        pass
    conn.execute("DELETE FROM wiki_chapters WHERE source_file_id = ?", (fid,))
    conn.execute("DELETE FROM library_files WHERE id = ?", (fid,))
    bump_rev(conn)
    audit(conn, None, "library", fid, "delete", row["filename"])
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/backup")
def backup_db():
    """Download the whole SQLite database (all entered project data)."""
    conn = db.get_db()
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_backup', ?)",
                 (str(int(datetime.now().timestamp() * 1000)),))
    conn.commit()
    conn.close()
    return send_from_directory(os.path.dirname(db.DB_PATH), os.path.basename(db.DB_PATH),
                               as_attachment=True, download_name="delivery-backup.db")


# ---------------------------------------------------------------- excel export / import

SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

PROJECT_LABELS = {
    "name": "Project name", "status": "Status", "delivery_manager": "Delivery Project Manager",
    "customer": "Customer", "end_customer": "End customer", "delivery_type": "Delivery type",
    "equipment": "Equipment", "modules_count": "Number of modules",
    "module_type": "Module type / HP300 version", "regulatory": "Regulatory",
    "grid_codes": "Grid codes", "contract_date": "Contract date",
    "first_delivery_date": "First delivery date", "last_delivery_date": "Last delivery date",
    "shipyard": "Shipyard", "shipyard_country": "Shipyard country", "payment_terms": "Payment terms",
}
BUDGET_INPUT_KEYS = ["sales_price", "services_price", "cogs_module", "service_costs", "direct_material"]


def _col_letter(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def write_xlsx(sheets):
    """sheets: list of (name, rows); rows: list of lists of str/number. Returns .xlsx bytes."""
    parts = {}
    ct_overrides, wb_sheets, rels = [], [], []
    for idx, (name, rows) in enumerate(sheets, start=1):
        ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
        wb_sheets.append(f'<sheet name="{xml_escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>')
        rels.append(f'<Relationship Id="rId{idx}" Type="{REL_NS}/worksheet" Target="worksheets/sheet{idx}.xml"/>')
        row_xml = []
        for ri, row in enumerate(rows, start=1):
            cells = []
            for ci, val in enumerate(row):
                ref = f"{_col_letter(ci)}{ri}"
                if val is None or val == "":
                    cells.append(f'<c r="{ref}"/>')
                elif isinstance(val, bool):
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{"Yes" if val else "No"}</t></is></c>')
                elif isinstance(val, (int, float)):
                    cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{xml_escape(str(val))}</t></is></c>')
            row_xml.append(f'<row r="{ri}">{"".join(cells)}</row>')
        parts[f"xl/worksheets/sheet{idx}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<worksheet xmlns="{SS_NS}"><sheetData>{"".join(row_xml)}</sheetData></worksheet>')
    n = len(sheets)
    rels.append(f'<Relationship Id="rId{n + 1}" Type="{REL_NS}/styles" Target="styles.xml"/>')
    parts["[Content_Types].xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(ct_overrides) + "</Types>")
    parts["_rels/.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    parts["xl/workbook.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{SS_NS}" xmlns:r="{REL_NS}"><sheets>{"".join(wb_sheets)}</sheets></workbook>')
    parts["xl/_rels/workbook.xml.rels"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{PKG_REL_NS}">{"".join(rels)}</Relationships>')
    parts["xl/styles.xml"] = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{SS_NS}"><fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs>'
        '<cellXfs count="1"><xf/></cellXfs></styleSheet>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return buf.getvalue()


def read_xlsx(data):
    """Parse .xlsx bytes -> {sheet_name: rows} with rows as lists of strings."""
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root.findall(f"{{{SS_NS}}}si"):
            shared.append("".join(t.text or "" for t in si.iter(f"{{{SS_NS}}}t")))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    relmap = {rel.get("Id"): rel.get("Target") for rel in rels}
    sheets = {}
    for sheet in wb.find(f"{{{SS_NS}}}sheets"):
        target = relmap[sheet.get(f"{{{REL_NS}}}id")]
        if not target.startswith("xl/"):
            target = "xl/" + target.lstrip("/")
        rows = []
        for row in ET.fromstring(z.read(target)).iter(f"{{{SS_NS}}}row"):
            cells = {}
            maxc = -1
            for c in row.findall(f"{{{SS_NS}}}c"):
                m = re.match(r"([A-Z]+)(\d+)", c.get("r"))
                col = 0
                for ch in m.group(1):
                    col = col * 26 + (ord(ch) - 64)
                ci = col - 1
                maxc = max(maxc, ci)
                t = c.get("t")
                v = c.find(f"{{{SS_NS}}}v")
                is_el = c.find(f"{{{SS_NS}}}is")
                if t == "s" and v is not None:
                    val = shared[int(v.text)]
                elif t == "inlineStr" and is_el is not None:
                    val = "".join(x.text or "" for x in is_el.iter(f"{{{SS_NS}}}t"))
                elif v is not None:
                    val = v.text
                else:
                    val = ""
                cells[ci] = val or ""
            if cells:
                rows.append([cells.get(i, "") for i in range(maxc + 1)])
        sheets[sheet.get("name")] = rows
    return sheets


def _sheet_table(sheets, name):
    rows = sheets.get(name) or []
    if not rows:
        return []
    hdr = [str(h).strip().lower() for h in rows[0]]
    out = []
    for r in rows[1:]:
        if not any(str(c).strip() for c in r):
            continue
        rec = {}
        for i, h in enumerate(hdr):
            if h:
                rec[h] = str(r[i]).strip() if i < len(r) else ""
        out.append(rec)
    return out


def _v_date(s):
    """Accept yyyy-mm-dd, Excel serial dates (e.g. 46083) and yyyy/mm/dd | yyyy.mm.dd; else ''."""
    s = str(s or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    try:
        n = float(s.replace(",", ""))
        if 20000 <= n <= 80000:  # plausible Excel serial (1954..2119), not a year
            return (datetime(1899, 12, 30) + timedelta(days=int(n))).date().isoformat()
    except (ValueError, TypeError):
        pass
    for fmt in ("%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except (ValueError, TypeError):
            pass
    return ""


def _v_float(s):
    try:
        return float(str(s).replace(",", ".").strip())
    except (ValueError, TypeError):
        return None


def _v_int(s):
    try:
        return int(float(str(s).replace(",", ".").strip()))
    except (ValueError, TypeError):
        return None


def _v_bool(s):
    return 1 if str(s).strip().lower() in ("yes", "true", "1", "x") else 0


@app.route("/api/projects/<int:pid>/export")
def project_export(pid):
    conn = db.get_db()
    p = get_project_or_404(conn, pid)
    sheets = []
    master = [["Field", "Key", "Value"]]
    for k in PROJECT_FIELDS:
        master.append([PROJECT_LABELS.get(k, k), k, p[k] if p[k] is not None else ""])
    sheets.append(("Master Data", master))
    wbs = [["Code", "Type", "Parent", "Name", "Doc ref", "Owner", "Planned date", "Actual date", "Status"]]
    for w in conn.execute("SELECT * FROM wbs WHERE project_id=? ORDER BY pos", (pid,)):
        wbs.append([w["code"], w["item_type"], w["parent_code"], w["name"], w["doc_ref"],
                    w["owner"], w["planned_date"], w["actual_date"], w["status"]])
    sheets.append(("WBS", wbs))
    tl = [["Milestone", "Name", "Week offset", "Due date", "Done"]]
    for t in conn.execute("SELECT * FROM timeline WHERE project_id=? ORDER BY milestone_no", (pid,)):
        tl.append([t["milestone_no"], t["name"], t["week_offset"], t["due_date"], "Yes" if t["done"] else "No"])
    sheets.append(("Timeline", tl))
    opl = [["Number", "Status", "Description", "Assignee", "Start", "Due", "Priority", "Blocker", "Blocker description"]]
    for o in conn.execute("SELECT * FROM opl WHERE project_id=? ORDER BY number", (pid,)):
        opl.append([o["number"], o["status"], o["description"], o["assignee"], o["start_date"],
                    o["due_date"], o["priority"], o["blocker"], o["blocker_description"]])
    sheets.append(("OPL", opl))
    b = conn.execute("SELECT * FROM budget WHERE project_id=?", (pid,)).fetchone()
    bi = [["Field", "Key", "Value"]]
    for k in BUDGET_INPUT_KEYS:
        bi.append([k.replace("_", " ").title(), k, (b[k] if b else 0) or 0])
    sheets.append(("Budget Inputs", bi))
    pm = [["Seq", "Label", "Pct", "Week", "Paid"]]
    for r in conn.execute("SELECT * FROM payment_milestones WHERE project_id=? ORDER BY seq", (pid,)):
        pm.append([r["seq"], r["label"], r["pct"], r["week"], "Yes" if r["paid"] else "No"])
    sheets.append(("Payments", pm))
    co = [["Week", "Label", "Mode", "Cost", "Pct of DM", "Pct of sales", "Planned", "Forecast", "Actual"]]
    for r in conn.execute("SELECT * FROM cash_out WHERE project_id=? ORDER BY week, id", (pid,)):
        co.append([r["week"], r["label"], r["mode"], r["cost"],
                   r["pct_of_dm"] if r["pct_of_dm"] is not None else "",
                   r["pct_of_sales"] if r["pct_of_sales"] is not None else "",
                   r["planned"], r["forecast"], r["actual"]])
    sheets.append(("Cash Out", co))
    dv = [["Description", "Amount", "Status", "Billable", "Ref link"]]
    for r in conn.execute("SELECT * FROM budget_deviations WHERE project_id=? ORDER BY id", (pid,)):
        dv.append([r["description"], r["amount"], r["status"], r["billable"], r["ref_link"]])
    sheets.append(("Deviations", dv))
    docs = [["Phase", "Doc name", "Description", "Status", "Link", "Comment", "Owner", "Reviewer",
             "Approver", "Flags", "Code"]]
    for r in conn.execute(
            "SELECT pd.status, pd.link, pd.comment, t.phase, t.consolidated, t.code, t.doc_name,"
            " t.description, t.owner, t.reviewer, t.approver, t.rina, t.abs, t.customer, t.internal,"
            " t.hard_copies FROM project_documents pd"
            " JOIN doc_templates t ON t.id = pd.template_id WHERE pd.project_id=?"
            " ORDER BY CASE WHEN pd.status = 'n/a' THEN 1 ELSE 0 END, t.id", (pid,)):
        flags = ",".join(k for k in ("rina", "abs", "customer", "internal", "hard_copies")
                         if r[k] in ("x", "R", "D"))
        docs.append([r["phase"], r["doc_name"], r["description"], r["status"], r["link"], r["comment"],
                     r["owner"], r["reviewer"], r["approver"], flags, r["consolidated"] or r["code"]])
    sheets.append(("Documents", docs))
    ct = [["Company", "First name", "Last name", "Role", "Email", "Phone", "Language", "Contact way"]]
    for r in conn.execute("SELECT * FROM contacts WHERE project_id=? ORDER BY id", (pid,)):
        ct.append([r["company"], r["first_name"], r["last_name"], r["role"],
                   r["email"], r["phone"], r["language"], r["contact_way"]])
    sheets.append(("Contacts", ct))
    if p["delivery_type"] in ("Marine", "Retrofit"):
        cl = [["Stage", "Title", "Status", "Comment"]]
        for r in conn.execute("SELECT * FROM project_class_items WHERE project_id=? ORDER BY stage", (pid,)):
            cl.append([r["stage"], r["title"], r["status"], r["comment"]])
        sheets.append(("Class", cl))
    conn.close()
    data = write_xlsx(sheets)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", p["name"]) or "project"
    return send_file(io.BytesIO(data),
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=f"{safe}-export.xlsx")


@app.route("/api/projects/<int:pid>/import", methods=["POST"])
def project_import(pid):
    f = request.files.get("file")
    if not f:
        abort(400, description="no file uploaded")
    try:
        sheets = read_xlsx(f.read())
    except Exception:
        abort(400, description="not a valid .xlsx file")
    conn = db.get_db()
    get_project_or_404(conn, pid)
    stats = {}

    rows = _sheet_table(sheets, "Master Data")
    sets, vals = [], []
    for r in rows:
        key = r.get("key", "").strip().lower()
        if key in PROJECT_FIELDS:
            val = r.get("value", "")
            if key in ("contract_date", "first_delivery_date", "last_delivery_date"):
                val = _v_date(val)
            sets.append(f"{key} = ?")
            vals.append(sanitize(val))
    if sets:
        conn.execute("UPDATE projects SET " + ",".join(sets) + " WHERE id=?", vals + [pid])
    stats["Master Data"] = len(sets)

    n = 0
    for r in _sheet_table(sheets, "WBS"):
        code = sanitize(r.get("code", ""))
        if not code:
            continue
        fields = (sanitize(r.get("type", "") or "activity"), sanitize(r.get("name", "")),
                  sanitize(r.get("parent", "")), sanitize(r.get("doc ref", "")), sanitize(r.get("owner", "")),
                  _v_date(r.get("planned date")), _v_date(r.get("actual date")),
                  sanitize(r.get("status", "") or "Not started"))
        row = conn.execute("SELECT id FROM wbs WHERE project_id=? AND code=?", (pid, code)).fetchone()
        if row:
            conn.execute("UPDATE wbs SET item_type=?, name=?, parent_code=?, doc_ref=?, owner=?,"
                         " planned_date=?, actual_date=?, status=? WHERE id=?",
                         fields + (row["id"],))
        else:
            pos = conn.execute("SELECT COALESCE(MAX(pos),0)+1 FROM wbs WHERE project_id=?",
                               (pid,)).fetchone()[0]
            conn.execute("INSERT INTO wbs(project_id, code, item_type, name, parent_code, doc_ref,"
                         " owner, planned_date, actual_date, status, pos) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (pid, code) + fields + (pos,))
        if fields[5] or fields[6]:  # planned_date or actual_date set -> sync timeline
            sync_timeline_from_wbs_row(conn, pid, conn.execute(
                "SELECT * FROM wbs WHERE project_id=? AND code=?", (pid, code)).fetchone())
        n += 1
    stats["WBS"] = n

    n = 0
    for r in _sheet_table(sheets, "Timeline"):
        mno = _v_int(r.get("milestone"))
        if mno is None:
            continue
        due = _v_date(r.get("due date"))
        done = _v_bool(r.get("done"))
        wk = _v_int(r.get("week offset"))
        name = sanitize(r.get("name", ""))
        row = conn.execute("SELECT milestone_no FROM timeline WHERE project_id=? AND milestone_no=?",
                           (pid, mno)).fetchone()
        if row:
            sets, vals = ["due_date = ?", "done = ?"], [due, done]
            if wk is not None:
                sets.append("week_offset = ?")
                vals.append(wk)
            if name:
                sets.append("name = ?")
                vals.append(name)
            conn.execute("UPDATE timeline SET " + ",".join(sets) +
                         " WHERE project_id=? AND milestone_no=?", vals + [pid, mno])
        else:
            conn.execute("INSERT INTO timeline(project_id, milestone_no, name, week_offset, due_date, done)"
                         " VALUES (?,?,?,?,?,?)", (pid, mno, name, wk or 0, due, done))
        sync_wbs_from_timeline_row(conn, pid, mno, due)
        n += 1
    stats["Timeline"] = n

    n = 0
    for r in _sheet_table(sheets, "OPL"):
        num = _v_int(r.get("number"))
        row = None
        if num is not None:
            row = conn.execute("SELECT id FROM opl WHERE project_id=? AND number=?", (pid, num)).fetchone()
        fields = (sanitize(r.get("status", "") or "Open"), sanitize(r.get("description", "")),
                  sanitize(r.get("assignee", "")), _v_date(r.get("start")), _v_date(r.get("due")),
                  sanitize(r.get("priority", "") or "Mid"), sanitize(r.get("blocker", "") or "No"),
                  sanitize(r.get("blocker description", "")))
        if row:
            conn.execute("UPDATE opl SET status=?, description=?, assignee=?, start_date=?, due_date=?,"
                         " priority=?, blocker=?, blocker_description=? WHERE id=?", fields + (row["id"],))
        else:
            if num is None:
                num = (conn.execute("SELECT COALESCE(MAX(number),0)+1 FROM opl WHERE project_id=?",
                                    (pid,)).fetchone()[0])
            conn.execute("INSERT INTO opl(project_id, number, status, description, assignee, start_date,"
                         " due_date, priority, blocker, blocker_description, created_by)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?,?)", (pid, num) + fields + (user(),))
        n += 1
    stats["OPL"] = n

    conn.execute("INSERT OR IGNORE INTO budget(project_id) VALUES (?)", (pid,))
    sets, vals = [], []
    for r in _sheet_table(sheets, "Budget Inputs"):
        key = r.get("key", "").strip().lower()
        if key in BUDGET_INPUT_KEYS:
            sets.append(f"{key} = ?")
            vals.append(_v_float(r.get("value", "")) or 0)
    if sets:
        conn.execute("UPDATE budget SET " + ",".join(sets) + " WHERE project_id=?", vals + [pid])
    stats["Budget Inputs"] = len(sets)

    n = 0
    for r in _sheet_table(sheets, "Payments"):
        seq = _v_int(r.get("seq"))
        if seq is None:
            continue
        label = sanitize(r.get("label", ""))
        pct = _v_float(r.get("pct")) or 0
        week = _v_int(r.get("week")) or 0
        paid = _v_bool(r.get("paid"))
        row = conn.execute("SELECT id FROM payment_milestones WHERE project_id=? AND seq=?",
                           (pid, seq)).fetchone()
        if row:
            conn.execute("UPDATE payment_milestones SET label=?, pct=?, week=?, paid=? WHERE id=?",
                         (label, pct, week, paid, row["id"]))
        else:
            conn.execute("INSERT INTO payment_milestones(project_id, seq, label, pct, week, paid)"
                         " VALUES (?,?,?,?,?,?)", (pid, seq, label, pct, week, paid))
        n += 1
    stats["Payments"] = n

    n = 0
    for r in _sheet_table(sheets, "Cash Out"):
        week = _v_int(r.get("week")) or 0
        label = sanitize(r.get("label", ""))
        mode = sanitize(r.get("mode", "") or "fixed")
        cost = _v_float(r.get("cost")) or 0
        pct_dm = _v_float(r.get("pct of dm"))
        pct_sales = _v_float(r.get("pct of sales"))
        planned = _v_float(r.get("planned")) or 0
        forecast = _v_float(r.get("forecast")) or 0
        actual = _v_float(r.get("actual")) or 0
        row = conn.execute("SELECT id FROM cash_out WHERE project_id=? AND week=? AND label=?",
                           (pid, week, label)).fetchone()
        if row:
            conn.execute("UPDATE cash_out SET mode=?, cost=?, pct_of_dm=?, pct_of_sales=?, planned=?,"
                         " forecast=?, actual=? WHERE id=?",
                         (mode, cost, pct_dm, pct_sales, planned, forecast, actual, row["id"]))
        else:
            conn.execute("INSERT INTO cash_out(project_id, week, label, cost, pct_of_dm, pct_of_sales,"
                         " mode, planned, forecast, actual) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (pid, week, label, cost, pct_dm, pct_sales, mode, planned, forecast, actual))
        n += 1
    stats["Cash Out"] = n

    n = 0
    for r in _sheet_table(sheets, "Deviations"):
        desc = sanitize(r.get("description", ""))
        if not desc:
            continue
        amount = _v_float(r.get("amount")) or 0
        status = sanitize(r.get("status", "") or "Request")
        billable = sanitize(r.get("billable", "") or "No")
        ref = sanitize(r.get("ref link", ""))
        row = conn.execute("SELECT id FROM budget_deviations WHERE project_id=? AND description=?",
                           (pid, desc)).fetchone()
        if row:
            conn.execute("UPDATE budget_deviations SET amount=?, status=?, billable=?, ref_link=? WHERE id=?",
                         (amount, status, billable, ref, row["id"]))
        else:
            conn.execute("INSERT INTO budget_deviations(project_id, description, amount, status, billable,"
                         " ref_link) VALUES (?,?,?,?,?,?)", (pid, desc, amount, status, billable, ref))
        n += 1
    stats["Deviations"] = n

    n = 0
    for r in _sheet_table(sheets, "Documents"):
        code = sanitize(r.get("code", ""))
        name = sanitize(r.get("doc name", ""))
        t = conn.execute("SELECT id FROM doc_templates WHERE consolidated=? OR (consolidated='' AND doc_name=?)",
                         (code, name)).fetchone()
        if not t:
            continue
        status = sanitize(r.get("status", "") or "Missing")
        link = sanitize(r.get("link", ""))
        comment = sanitize(r.get("comment", ""))
        row = conn.execute("SELECT id FROM project_documents WHERE project_id=? AND template_id=?",
                           (pid, t["id"])).fetchone()
        if row:
            conn.execute("UPDATE project_documents SET status=?, link=?, comment=? WHERE id=?",
                         (status, link, comment, row["id"]))
        else:
            conn.execute("INSERT INTO project_documents(project_id, template_id, status, link, comment)"
                         " VALUES (?,?,?,?,?)", (pid, t["id"], status, link, comment))
        n += 1
    stats["Documents"] = n

    n = 0
    for r in _sheet_table(sheets, "Contacts"):
        email = sanitize(r.get("email", ""))
        row = None
        if email:
            row = conn.execute("SELECT id FROM contacts WHERE project_id=? AND email=?", (pid, email)).fetchone()
        if not row:
            row = conn.execute(
                "SELECT id FROM contacts WHERE project_id=? AND first_name=? AND last_name=? AND company=?",
                (pid, sanitize(r.get("first name", "")), sanitize(r.get("last name", "")),
                 sanitize(r.get("company", "")))).fetchone()
        fields = tuple(sanitize(r.get(k, "")) for k in
                       ("company", "first name", "last name", "role", "email", "phone", "language", "contact way"))
        cols = ("company", "first_name", "last_name", "role", "email", "phone", "language", "contact_way")
        if row:
            conn.execute("UPDATE contacts SET " + ",".join(f"{c} = ?" for c in cols) + " WHERE id=?",
                         fields + (row["id"],))
        else:
            conn.execute("INSERT INTO contacts(project_id, " + ",".join(cols) + ") VALUES (?" +
                         ",?" * len(cols) + ")", (pid,) + fields)
        n += 1
    stats["Contacts"] = n

    n = 0
    for r in _sheet_table(sheets, "Class"):
        stage = _v_int(r.get("stage"))
        if stage is None:
            continue
        status = sanitize(r.get("status", "") or "Not started")
        comment = sanitize(r.get("comment", ""))
        row = conn.execute("SELECT id FROM project_class_items WHERE project_id=? AND stage=?",
                           (pid, stage)).fetchone()
        if row:
            conn.execute("UPDATE project_class_items SET status=?, comment=? WHERE id=?",
                         (status, comment, row["id"]))
            n += 1
    stats["Class"] = n

    bump_rev(conn)
    audit(conn, pid, "import", "xlsx", "import", json.dumps(stats))
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "stats": stats})


# ---------------------------------------------------------------- projects / portfolio

PROJECT_FIELDS = ["name", "status", "delivery_manager", "customer", "end_customer",
                  "delivery_type", "equipment", "modules_count", "module_type", "regulatory",
                  "grid_codes", "contract_date", "first_delivery_date", "last_delivery_date",
                  "shipyard", "shipyard_country", "payment_terms"]


def _opl_critical_blocked_at(conn, ts):
    """Best-effort count of open OPLs that were Critical or Blocked at time ts,
    reconstructed from the audit log."""
    items = conn.execute("SELECT id, status, priority, blocker, created_at FROM opl").fetchall()
    count = 0
    for it in items:
        if it["created_at"] > ts:
            continue
        status, priority, blocker = it["status"], it["priority"], it["blocker"]
        for a in conn.execute(
                "SELECT changed_at, detail FROM audit WHERE entity = 'opl' AND entity_id = ?"
                " AND changed_at <= ? ORDER BY changed_at DESC, id DESC",
                (str(it["id"]), ts)).fetchall():
            try:
                det = json.loads(a["detail"])
                if isinstance(det, dict):
                    if "status" in det:
                        status = det["status"]
                    if "priority" in det:
                        priority = det["priority"]
                    if "blocker" in det:
                        blocker = det["blocker"]
            except (ValueError, TypeError):
                pass
            break
        if status != "Closed" and (priority == "Critical" or blocker == "Yes"):
            count += 1
    return count


@app.route("/api/projects")
def list_projects():
    conn = db.get_db()
    rows = conn.execute(
        "SELECT p.*,"
        " (SELECT COUNT(*) FROM opl o WHERE o.project_id = p.id AND o.status != 'Closed') AS open_points,"
        " (SELECT COUNT(*) FROM opl o WHERE o.project_id = p.id AND o.status = 'Blocked') AS blocked_points,"
        " (SELECT COUNT(*) FROM opl o WHERE o.project_id = p.id AND o.status != 'Closed'"
        "   AND (o.priority = 'Critical' OR o.blocker = 'Yes')) AS crit_blocked"
        " FROM projects p ORDER BY p.id").fetchall()
    crit_opl = rows_to_dicts(conn.execute(
        "SELECT o.id, o.number, o.description, o.assignee, o.due_date, o.priority, o.blocker,"
        " o.project_id, p.name AS project_name FROM opl o JOIN projects p ON p.id = o.project_id"
        " WHERE o.status != 'Closed' AND (o.priority = 'Critical' OR o.blocker = 'Yes')"
        " ORDER BY o.due_date, o.project_id").fetchall())
    now = datetime.now()
    ts14 = (now - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
    kpi = {
        "crit_blocked_now": sum(r["crit_blocked"] for r in rows),
        "crit_blocked_14d_ago": _opl_critical_blocked_at(conn, ts14),
        "open_points_now": sum(r["open_points"] for r in rows),
    }
    events = []
    for p in rows:
        if not p["contract_date"]:
            continue
        for mno, label in ((9, "FAT"), (13, "Commissioning")):
            t = conn.execute("SELECT week_offset, due_date FROM timeline WHERE project_id = ? AND milestone_no = ?",
                             (p["id"], mno)).fetchone()
            if t:
                due = t["due_date"] or due_date_for_week(p["contract_date"], t["week_offset"])
                if due:
                    events.append({"project_id": p["id"], "project": p["name"], "kind": label,
                                   "date": due, "milestone_no": mno})
    conn.close()
    return jsonify({"projects": rows_to_dicts(rows), "critical_opl": crit_opl,
                    "kpi": kpi, "events": events})


@app.route("/api/projects", methods=["POST"])
def create_project():
    d = body()
    conn = db.get_db()
    cols = PROJECT_FIELDS + ["created_by"]
    vals = [d.get(c, "") for c in PROJECT_FIELDS] + [user()]
    if not vals[0]:
        conn.close()
        return jsonify({"error": "Project name is required"}), 400
    try:
        vals[7] = int(d.get("modules_count") or 1)
    except (ValueError, TypeError):
        vals[7] = 1
    cur = conn.execute(
        "INSERT INTO projects(" + ",".join(cols) + ") VALUES (" + ",".join("?" * len(cols)) + ")",
        vals)
    pid = cur.lastrowid

    for i, w in enumerate(conn.execute(
            "SELECT * FROM wbs_standard ORDER BY pos").fetchall()):
        conn.execute(
            "INSERT INTO wbs(project_id, code, item_type, name, parent_code, doc_ref, owner, pos)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (pid, w["code"], w["item_type"], w["name"], w["parent_code"], w["doc_ref"], w["owner"], i))

    for t in conn.execute("SELECT * FROM timeline_standard ORDER BY milestone_no").fetchall():
        conn.execute(
            "INSERT INTO timeline(project_id, milestone_no, name, week_offset, due_date) VALUES (?,?,?,?,?)",
            (pid, t["milestone_no"], t["name"], t["week_offset"],
             milestone_due_date(d.get("contract_date", ""), t["week_offset"], 0, t["milestone_no"])))

    for t in conn.execute("SELECT id FROM doc_templates ORDER BY id").fetchall():
        conn.execute("INSERT INTO project_documents(project_id, template_id) VALUES (?,?)",
                     (pid, t["id"]))

    for s in conn.execute("SELECT * FROM class_checklist_standard ORDER BY stage").fetchall():
        conn.execute(
            "INSERT INTO project_class_items(project_id, stage, title, timing, owner, touchpoint,"
            " exit_criteria) VALUES (?,?,?,?,?,?,?)",
            (pid, s["stage"], s["title"], s["timing"], s["owner"], s["touchpoint"],
             s["exit_criteria"]))

    conn.execute(
        "INSERT INTO budget(project_id, sales_price, services_price, cogs_module, service_costs,"
        " direct_material) VALUES (?,?,?,?,?,?)",
        (pid, 0, 0, 0, 20000, 288288.29))
    defaults_out = [
        (6, "Direct material DP", 0, 20.0, None, "pct_dm"),
        (24, "Direct Material Total", 0, 10.0, None, "pct_dm"),
        (28, "Direct Material Total", 0, 70.0, None, "pct_dm"),
        (0, "Project Management", 13153.15, None, None, "spread"),
        (11, "FAT", 7711.71, None, None, "fixed"),
        (11, "Shipping Packing", 1918.92, None, None, "fixed"),
        (12, "Class Approval", 7207.21, None, None, "fixed"),
        (13, "Commissioning", 20000, None, None, "fixed"),
        (1, "Agent", 0, None, 2.0, "pct_sales"),
        (14, "Warranty", 7387.39, None, None, "fixed"),
    ]
    for week, label, cost, pct_dm, pct_sales, mode in defaults_out:
        conn.execute(
            "INSERT INTO cash_out(project_id, week, label, cost, pct_of_dm, pct_of_sales, mode, planned)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (pid, week, label, cost, pct_dm, pct_sales, mode, cost if mode == "fixed" else 0))
    defaults_in = [(1, "Down payment", 30, 0), (2, "Sourcing completed", 30, 28),
                   (3, "Shipped to location", 20, 54), (4, "Installation completed", 10, 62),
                   (5, "Handover & closure (incl. services)", 10, 78)]
    for seq, label, pct, week in defaults_in:
        conn.execute(
            "INSERT INTO payment_milestones(project_id, seq, label, pct, week) VALUES (?,?,?,?,?)",
            (pid, seq, label, pct, week))

    bump_rev(conn)
    audit(conn, pid, "project", pid, "create", vals[0])
    conn.commit()
    conn.close()
    return jsonify({"id": pid}), 201


@app.route("/api/projects/<int:pid>")
def get_project(pid):
    conn = db.get_db()
    p = get_project_or_404(conn, pid)
    conn.close()
    return jsonify(dict(p))


@app.route("/api/projects/<int:pid>", methods=["PUT"])
def update_project(pid):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    sets, vals = [], []
    for c in PROJECT_FIELDS:
        if c in d:
            sets.append(f"{c} = ?")
            if c == "modules_count":
                try:
                    vals.append(int(d[c]))
                except (ValueError, TypeError):
                    vals.append(1)
            else:
                vals.append(d[c])
    if sets:
        conn.execute("UPDATE projects SET " + ",".join(sets) + " WHERE id = ?", vals + [pid])
        if d.get("delivery_type") in ("Marine", "Retrofit") and conn.execute(
                "SELECT COUNT(*) FROM project_class_items WHERE project_id = ?", (pid,)).fetchone()[0] == 0:
            for s in conn.execute("SELECT * FROM class_checklist_standard ORDER BY stage").fetchall():
                conn.execute(
                    "INSERT INTO project_class_items(project_id, stage, title, timing, owner,"
                    " touchpoint, exit_criteria) VALUES (?,?,?,?,?,?,?)",
                    (pid, s["stage"], s["title"], s["timing"], s["owner"], s["touchpoint"],
                     s["exit_criteria"]))
        if "contract_date" in d:
            for t in conn.execute(
                    "SELECT milestone_no, week_offset, due_date FROM timeline WHERE project_id = ?",
                    (pid,)).fetchall():
                if not t["due_date"]:
                    conn.execute("UPDATE timeline SET due_date = ? WHERE project_id = ? AND milestone_no = ?",
                                 (milestone_due_date(d["contract_date"], t["week_offset"], 0,
                                                     t["milestone_no"]), pid, t["milestone_no"]))
        bump_rev(conn)
        audit(conn, pid, "project", pid, "update", ",".join(sets))
        conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/projects/<int:pid>/log")
def project_log(pid):
    conn = db.get_db()
    rows = conn.execute("SELECT * FROM audit WHERE project_id = ? ORDER BY id DESC LIMIT 500",
                        (pid,)).fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/projects/<int:pid>/dashboard")
def dashboard(pid):
    conn = db.get_db()
    p = get_project_or_404(conn, pid)
    open_points = conn.execute(
        "SELECT COUNT(*) FROM opl WHERE project_id = ? AND status != 'Closed'", (pid,)).fetchone()[0]
    blocked = conn.execute(
        "SELECT COUNT(*) FROM opl WHERE project_id = ? AND status = 'Blocked'", (pid,)).fetchone()[0]
    today = date.today().isoformat()
    upcoming = rows_to_dicts(conn.execute(
        "SELECT milestone_no, name, week_offset, due_date, done FROM timeline"
        " WHERE project_id = ? AND done = 0 ORDER BY COALESCE(NULLIF(due_date,''), '9999-12-31'), milestone_no"
        " LIMIT 5", (pid,)).fetchall())
    total_ms = conn.execute("SELECT COUNT(*) FROM timeline WHERE project_id = ?", (pid,)).fetchone()[0]
    done_ms = conn.execute("SELECT COUNT(*) FROM timeline WHERE project_id = ? AND done = 1",
                            (pid,)).fetchone()[0]
    b = conn.execute("SELECT * FROM budget WHERE project_id = ?", (pid,)).fetchone()
    modules = p["modules_count"] or 1
    conn.close()
    return jsonify({
        "project": dict(p),
        "open_points": open_points,
        "blocked_points": blocked,
        "upcoming_milestones": upcoming,
        "milestones_done": done_ms,
        "milestones_total": total_ms,
        "budget": dict(b) if b else None,
        "modules": modules,
    })


# ---------------------------------------------------------------- AI assistant

MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "")
MISTRAL_MODEL = os.environ.get("MISTRAL_MODEL", "mistral-small-latest")
MISTRAL_BASE_URL = os.environ.get("MISTRAL_BASE_URL", "https://api.mistral.ai/v1")


def gather_context(conn, pid=None):
    """Collect a compact data context for the AI summary (portfolio or one project)."""
    today = date.today()
    ctx = {"generated_at": datetime.now().isoformat(timespec="seconds"), "today": today.isoformat()}
    if pid:
        p = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
        if p is None:
            return None
        ctx["scope"] = "project"
        ctx["project"] = dict(p)
        ctx["opl"] = rows_to_dicts(conn.execute(
            "SELECT number, status, description, assignee, start_date, due_date, priority, blocker,"
            " blocker_description FROM opl WHERE project_id = ? ORDER BY number", (pid,)).fetchall())
        ctx["timeline"] = rows_to_dicts(conn.execute(
            "SELECT milestone_no, name, week_offset, due_date, done FROM timeline"
            " WHERE project_id = ? ORDER BY milestone_no", (pid,)).fetchall())
        ctx["wbs_status_counts"] = rows_to_dicts(conn.execute(
            "SELECT item_type, status, COUNT(*) AS n FROM wbs WHERE project_id = ?"
            " GROUP BY item_type, status ORDER BY item_type, status", (pid,)).fetchall())
        ctx["wbs_open_items"] = rows_to_dicts(conn.execute(
            "SELECT code, item_type, name, owner, status FROM wbs WHERE project_id = ?"
            " AND status IN ('In progress', 'Blocked') ORDER BY pos LIMIT 50", (pid,)).fetchall())
        b = conn.execute("SELECT * FROM budget WHERE project_id = ?", (pid,)).fetchone()
        ctx["budget"] = dict(b) if b else {}
        ctx["budget_deviations"] = rows_to_dicts(conn.execute(
            "SELECT description, amount, status, billable FROM budget_deviations WHERE project_id = ?",
            (pid,)).fetchall())
        ctx["payments"] = rows_to_dicts(conn.execute(
            "SELECT seq, label, pct, week, paid FROM payment_milestones WHERE project_id = ? ORDER BY seq",
            (pid,)).fetchall())
        ctx["documents_status"] = rows_to_dicts(conn.execute(
            "SELECT pd.status, COUNT(*) AS n FROM project_documents pd WHERE pd.project_id = ?"
            " GROUP BY pd.status", (pid,)).fetchall())
        if p["delivery_type"] in ("Marine", "Retrofit"):
            ctx["class_checklist"] = rows_to_dicts(conn.execute(
                "SELECT stage, title, status, comment FROM project_class_items WHERE project_id = ?"
                " ORDER BY stage", (pid,)).fetchall())
    else:
        ctx["scope"] = "portfolio"
        ctx["projects"] = rows_to_dicts(conn.execute(
            "SELECT p.id, p.name, p.status, p.delivery_manager, p.customer, p.delivery_type,"
            " p.equipment, p.modules_count, p.module_type, p.contract_date, p.first_delivery_date,"
            " p.last_delivery_date, p.shipyard,"
            " (SELECT COUNT(*) FROM opl o WHERE o.project_id = p.id AND o.status != 'Closed') AS open_points,"
            " (SELECT COUNT(*) FROM opl o WHERE o.project_id = p.id AND o.status != 'Closed'"
            "   AND (o.priority = 'Critical' OR o.blocker = 'Yes')) AS crit_blocked"
            " FROM projects p ORDER BY p.id").fetchall())
        ctx["critical_blocked_opl"] = rows_to_dicts(conn.execute(
            "SELECT o.number, o.description, o.assignee, o.due_date, o.priority, o.blocker,"
            " p.name AS project, p.id AS project_id FROM opl o JOIN projects p ON p.id = o.project_id"
            " WHERE o.status != 'Closed' AND (o.priority = 'Critical' OR o.blocker = 'Yes')"
            " ORDER BY o.due_date LIMIT 50").fetchall())
        ctx["upcoming_milestones"] = []
        for p in ctx["projects"]:
            if not p["contract_date"]:
                continue
            for mno in (9, 13, 14):
                t = conn.execute(
                    "SELECT week_offset, due_date, done FROM timeline WHERE project_id=? AND milestone_no=?",
                    (p["id"], mno)).fetchone()
                if t and not t["done"]:
                    due = t["due_date"] or due_date_for_week(p["contract_date"], t["week_offset"])
                    ctx["upcoming_milestones"].append(
                        {"project": p["name"], "milestone_no": mno, "due": due})
        ctx["open_opl"] = rows_to_dicts(conn.execute(
            "SELECT o.number, o.description, o.assignee, o.due_date, o.priority, o.blocker,"
            " p.name AS project FROM opl o JOIN projects p ON p.id = o.project_id"
            " WHERE o.status != 'Closed' ORDER BY o.due_date LIMIT 200").fetchall())
        ctx["open_milestones"] = rows_to_dicts(conn.execute(
            "SELECT t.milestone_no, t.name, t.due_date, p.name AS project FROM timeline t"
            " JOIN projects p ON p.id = t.project_id"
            " WHERE t.done = 0 AND t.due_date != '' ORDER BY t.due_date LIMIT 200").fetchall())
    ctx["completed_last_week"] = completed_last_week(conn, pid)
    return ctx


_AUDIT_NAME_TABLES = {"wbs": ("wbs", "name"), "opl": ("opl", "description"),
                      "class_checklist": ("project_class_items", "title"),
                      "timeline": ("timeline", "name"),
                      "documents": ("project_documents", None)}


def completed_last_week(conn, pid=None):
    """Items marked Done/Closed/n/a in the last 7 days, from the audit log."""
    ts = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    q = ("SELECT entity, entity_id, action, detail, changed_by, changed_at, project_id FROM audit"
         " WHERE changed_at >= ?")
    args = [ts]
    if pid:
        q += " AND (project_id = ? OR project_id IS NULL)"
        args.append(pid)
    q += " ORDER BY changed_at DESC LIMIT 300"
    out = []
    for r in conn.execute(q, args).fetchall():
        try:
            det = json.loads(r["detail"])
        except (ValueError, TypeError):
            det = {}
        if not isinstance(det, dict):
            continue
        st = det.get("status")
        if st not in ("Done", "n/a", "Closed") and det.get("done") not in (True, 1):
            continue
        name = ""
        tbl = _AUDIT_NAME_TABLES.get(r["entity"])
        if tbl:
            table, col = tbl
            try:
                if table == "timeline":
                    row = conn.execute(
                        "SELECT name AS n FROM timeline WHERE project_id = ? AND milestone_no = ?",
                        (r["project_id"], int(r["entity_id"]))).fetchone()
                elif col:
                    row = conn.execute(f"SELECT {col} AS n FROM {table} WHERE id = ?",
                                       (int(r["entity_id"]),)).fetchone()
                else:
                    row = conn.execute(
                        "SELECT t.doc_name AS n FROM project_documents pd JOIN doc_templates t"
                        " ON t.id = pd.template_id WHERE pd.id = ?", (int(r["entity_id"]),)).fetchone()
                if row:
                    name = row["n"]
            except (ValueError, TypeError):
                pass
        out.append({"entity": r["entity"], "id": r["entity_id"], "name": name,
                    "by": r["changed_by"], "at": r["changed_at"],
                    "project": r["project_id"], "status": st or "done"})
    return out


def _focus_section(title, lo, hi, opl_items, ms_items, project_label=None):
    lines = [f"## {title} ({lo} → {hi})"]
    found = False
    for o in opl_items:
        due = o.get("due_date") or o.get("due") or ""
        if due and lo <= due <= hi:
            found = True
            pj = f"{o['project']} — " if o.get("project") else ""
            lines.append(f"- OPL #{o['number']} {o['description']} ({pj}owner {o.get('assignee') or '—'}, "
                         f"due {due}, {o.get('priority', '')}{', BLOCKED' if o.get('blocker') == 'Yes' else ''})")
    for m in ms_items:
        due = m.get("due_date") or m.get("due") or ""
        if due and lo <= due <= hi:
            found = True
            pj = f"{m['project']} — " if m.get("project") else ""
            lines.append(f"- Milestone M{m['milestone_no']} {m.get('name', '')} ({pj}due {due})")
    if not found:
        lines.append("- Nothing due in this window.")
    return lines


def _week_sections(ctx, opl_items, ms_items):
    today = date.fromisoformat(ctx["today"])
    w1 = (today.isoformat(), (today + timedelta(days=7)).isoformat())
    w2 = ((today + timedelta(days=7)).isoformat(), (today + timedelta(days=14)).isoformat())
    lines = ["", "## Completed last week (last 7 days)"]
    comp = ctx.get("completed_last_week") or []
    pname = {p["id"]: p["name"] for p in ctx.get("projects", [])}
    for c in comp[:12]:
        pj = pname.get(c.get("project"))
        pj = f"{pj} — " if pj else ""
        lines.append(f"- {pj}{c['entity']} {c['name'] or ('#' + str(c['id']))} → {c['status']}"
                     f" (by {c['by']}, {str(c['at'])[:10]})")
    if not comp:
        lines.append("- Nothing marked done/closed in the last 7 days.")
    lines += _focus_section("Focus this week", w1[0], w1[1], opl_items, ms_items)
    lines += _focus_section("Focus next week", w2[0], w2[1], opl_items, ms_items)
    return lines


def local_summary(ctx):
    """Rule-based fallback summary (no external API needed)."""
    lines = []
    if ctx.get("scope") == "portfolio":
        ps = ctx["projects"]
        lines.append(f"# Portfolio summary ({ctx['today']})")
        lines.append(f"- {len(ps)} projects: "
                     f"{sum(1 for p in ps if p['status'] == 'Ongoing')} ongoing, "
                     f"{sum(1 for p in ps if p['status'] == 'Closed')} closed")
        lines.append(f"- Open points total: {sum(p['open_points'] for p in ps)}; "
                     f"critical/blocked: {sum(p['crit_blocked'] for p in ps)}")
        lines += _week_sections(ctx, ctx.get("open_opl", []),
                                ctx.get("open_milestones", []) + ctx.get("upcoming_milestones", []))
        crit = ctx["critical_blocked_opl"]
        if crit:
            lines.append("\n## Critical / blocked open points")
            for o in crit[:15]:
                lines.append(f"- **{o['project']}** #{o['number']} {o['description']} "
                             f"(owner: {o['assignee'] or '—'}, due: {o['due_date'] or '—'}, "
                             f"{o['priority']}{', BLOCKED' if o['blocker'] == 'Yes' else ''})")
        no_cd = [p["name"] for p in ps if not p["contract_date"]]
        if no_cd:
            lines.append("\n## Missing contract date (timeline cannot be computed)")
            lines += [f"- {n}" for n in no_cd]
        up = sorted(ctx["upcoming_milestones"], key=lambda x: x["due"])[:10]
        if up:
            lines.append("\n## Upcoming key milestones")
            lines += [f"- {u['project']}: M{u['milestone_no']} due {u['due']}" for u in up]
        lines.append("\n## Suggested actions")
        if crit:
            lines.append("- Assign owners and dates to all critical/blocked points above; review them in the weekly delivery meeting.")
        if no_cd:
            lines.append("- Fill in contract dates so timelines compute automatically.")
        lines.append("- Check each project's OPL tab and Timeline for red diamonds (critical/blocked points).")
    else:
        p = ctx["project"]
        lines.append(f"# Project summary: {p['name']} ({ctx['today']})")
        lines.append(f"- Status: {p['status']}; delivery manager: {p['delivery_manager'] or '—'}; "
                     f"type: {p['delivery_type'] or '—'}; equipment: {p['equipment'] or '—'}; "
                     f"modules: {p['modules_count']}")
        lines += _week_sections(ctx, ctx["opl"], ctx["timeline"])
        opl = ctx["opl"]
        open_o = [o for o in opl if o["status"] != "Closed"]
        crit = [o for o in open_o if o["priority"] == "Critical" or o["blocker"] == "Yes"]
        lines.append(f"- Open points: {len(open_o)}; critical/blocked: {len(crit)}")
        if crit:
            lines.append("\n## Critical / blocked points")
            for o in crit:
                lines.append(f"- #{o['number']} {o['description']} (owner: {o['assignee'] or '—'}, "
                             f"due: {o['due_date'] or '—'})")
        ms = [m for m in ctx["timeline"] if not m["done"]]
        if ms:
            lines.append("\n## Next milestones")
            for m in ms[:5]:
                lines.append(f"- M{m['milestone_no']} {m['name']} — {m['due_date'] or 'no date'}")
        wbs = ctx["wbs_status_counts"]
        done = sum(r["n"] for r in wbs if r["status"] in ("Done", "n/a"))
        total = sum(r["n"] for r in wbs)
        lines.append(f"\n## WBS progress: {done}/{total} items done or n/a")
        if ctx.get("budget"):
            b = ctx["budget"]
            lines.append(f"- Budget inputs: sales/module €{b['sales_price']}, services €{b['services_price']}, "
                         f"COGS/module €{b['cogs_module']}, direct material €{b['direct_material']}")
        dev = [d for d in ctx["budget_deviations"] if d["status"] != "Closed"]
        if dev:
            lines.append(f"- Open budget deviations: {len(dev)}, total €{sum(d['amount'] for d in dev):,.0f}")
        if ctx.get("class_checklist"):
            cc = ctx["class_checklist"]
            done_cc = sum(1 for c in cc if c["status"] == "Done")
            lines.append(f"- Class/PED checklist: {done_cc}/{len(cc)} stages done")
        lines.append("\n## Suggested actions")
        if crit:
            lines.append("- Resolve or re-plan the critical/blocked points above first — they also show as red diamonds on the Timeline.")
        if ms:
            lines.append(f"- Prepare for M{ms[0]['milestone_no']} ({ms[0]['name']}) — check its WBS activities on the Timeline tab.")
        lines.append("- Keep Master Data complete (contract date drives the timeline; shipyard fields for Marine).")
    return "\n".join(lines)


@app.route("/api/ai/summary", methods=["POST"])
def ai_summary():
    d = body()
    pid = d.get("project_id")
    question = d.get("question", "")
    conn = db.get_db()
    ctx = gather_context(conn, int(pid) if pid else None)
    conn.close()
    if ctx is None:
        return jsonify({"error": "Project not found"}), 404
    if not MISTRAL_API_KEY:
        return jsonify({"ai": False, "text": local_summary(ctx),
                        "note": "MISTRAL_API_KEY is not set — this is the built-in rule-based summary. "
                                "Set the MISTRAL_API_KEY environment variable to enable Mistral AI summaries."})
    system = ("You are a delivery-management analyst for Climeon HP300 projects. "
              "Given the JSON context, produce a concise markdown report: current status, "
              "key analytics (counts, trends, dates), the most critical items (critical/blocked open points, "
              "upcoming milestones, open budget deviations, class/PED stages), and 3-6 concrete suggested actions. "
              "Use headings and bullets. Be factual; only use the provided data.")
    user_msg = (question + "\n\nContext JSON:\n" + json.dumps(ctx, ensure_ascii=False, default=str))
    payload = {
        "model": MISTRAL_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_msg}],
        "temperature": 0.3,
    }
    try:
        req = urllib.request.Request(
            MISTRAL_BASE_URL.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer " + MISTRAL_API_KEY, "Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        audit_ctx = pid if pid else None
        conn = db.get_db()
        audit(conn, audit_ctx, "ai_summary", 0, "request", (ctx.get("scope") or "") + ": " + question[:120])
        conn.commit()
        conn.close()
        return jsonify({"ai": True, "text": text})
    except Exception as e:
        return jsonify({"ai": False, "error": f"AI request failed: {e}",
                        "text": local_summary(ctx)}), 502


# ---------------------------------------------------------------- WBS

@app.route("/api/projects/<int:pid>/wbs")
def wbs_list(pid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    rows = conn.execute("SELECT * FROM wbs WHERE project_id = ? ORDER BY pos", (pid,)).fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/projects/<int:pid>/wbs", methods=["POST"])
def wbs_add(pid):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    parent = d.get("parent_code", "")
    code = d.get("code", "")
    if not code and parent:
        prefix = parent + "."
        n = conn.execute("SELECT COUNT(*) FROM wbs WHERE project_id = ? AND parent_code = ?",
                         (pid, parent)).fetchone()[0]
        code = f"{prefix}{n + 1}"
    if not code:
        code = str(conn.execute("SELECT COUNT(*) FROM wbs WHERE project_id = ?", (pid,)).fetchone()[0] + 1)
    pos = conn.execute("SELECT COALESCE(MAX(pos), -1) + 1 FROM wbs WHERE project_id = ?", (pid,)).fetchone()[0]
    owner = d.get("owner", "")
    if not owner:
        dm = conn.execute("SELECT delivery_manager FROM projects WHERE id = ?", (pid,)).fetchone()
        owner = dm["delivery_manager"] if dm else ""
    cur = conn.execute(
        "INSERT INTO wbs(project_id, code, item_type, name, parent_code, doc_ref, owner, pos)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (pid, code, d.get("item_type", "activity"), d.get("name", ""), parent,
         d.get("doc_ref", ""), owner, pos))
    bump_rev(conn)
    audit(conn, pid, "wbs", cur.lastrowid, "create", f"{code} {d.get('name', '')}")
    conn.commit()
    conn.close()
    return jsonify({"id": cur.lastrowid, "code": code}), 201


@app.route("/api/projects/<int:pid>/wbs/<int:wid>", methods=["PUT", "DELETE"])
def wbs_edit(pid, wid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    row = conn.execute("SELECT * FROM wbs WHERE id = ? AND project_id = ?", (wid, pid)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM wbs WHERE id = ?", (wid,))
        audit(conn, pid, "wbs", wid, "delete", f"{row['code']} {row['name']}")
    else:
        d = body()
        sets, vals = [], []
        for c in ["code", "item_type", "name", "parent_code", "doc_ref", "owner",
                  "planned_date", "actual_date", "status"]:
            if c in d:
                sets.append(f"{c} = ?")
                vals.append(d[c])
        if sets:
            conn.execute("UPDATE wbs SET " + ",".join(sets) + " WHERE id = ?", vals + [wid])
            audit(conn, pid, "wbs", wid, "update", json.dumps({**d, "code": row["code"], "name": row["name"]}))
            if "planned_date" in d or "actual_date" in d:
                sync_timeline_from_wbs_row(conn, pid, conn.execute(
                    "SELECT * FROM wbs WHERE id = ?", (wid,)).fetchone())
    bump_rev(conn)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- timeline

@app.route("/api/projects/<int:pid>/timeline")
def timeline_get(pid):
    module_idx = int(request.args.get("module", 0) or 0)
    conn = db.get_db()
    p = get_project_or_404(conn, pid)
    rows = conn.execute("SELECT * FROM timeline WHERE project_id = ? ORDER BY milestone_no",
                        (pid,)).fetchall()
    wbs_dates = {}
    for w in conn.execute(
            "SELECT code, planned_date, actual_date FROM wbs WHERE project_id = ? AND item_type = 'milestone'",
            (pid,)).fetchall():
        m = _wbs_mno(w["code"])
        if m is not None:
            wbs_dates[m] = w["actual_date"] or w["planned_date"] or ""
    out = []
    for t in rows:
        computed = milestone_due_date(p["contract_date"], t["week_offset"], module_idx, t["milestone_no"])
        base = wbs_dates.get(t["milestone_no"]) or t["due_date"] or milestone_due_date(
            p["contract_date"], t["week_offset"], 0, t["milestone_no"])
        effective = base
        shift = module_shift_weeks(t["milestone_no"], module_idx)
        if shift and base:
            bd = parse_date(base)
            if bd:
                effective = (bd + timedelta(weeks=shift)).isoformat()
        out.append({
            "milestone_no": t["milestone_no"], "name": t["name"],
            "week_offset": t["week_offset"], "due_date": effective,
            "computed_due_date": computed, "done": t["done"],
        })
    critical = rows_to_dicts(conn.execute(
        "SELECT id, number, description, due_date, assignee, priority, blocker FROM opl"
        " WHERE project_id = ? AND status != 'Closed'"
        " AND (priority = 'Critical' OR blocker = 'Yes')", (pid,)).fetchall())
    conn.close()
    return jsonify({"milestones": out, "critical_opl": critical,
                    "contract_date": p["contract_date"], "module": module_idx,
                    "modules": p["modules_count"] or 1})


@app.route("/api/projects/<int:pid>/timeline/<int:mno>", methods=["PUT"])
def timeline_update(pid, mno):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    row = conn.execute("SELECT * FROM timeline WHERE project_id = ? AND milestone_no = ?",
                       (pid, mno)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    sets, vals = [], []
    if "due_date" in d:
        sets.append("due_date = ?")
        vals.append(d["due_date"])
    if "done" in d:
        sets.append("done = ?")
        vals.append(1 if d["done"] else 0)
    if sets:
        conn.execute("UPDATE timeline SET " + ",".join(sets) +
                     " WHERE project_id = ? AND milestone_no = ?", vals + [pid, mno])
        if "due_date" in d:
            sync_wbs_from_timeline_row(conn, pid, mno, d["due_date"])
        bump_rev(conn)
        audit(conn, pid, "timeline", mno, "update", json.dumps({**d, "milestone": mno}))
        conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- OPL

@app.route("/api/projects/<int:pid>/opl")
def opl_list(pid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    rows = conn.execute("SELECT * FROM opl WHERE project_id = ? ORDER BY number", (pid,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["duration_days"] = days_between(d["start_date"], d["due_date"])
        out.append(d)
    conn.close()
    return jsonify(out)


@app.route("/api/projects/<int:pid>/opl", methods=["POST"])
def opl_add(pid):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    number = conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM opl WHERE project_id = ?",
                          (pid,)).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO opl(project_id, number, status, description, assignee, start_date, due_date,"
        " priority, blocker, blocker_description, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (pid, number, d.get("status", "Open"), d.get("description", ""), d.get("assignee", ""),
         d.get("start_date", ""), d.get("due_date", ""), d.get("priority", "Mid"),
         d.get("blocker", "No"), d.get("blocker_description", ""), user()))
    bump_rev(conn)
    audit(conn, pid, "opl", cur.lastrowid, "create", f"#{number} {d.get('description', '')[:80]}")
    conn.commit()
    conn.close()
    return jsonify({"id": cur.lastrowid, "number": number}), 201


@app.route("/api/projects/<int:pid>/opl/<int:oid>", methods=["PUT", "DELETE"])
def opl_edit(pid, oid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    row = conn.execute("SELECT * FROM opl WHERE id = ? AND project_id = ?", (oid, pid)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM opl WHERE id = ?", (oid,))
        audit(conn, pid, "opl", oid, "delete", f"#{row['number']} {row['description'][:80]}")
    else:
        d = body()
        sets, vals = [], []
        for c in ["status", "description", "assignee", "start_date", "due_date", "priority", "blocker",
                  "blocker_description"]:
            if c in d:
                sets.append(f"{c} = ?")
                vals.append(d[c])
        if sets:
            conn.execute("UPDATE opl SET " + ",".join(sets) + " WHERE id = ?", vals + [oid])
            audit(conn, pid, "opl", oid, "update", json.dumps({**d, "number": row["number"]}))
    bump_rev(conn)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- budget

@app.route("/api/projects/<int:pid>/budget")
def budget_get(pid):
    conn = db.get_db()
    p = get_project_or_404(conn, pid)
    b = conn.execute("SELECT * FROM budget WHERE project_id = ?", (pid,)).fetchone()
    payments = rows_to_dicts(conn.execute(
        "SELECT * FROM payment_milestones WHERE project_id = ? ORDER BY seq", (pid,)).fetchall())
    cashout = rows_to_dicts(conn.execute(
        "SELECT * FROM cash_out WHERE project_id = ? ORDER BY week, id", (pid,)).fetchall())
    deviations = rows_to_dicts(conn.execute(
        "SELECT * FROM budget_deviations WHERE project_id = ? ORDER BY id", (pid,)).fetchall())
    conn.close()
    modules = p["modules_count"] or 1
    b = dict(b) if b else {"sales_price": 0, "services_price": 0, "cogs_module": 0,
                           "service_costs": 0, "direct_material": 0}
    max_week = max([78 + 4 * (modules - 1)] + [c["week"] for c in cashout] +
                   [pm["week"] for pm in payments] + [0])
    weeks = list(range(0, max_week + 1))
    cash_in = [0.0] * (max_week + 1)
    sales_total = (b["sales_price"] or 0) * modules
    services = b["services_price"] or 0
    for pm in payments:
        amt = sales_total * (pm["pct"] or 0) / 100.0
        if pm["seq"] == max((x["seq"] for x in payments), default=pm["seq"]):
            amt += services
        if 0 <= pm["week"] <= max_week:
            cash_in[pm["week"]] += amt
    cash_out_w = [0.0] * (max_week + 1)
    dm_total = (b["direct_material"] or 0) * modules
    for c in cashout:
        mode = c["mode"] or "fixed"
        if mode == "pct_dm":
            amt = dm_total * (c["pct_of_dm"] or 0) / 100.0
        elif mode == "pct_sales":
            amt = sales_total * (c["pct_of_sales"] or 0) / 100.0
        elif mode == "spread":
            amt = (c["cost"] or 0) * modules
            if max_week >= 0:
                for w in range(max_week + 1):
                    cash_out_w[w] += amt / (max_week + 1)
            continue
        else:
            amt = (c["cost"] or 0) * modules
        if 0 <= c["week"] <= max_week:
            cash_out_w[c["week"]] += amt
    cumulative = []
    run = 0.0
    for w in weeks:
        run += cash_in[w] - cash_out_w[w]
        cumulative.append(run)
    if modules and b["service_costs"]:
        cash_out_w[max_week] += b["service_costs"] * modules
        run = 0.0
        cumulative = []
        for w in weeks:
            run += cash_in[w] - cash_out_w[w]
            cumulative.append(run)
    total_planned = sum((c["planned"] or c["cost"] or 0) for c in cashout)
    total_forecast = sum((c["forecast"] or c["planned"] or c["cost"] or 0) for c in cashout)
    total_actual = sum((c["actual"] or 0) for c in cashout)
    dev_total = sum((d["amount"] or 0) for d in deviations if d["status"] != "Closed")
    return jsonify({
        "inputs": b, "payments": payments, "cashout": cashout, "deviations": deviations,
        "modules": modules,
        "weeks": weeks, "cash_in": cash_in, "cash_out": cash_out_w, "cumulative": cumulative,
        "sales_total": sales_total,
        "totals": {"planned": total_planned, "forecast": total_forecast,
                   "actual": total_actual, "deviations": dev_total},
    })


@app.route("/api/projects/<int:pid>/budget", methods=["PUT"])
def budget_put(pid):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    inputs = d.get("inputs", {})
    conn.execute(
        "UPDATE budget SET sales_price=?, services_price=?, cogs_module=?, service_costs=?,"
        " direct_material=? WHERE project_id=?",
        (float(inputs.get("sales_price") or 0), float(inputs.get("services_price") or 0),
         float(inputs.get("cogs_module") or 0), float(inputs.get("service_costs") or 0),
         float(inputs.get("direct_material") or 0), pid))
    if "payments" in d:
        conn.execute("DELETE FROM payment_milestones WHERE project_id = ?", (pid,))
        for i, pm in enumerate(d["payments"], start=1):
            conn.execute(
                "INSERT INTO payment_milestones(project_id, seq, label, pct, week, paid)"
                " VALUES (?,?,?,?,?,?)",
                (pid, i, pm.get("label", ""), float(pm.get("pct") or 0), int(pm.get("week") or 0),
                 1 if pm.get("paid") in (True, 1, "Yes", "yes") else 0))
    if "cashout" in d:
        conn.execute("DELETE FROM cash_out WHERE project_id = ?", (pid,))
        for c in d["cashout"]:
            conn.execute(
                "INSERT INTO cash_out(project_id, week, label, cost, pct_of_dm, pct_of_sales, mode,"
                " planned, forecast, actual) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (pid, int(c.get("week") or 0), c.get("label", ""), float(c.get("cost") or 0),
                 float(c["pct_of_dm"]) if c.get("pct_of_dm") not in (None, "") else None,
                 float(c["pct_of_sales"]) if c.get("pct_of_sales") not in (None, "") else None,
                 c.get("mode", "fixed"),
                 float(c.get("planned") or 0), float(c.get("forecast") or 0),
                 float(c.get("actual") or 0)))
    if "deviations" in d:
        conn.execute("DELETE FROM budget_deviations WHERE project_id = ?", (pid,))
        for dv in d["deviations"]:
            conn.execute(
                "INSERT INTO budget_deviations(project_id, description, amount, status, billable,"
                " ref_link) VALUES (?,?,?,?,?,?)",
                (pid, dv.get("description", ""), float(dv.get("amount") or 0),
                 dv.get("status", "Request"), dv.get("billable", "No"), dv.get("ref_link", "")))
    bump_rev(conn)
    audit(conn, pid, "budget", pid, "update", json.dumps(d)[:200])
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- documents

@app.route("/api/document-templates")
def doc_templates():
    conn = db.get_db()
    rows = conn.execute("SELECT * FROM doc_templates ORDER BY id").fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/document-templates", methods=["POST"])
def doc_template_add():
    d = body()
    cols = ["phase", "consolidated", "code", "description", "seq", "doc_name", "template",
            "sample", "owner", "reviewer", "approver", "rina", "abs", "customer", "internal",
            "hard_copies", "gate1", "gate2", "gate3", "gate4", "gate5", "comment"]
    conn = db.get_db()
    cur = conn.execute(
        "INSERT INTO doc_templates(" + ",".join(cols) + ") VALUES (" + ",".join("?" * len(cols)) + ")",
        [d.get(c, "") for c in cols])
    tid = cur.lastrowid
    for p in conn.execute("SELECT id FROM projects").fetchall():
        conn.execute("INSERT INTO project_documents(project_id, template_id) VALUES (?,?)",
                     (p["id"], tid))
    bump_rev(conn)
    audit(conn, None, "doc_templates", tid, "create", d.get("doc_name", ""))
    conn.commit()
    conn.close()
    return jsonify({"id": tid}), 201


@app.route("/api/projects/<int:pid>/documents")
def project_documents(pid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    rows = conn.execute(
        "SELECT pd.id, pd.status, pd.link, pd.comment, t.*"
        " FROM project_documents pd JOIN doc_templates t ON t.id = pd.template_id"
        " WHERE pd.project_id = ? ORDER BY t.id", (pid,)).fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/projects/<int:pid>/documents/<int:did>", methods=["PUT"])
def project_document_update(pid, did):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    row = conn.execute("SELECT * FROM project_documents WHERE id = ? AND project_id = ?",
                       (did, pid)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    sets, vals = [], []
    for c in ["status", "link", "comment"]:
        if c in d:
            sets.append(f"{c} = ?")
            vals.append(d[c])
    if sets:
        conn.execute("UPDATE project_documents SET " + ",".join(sets) + " WHERE id = ?", vals + [did])
        bump_rev(conn)
        audit(conn, pid, "documents", did, "update", json.dumps(d))
        conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- class checklist

@app.route("/api/projects/<int:pid>/class")
def class_list(pid):
    conn = db.get_db()
    p = get_project_or_404(conn, pid)
    items = rows_to_dicts(conn.execute(
        "SELECT * FROM project_class_items WHERE project_id = ? ORDER BY stage", (pid,)).fetchall())
    conn.close()
    return jsonify({"delivery_type": p["delivery_type"], "items": items})


@app.route("/api/projects/<int:pid>/class/<int:cid>", methods=["PUT"])
def class_update(pid, cid):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    row = conn.execute("SELECT * FROM project_class_items WHERE id = ? AND project_id = ?",
                       (cid, pid)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    sets, vals = [], []
    for c in ["status", "comment"]:
        if c in d:
            sets.append(f"{c} = ?")
            vals.append(d[c])
    if sets:
        conn.execute("UPDATE project_class_items SET " + ",".join(sets) + " WHERE id = ?",
                     vals + [cid])
        bump_rev(conn)
        audit(conn, pid, "class_checklist", cid, "update", json.dumps({**d, "stage": row["stage"]}))
        conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- contacts

@app.route("/api/projects/<int:pid>/contacts")
def contacts_list(pid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    rows = conn.execute("SELECT * FROM contacts WHERE project_id = ? ORDER BY company, last_name",
                        (pid,)).fetchall()
    conn.close()
    return jsonify(rows_to_dicts(rows))


@app.route("/api/projects/<int:pid>/contacts", methods=["POST"])
def contact_add(pid):
    d = body()
    conn = db.get_db()
    get_project_or_404(conn, pid)
    cols = ["company", "first_name", "last_name", "role", "email", "phone", "language", "contact_way"]
    cur = conn.execute(
        "INSERT INTO contacts(project_id, " + ",".join(cols) + ") VALUES (?" + ",?" * len(cols) + ")",
        [pid] + [d.get(c, "") for c in cols])
    bump_rev(conn)
    audit(conn, pid, "contacts", cur.lastrowid, "create",
          f"{d.get('first_name', '')} {d.get('last_name', '')} ({d.get('company', '')})")
    conn.commit()
    conn.close()
    return jsonify({"id": cur.lastrowid}), 201


@app.route("/api/projects/<int:pid>/contacts/<int:cid>", methods=["PUT", "DELETE"])
def contact_edit(pid, cid):
    conn = db.get_db()
    get_project_or_404(conn, pid)
    row = conn.execute("SELECT * FROM contacts WHERE id = ? AND project_id = ?", (cid, pid)).fetchone()
    if row is None:
        conn.close()
        abort(404)
    if request.method == "DELETE":
        conn.execute("DELETE FROM contacts WHERE id = ?", (cid,))
        audit(conn, pid, "contacts", cid, "delete", f"{row['first_name']} {row['last_name']}")
    else:
        d = body()
        cols = ["company", "first_name", "last_name", "role", "email", "phone", "language", "contact_way"]
        sets, vals = [], []
        for c in cols:
            if c in d:
                sets.append(f"{c} = ?")
                vals.append(d[c])
        if sets:
            conn.execute("UPDATE contacts SET " + ",".join(sets) + " WHERE id = ?", vals + [cid])
            audit(conn, pid, "contacts", cid, "update", f"{row['first_name']} {row['last_name']}")
    bump_rev(conn)
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


seed_library()

if __name__ == "__main__":
    host = os.environ.get("DELIVERY_HOST", "127.0.0.1")
    port = int(os.environ.get("DELIVERY_PORT", "5000"))
    app.run(host=host, port=port, debug=False, threaded=True)
