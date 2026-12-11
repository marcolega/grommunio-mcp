"""
Conversione degli allegati in qualcosa che un assistente sa leggere: testo e immagini.

Il client MCP di claude.ai accetta solo testo e immagini, non file binari incorporati.
Qui i documenti comuni diventano testo (PDF, Word, Excel, PowerPoint, OpenDocument, RTF,
email .eml), le pagine scansionate e le immagini diventano immagini, e gli archivi (zip, tar,
gz, 7z, rar...) si elencano e si aprono, anche uno dentro l'altro.

Nessuna dipendenza da exchangelib: si prova da solo con dei file.
"""

from __future__ import annotations

import bz2
import datetime as dt
import email
import email.policy
import gzip
import io
import lzma
import os
import re
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

MAX_DOC_CHARS = int(os.environ.get("MAX_DOC_CHARS", "60000"))     # testo per risposta
MAX_DOC_IMAGES = int(os.environ.get("MAX_DOC_IMAGES", "8"))       # immagini per risposta
MAX_ENTRY_MB = float(os.environ.get("MAX_GET_ATTACH_MB", "20"))   # file estratto da un archivio
IMAGE_MAX_PX = int(os.environ.get("IMAGE_MAX_PX", "2000"))        # lato lungo delle immagini
PDF_SCALE = float(os.environ.get("PDF_SCALE", "2"))               # 2 = 144 dpi
TOOL_TIMEOUT = 60

# il server sostituisce questa funzione con il suo convertitore HTML -> testo
html_to_text = lambda s: re.sub(r"<[^>]+>", " ", s)  # noqa: E731

TEXT_EXT = {"txt", "csv", "tsv", "json", "xml", "html", "htm", "md", "log", "ics", "vcf",
            "ini", "cfg", "conf", "yaml", "yml", "sql", "py", "js", "css", "sh", "bat", "ps1"}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "heic", "heif"}
SAFE_IMAGE = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
TAR_SUFFIX = (".tar", ".tgz", ".tar.gz", ".tbz", ".tbz2", ".tar.bz2", ".txz", ".tar.xz")
BSDTAR_EXT = {"7z", "rar", "cab", "iso", "lzh", "lha", "arj", "xar", "cpio"}
JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db", "desktop.ini")


class DocError(ValueError):
    """Errore da mostrare all'utente così com'è."""


@dataclass
class Part:
    kind: str                 # "text" | "image"
    text: str = ""
    data: bytes = b""
    mime: str = ""


@dataclass
class Budget:
    chars: int = MAX_DOC_CHARS
    images: int = MAX_DOC_IMAGES
    truncated: bool = False
    skipped_images: int = 0

    def take(self, text: str, hint: str = "") -> str:
        if len(text) <= self.chars:
            self.chars -= len(text)
            return text
        cut = text[: max(self.chars, 0)]
        self.chars = 0
        self.truncated = True
        return cut + f"\n[... testo troncato a {MAX_DOC_CHARS} caratteri{hint}]"

    def image_ok(self) -> bool:
        if self.images > 0:
            self.images -= 1
            return True
        self.skipped_images += 1
        return False


@dataclass
class Opts:
    pages: str | None = None
    as_images: bool = False
    all_files: bool = False
    password: str | None = None
    rows: str | None = None
    text_only: bool = False
    budget: Budget = field(default_factory=Budget)


# ---------------------------------------------------------------- utilità

def ext_of(name: str) -> str:
    n = (name or "").lower()
    for s in TAR_SUFFIX:
        if n.endswith(s):
            return "tar"
    return n.rsplit(".", 1)[-1] if "." in n else ""


def human(n: int | None) -> str:
    if n is None:
        return "?"
    for unit in ("byte", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "byte" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def parse_pages(spec: str | None, n: int) -> list[int]:
    """'1-3,5,8-' -> indici 0-based validi. None = tutte."""
    if not spec or not spec.strip():
        return list(range(n))
    out: set[int] = set()
    for chunk in spec.replace(" ", "").split(","):
        if not chunk:
            continue
        a, sep, b = chunk.partition("-")
        try:
            lo = int(a) if a else 1
            hi = (int(b) if b else n) if sep else lo
        except ValueError:
            raise DocError(f"Intervallo di pagine non valido: '{spec}' (es. 1-3,5)") from None
        out.update(range(max(lo, 1) - 1, min(hi, n)))
    if not out:
        raise DocError(f"Nessuna pagina valida in '{spec}' (il documento ne ha {n})")
    return sorted(out)


def fmt_ranges(nums: list[int], n: int) -> str:
    """[3,4,5,9] (1-based) -> '3-5,9'; se l'ultimo intervallo arriva a n -> '20-'."""
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        a, b = nums[i], nums[j]
        out.append(f"{a}-" if b == n and j == len(nums) - 1 and a != b else
                   str(a) if a == b else f"{a}-{b}")
        i = j + 1
    return ",".join(out)


def parse_rows(spec: str | None) -> tuple[int, int | None]:
    """'1001-2000' | '1001-' | '50' -> (inizio, fine o None)."""
    if not spec or not spec.strip():
        return 1, None
    m = re.fullmatch(r"\s*(\d*)\s*(-?)\s*(\d*)\s*", spec)
    if not m or not (m.group(1) or m.group(3)):
        raise DocError(f"rows non valido: '{spec}' (es. rows='1001-2000' o rows='1001-')")
    lo = int(m.group(1) or 1)
    hi = int(m.group(3)) if m.group(3) else (None if m.group(2) else lo)
    if hi is not None and hi < lo:
        raise DocError(f"rows non valido: '{spec}'")
    return max(lo, 1), hi


def stop_note(what: str, resume: str) -> str:
    return f"[... {what}: per continuare usa {resume}]"


def decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("cp1252", errors="replace")


def fmt_cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "VERO" if v else "FALSO"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time() else v.isoformat(sep=" ", timespec="minutes")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    return str(v).replace("\t", " ").replace("\r\n", " ").replace("\n", " ")


def rows_to_text(rows) -> list[str]:
    lines = []
    for r in rows:
        cells = [fmt_cell(v) for v in r]
        while cells and not cells[-1]:
            cells.pop()
        if cells:
            lines.append("\t".join(cells))
    return lines


def run_tool(args: list[str], data: bytes, suffix: str, limit: int | None = None) -> bytes:
    """Esegue un programma esterno su una copia temporanea del file (in /tmp, tmpfs)."""
    with tempfile.NamedTemporaryFile(suffix=suffix) as f:
        f.write(data)
        f.flush()
        try:
            p = subprocess.Popen([*args, f.name] if "{}" not in args else
                                 [a.replace("{}", f.name) for a in args],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            raise DocError(f"Programma {args[0]} non disponibile nel container") from None
        cap = limit or int(MAX_ENTRY_MB * 1048576)
        out = p.stdout.read(cap + 1)
        if len(out) > cap:
            p.kill()
            p.wait()
            raise DocError(f"Contenuto estratto oltre {human(cap)}: troppo grande")
        try:
            _, err = p.communicate(timeout=TOOL_TIMEOUT)
        except subprocess.TimeoutExpired:
            p.kill()
            raise DocError(f"{args[0]}: tempo scaduto") from None
        if p.returncode != 0 and not out:
            raise DocError(f"{args[0]}: {err.decode(errors='replace').strip()[:300]}")
        return out


# ---------------------------------------------------------------- immagini

def _pil():
    from PIL import Image
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    Image.MAX_IMAGE_PIXELS = 120_000_000
    return Image


def _encode(img) -> tuple[bytes, str]:
    if img.mode not in ("RGB", "L"):
        bg = _pil().new("RGB", img.size, "white")
        if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
            img = img.convert("RGBA")
            bg.paste(img, mask=img.split()[-1])
        else:
            bg.paste(img.convert("RGB"))
        img = bg
    img.thumbnail((IMAGE_MAX_PX, IMAGE_MAX_PX))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82, optimize=True)
    return buf.getvalue(), "image/jpeg"


def image_parts(name: str, data: bytes, o: Opts) -> list[Part]:
    Image = _pil()
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:  # noqa: BLE001
        raise DocError(f"Immagine non leggibile ({e})") from None
    frames = getattr(img, "n_frames", 1)
    info = f"{name}: immagine {img.format or ''} {img.width}x{img.height}"
    out: list[Part] = []
    multi = img.format == "TIFF" and frames > 1
    if img.format in SAFE_IMAGE and max(img.size) <= IMAGE_MAX_PX and len(data) <= 3 * 1048576:
        if o.budget.image_ok():
            out.append(Part("image", data=data, mime=SAFE_IMAGE[img.format]))
        return [Part("text", text=info), *out]
    if not multi:
        if o.budget.image_ok():
            b, mime = _encode(img)
            out.append(Part("image", data=b, mime=mime))
        return [Part("text", text=info), *out]
    # TIFF a più pagine (fax, scansioni): una immagine per pagina
    sel = parse_pages(o.pages, frames)
    info += f", {frames} pagine"
    if o.text_only:
        return [Part("text", text=info + " (solo immagini: per vederle richiama senza text_only)")]
    for idx, i in enumerate(sel):
        if not o.budget.image_ok():
            out.append(Part("text", text=stop_note(f"limite di {MAX_DOC_IMAGES} immagini per risposta",
                                                  f"pages='{fmt_ranges([x + 1 for x in sel[idx:]], frames)}'")))
            break
        img.seek(i)
        b, mime = _encode(img.copy())
        out += [Part("text", text=f"--- pagina {i + 1} ---"), Part("image", data=b, mime=mime)]
    return [Part("text", text=info), *out]


# ---------------------------------------------------------------- PDF

def pdf_parts(name: str, data: bytes, o: Opts) -> list[Part]:
    import pypdfium2 as pdfium
    try:
        pdf = pdfium.PdfDocument(data, password=o.password)
    except pdfium.PdfiumError as e:
        if "password" in str(e).lower():
            raise DocError("PDF protetto da password: indica password") from None
        raise DocError(f"PDF non leggibile ({e})") from None
    body: list[Part] = []
    scanned, no_image = [], []
    try:
        n = len(pdf)
        sel = parse_pages(o.pages, n)
        for idx, i in enumerate(sel):
            page = pdf[i]
            try:
                tp = page.get_textpage()
                t = tp.get_text_range().replace("\r\n", "\n").replace("\r", "\n").strip()
                tp.close()
                sparse = len(re.sub(r"\s", "", t)) < 30
                want_img = (o.as_images or sparse) and not o.text_only
                chunk = ("\n" if idx else "") + f"--- pagina {i + 1} ---" + (f"\n{t}" if t else " (senza testo)")
                rest = fmt_ranges([x + 1 for x in sel[idx:]], n)
                if len(chunk) > o.budget.chars and idx > 0:
                    body.append(Part("text", text=stop_note(
                        f"limite di {MAX_DOC_CHARS} caratteri raggiunto", f"pages='{rest}'")))
                    break
                if want_img and o.budget.images <= 0:
                    body.append(Part("text", text=stop_note(
                        f"limite di {MAX_DOC_IMAGES} immagini per risposta raggiunto", f"pages='{rest}'")))
                    break
                if len(chunk) > o.budget.chars:      # prima pagina più lunga del limite (raro)
                    after = fmt_ranges([x + 1 for x in sel[idx + 1:]], n)
                    chunk = o.budget.take(chunk, f"; pagina {i + 1} incompleta"
                                                 + (f", poi pages='{after}'" if after else ""))
                else:
                    o.budget.chars -= len(chunk)
                body.append(Part("text", text=chunk))
                if sparse:
                    scanned.append(i + 1)
                if want_img:
                    o.budget.images -= 1
                    b, mime = _encode(page.render(scale=PDF_SCALE).to_pil())
                    body.append(Part("image", data=b, mime=mime))
                elif sparse:
                    no_image.append(i + 1)
            finally:
                page.close()
    finally:
        pdf.close()
    head = f"{name}: PDF, {n} {'pagina' if n == 1 else 'pagine'}"
    if len(sel) != n:
        head += f"; richieste: {o.pages}"
    if scanned:
        head += f"; pagine senza testo (scansioni): {fmt_ranges(scanned, 0)}"
        head += (" (per vederle richiama senza text_only)" if no_image
                 else ", ognuna seguita dalla sua immagine")
    elif o.as_images:
        head += "; ogni pagina è seguita dalla sua immagine"
    return [Part("text", text=head), *body]


# ---------------------------------------------------------------- Office (OOXML)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
PAGE = "\f"      # segno di interruzione di pagina nel testo estratto


def _w_text(el, out: list[str]) -> None:
    """Testo di un elemento Word in ordine, con \f dove inizia una nuova pagina."""
    for c in el:
        tag = c.tag
        if tag in (_W + "del", _W + "delText", _W + "instrText", _MC_FALLBACK):
            continue                        # testo cancellato, codici di campo, copie di riserva
        if tag == _W + "t":
            out.append(c.text or "")
        elif tag == _W + "tab":
            out.append("\t")
        elif tag in (_W + "br", _W + "cr"):
            out.append(PAGE if c.get(_W + "type") == "page" else "\n")
        elif tag == _W + "lastRenderedPageBreak":
            out.append(PAGE)                # dove Word aveva iniziato una pagina all'ultimo salvataggio
        elif tag == _W + "pPr":
            pb = c.find(_W + "pageBreakBefore")
            if pb is not None and pb.get(_W + "val", "true") not in ("0", "false", "off"):
                out.append(PAGE)
        elif tag == _W + "p":               # paragrafi annidati (caselle di testo)
            out.append("\n")
            _w_text(c, out)
        else:
            _w_text(c, out)


def docx_text(data: bytes) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    d = docx.Document(io.BytesIO(data))
    lines: list[str] = []

    def para(p):
        buf: list[str] = []
        _w_text(p._p, buf)
        segs = "".join(buf).split(PAGE)
        style = (p.style.name if p.style is not None else "") or ""
        m = re.match(r"(?:Heading|Titolo)\s*(\d)", style)
        prefix = ("#" * int(m.group(1)) + " " if m else "# " if style.startswith("Title")
                  else "- " if ("List" in style or "Elenco" in style) else "")
        for j, seg in enumerate(segs):
            if j:
                lines.append(PAGE)
            seg = seg.strip()
            if seg:
                lines.append(prefix + seg)
                prefix = ""

    def table(tb):
        for row in tb.rows:
            seen, cells, brk = set(), [], False
            for c in row.cells:
                if id(c._tc) in seen:
                    continue
                seen.add(id(c._tc))
                buf: list[str] = []
                _w_text(c._tc, buf)
                t = "".join(buf)
                brk = brk or PAGE in t
                cells.append(" ".join(x.strip() for x in re.split(r"[\n\f]", t) if x.strip()))
            if brk:
                lines.append(PAGE)
            if any(cells):
                lines.append("\t".join(cells))
        lines.append("")

    for sec in d.sections[:1]:
        h = "\n".join(p.text for p in sec.header.paragraphs if p.text.strip())
        if h:
            lines.append(f"[intestazione] {h}")
    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para(Paragraph(child, d))
        elif tag == "tbl":
            table(Table(child, d))
    return "\n".join(lines).strip()


@dataclass
class Sheet:
    name: str
    last_row: int | None                  # ultima riga (se nota senza leggere tutto)
    rows: object                          # funzione -> iteratore di (numero riga, celle)


def _cells(row) -> list[str]:
    cells = [fmt_cell(v) for v in row]
    while cells and not cells[-1]:
        cells.pop()
    return cells


def xlsx_sheets(data: bytes):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)

    def rows_of(ws):
        def gen():
            empty = 0
            for r, row in enumerate(ws.iter_rows(min_row=1, values_only=True), 1):
                cells = _cells(row)
                empty = 0 if cells else empty + 1
                if empty > 5000:          # righe vuote solo formattate fino a fine foglio
                    return
                yield r, cells
        return gen

    sheets = [Sheet(n, wb[n].max_row, rows_of(wb[n])) for n in wb.sheetnames]
    return sheets, wb.close


def xls_sheets(data: bytes):
    import xlrd
    try:
        wb = xlrd.open_workbook(file_contents=data, on_demand=True)
    except Exception as e:  # noqa: BLE001
        raise DocError(f"File Excel non leggibile ({e})") from None

    def rows_of(sh):
        def gen():
            for r in range(sh.nrows):
                row = []
                for c in range(sh.ncols):
                    cell = sh.cell(r, c)
                    v = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            v = xlrd.xldate_as_datetime(v, wb.datemode)
                        except Exception:  # noqa: BLE001
                            pass
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        v = bool(v)
                    row.append(v)
                yield r + 1, _cells(row)
        return gen

    sheets = []
    for i, n in enumerate(wb.sheet_names()):
        sh = wb.sheet_by_index(i)
        sheets.append(Sheet(n, sh.nrows, rows_of(sh)))
    return sheets, wb.release_resources


def ods_sheets(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("content.xml"))
    sheets = []
    for t in root.iter(_q("table", "table")):
        rows, r = [], 0
        for row in t.iter(_q("table", "table-row")):
            cells = []
            for cell in row:
                if cell.tag not in (_q("table", "table-cell"), _q("table", "covered-table-cell")):
                    continue
                txt = " ".join(_odf_inline(p).strip() for p in cell.iter(_q("text", "p")))
                rep = int(cell.get(_q("table", "number-columns-repeated"), "1"))
                cells.extend([txt] * (min(rep, 50) if txt else min(rep, 1)))
            while cells and not cells[-1]:
                cells.pop()
            rep_rows = int(row.get(_q("table", "number-rows-repeated"), "1"))
            for k in range(min(rep_rows, 1000) if cells else 0):
                rows.append((r + k + 1, cells))
            r += rep_rows
        last = rows[-1][0] if rows else 0
        sheets.append(Sheet(t.get(_q("table", "name"), "Foglio"), last, (lambda rr=rows: iter(rr))))
    return sheets, (lambda: None)


def sheets_output(head: str, sheets: list[Sheet], o: Opts) -> tuple[str, str]:
    """Fogli scelti con pages, righe con rows; si ferma sempre a una riga completa e dice
    da quale foglio e riga ripartire."""
    n = len(sheets)
    sel = parse_pages(o.pages, n)
    lo, hi = parse_rows(o.rows)
    head += f", {n} {'foglio' if n == 1 else 'fogli'} ({', '.join(sh.name for sh in sheets)})"
    if o.pages:
        head += f"; fogli richiesti: {o.pages}"
    if o.rows:
        head += f"; righe richieste: {o.rows}"
    rows_arg = f", rows='{o.rows}'" if o.rows else ""
    out, stop = [], None
    for idx, si in enumerate(sel):
        sh = sheets[si]
        title = f"## Foglio {si + 1}: {sh.name}" + (f" (ultima riga {sh.last_row})" if sh.last_row else "")
        if len(title) + 200 > o.budget.chars and idx > 0:
            stop = stop_note(f"limite di {MAX_DOC_CHARS} caratteri raggiunto",
                             f"pages='{fmt_ranges([x + 1 for x in sel[idx:]], n)}'{rows_arg}")
            break
        o.budget.chars -= len(title) + 1
        lines, header, first, last, cut_at = [], None, None, None, None
        for r, cells in sh.rows():
            if not cells:
                continue
            line = "\t".join(cells)
            if header is None:
                header = (r, line)
            if r < lo:
                continue
            if hi is not None and r > hi:
                break
            if not lines and header[0] < r:       # il blocco non parte dall'intestazione
                hl = f"[intestazione, riga {header[0]}] {header[1]}"
                if len(hl) + 1 <= o.budget.chars:
                    o.budget.chars -= len(hl) + 1
                    lines.append(hl)
            if len(line) + 1 > o.budget.chars:
                if first is None and not lines:   # una riga sola oltre il limite (raro)
                    lines.append(o.budget.take(line, f"; riga {r} incompleta"))
                    first = last = r
                    cut_at = r + 1
                else:
                    cut_at = r
                break
            o.budget.chars -= len(line) + 1
            lines.append(line)
            first = r if first is None else first
            last = r
        if first is not None and (lo > 1 or hi is not None or cut_at):
            title += f", righe {first}-{last}"
        out.append(title + "\n" + ("\n".join(lines) if lines else "(nessun dato)"))
        if cut_at:
            end = f"{hi}" if hi is not None else ""
            more = sel[idx + 1:]
            nxt = (f"; poi pages='{fmt_ranges([x + 1 for x in more], n)}'{rows_arg} per i fogli seguenti"
                   if more else "")
            stop = stop_note(f"limite di {MAX_DOC_CHARS} caratteri raggiunto alla riga {last}",
                             f"pages='{si + 1}', rows='{cut_at}-{end}'{nxt}")
            break
    if stop:
        o.budget.truncated = True
        out.append(stop)
    return head, "\n\n".join(out)


def pptx_slides(data: bytes) -> list[str]:
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))

    def shape_lines(shapes, out):
        for sh in shapes:
            if getattr(sh, "shape_type", None) == 6 or hasattr(sh, "shapes"):   # gruppo
                shape_lines(sh.shapes, out)
                continue
            if getattr(sh, "has_text_frame", False) and sh.has_text_frame:
                t = sh.text_frame.text.strip()
                if t:
                    out.append(t)
            if getattr(sh, "has_table", False) and sh.has_table:
                out.extend(rows_to_text([[c.text for c in r.cells] for r in sh.table.rows]))

    slides = []
    for s in prs.slides:
        lines: list[str] = []
        shape_lines(s.shapes, lines)
        if s.has_notes_slide and s.notes_slide.notes_text_frame is not None:
            n = s.notes_slide.notes_text_frame.text.strip()
            if n:
                lines.append(f"[note] {n}")
        slides.append("\n".join(lines))
    return slides


# ---------------------------------------------------------------- OpenDocument

_ODF = {
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
}


def _q(ns, tag):
    return f"{{{_ODF[ns]}}}{tag}"


def _odf_inline(el) -> str:
    out = [el.text or ""]
    for c in el:
        if c.tag == _q("text", "s"):
            out.append(" " * int(c.get(_q("text", "c"), "1")))
        elif c.tag == _q("text", "tab"):
            out.append("\t")
        elif c.tag == _q("text", "line-break"):
            out.append("\n")
        elif c.tag == _q("text", "soft-page-break"):
            out.append(PAGE)
        elif c.tag in (_q("text", "note"),):
            pass
        else:
            out.append(_odf_inline(c))
        out.append(c.tail or "")
    return "".join(out)


def odf_text(data: bytes, kind: str = "odt") -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("content.xml"))
    lines: list[str] = []
    slide = [0]

    def walk(el):
        for c in el:
            if c.tag == _q("text", "h"):
                lvl = int(c.get(_q("text", "outline-level"), "1"))
                t = _odf_inline(c).strip()
                if t:
                    lines.append("#" * lvl + " " + t)
            elif c.tag == _q("text", "p"):
                t = _odf_inline(c).strip()
                if t:
                    lines.append(t)
            elif c.tag == _q("text", "list-item"):
                start = len(lines)
                walk(c)
                if len(lines) > start:
                    lines[start] = "- " + lines[start]
            elif c.tag == _q("text", "soft-page-break"):
                lines.append(PAGE)
            elif c.tag == _q("table", "table"):
                lines.append(f"## {c.get(_q('table', 'name'), 'Tabella')}")
                table(c)
                lines.append("")
            elif c.tag == _q("draw", "page"):
                lines.append(PAGE)
                walk(c)
            else:
                walk(c)

    def table(t):
        for row in t.iter(_q("table", "table-row")):
            cells = []
            for cell in row:
                if cell.tag not in (_q("table", "table-cell"), _q("table", "covered-table-cell")):
                    continue
                txt = " ".join(_odf_inline(p).strip() for p in cell.iter(_q("text", "p")))
                rep = int(cell.get(_q("table", "number-columns-repeated"), "1"))
                cells.extend([txt] * (min(rep, 50) if txt else min(rep, 1)))
            while cells and not cells[-1]:
                cells.pop()
            if cells:
                lines.append("\t".join(cells))

    body = root.find(_q("office", "body"))
    walk(body if body is not None else root)
    return "\n".join(lines).strip()


# ---------------------------------------------------------------- vecchi formati Office, RTF

def doc_text(data: bytes) -> str:
    try:
        return run_tool(["antiword", "-w", "0", "-m", "UTF-8.txt"], data, ".doc").decode("utf-8", "replace")
    except DocError:
        return run_tool(["catdoc", "-d", "utf-8", "-w"], data, ".doc").decode("utf-8", "replace")


def ppt_text(data: bytes) -> str:
    return run_tool(["catppt", "-d", "utf-8"], data, ".ppt").decode("utf-8", "replace")


def rtf_text(data: bytes) -> str:
    from striprtf.striprtf import rtf_to_text
    return rtf_to_text(data.decode("latin-1"), errors="ignore")


# ---------------------------------------------------------------- contenitori

@dataclass
class Entry:
    name: str
    size: int | None
    is_dir: bool = False


def _ooxml_kind(z: zipfile.ZipFile) -> str | None:
    names = set(z.namelist())
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    if "mimetype" in names:
        mt = z.read("mimetype")[:100].decode("ascii", "ignore")
        for k, v in (("text", "odt"), ("spreadsheet", "ods"), ("presentation", "odp")):
            if mt.endswith(k):
                return v
    return None


def detect(name: str, data: bytes) -> str:
    """Tipo logico del file: pdf, docx, xlsx, zip, tar, image, text..."""
    e = ext_of(name)
    head = data[:600]
    if head.startswith(b"%PDF") or (e == "pdf" and b"%PDF" in data[:1024]):
        return "pdf"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                k = _ooxml_kind(z)
        except zipfile.BadZipFile:
            k = None
        if k:
            return k
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0"):            # OLE: .doc, .xls, .ppt, .msg
        return {"doc": "doc", "dot": "doc", "xls": "xls", "xlt": "xls", "ppt": "ppt",
                "pps": "ppt", "msg": "msg"}.get(e, "ole")
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(b"7z\xbc\xaf\x27\x1c") or head.startswith(b"Rar!") or e in BSDTAR_EXT:
        return "bsdtar"
    if e == "tar" or (len(data) > 262 and data[257:262] == b"ustar"):
        return "tar"
    if head.startswith(b"\x1f\x8b") or head.startswith(b"BZh") or head.startswith(b"\xfd7zXZ\x00"):
        try:
            if tarfile.is_tarfile(io.BytesIO(data)):
                return "tar"
        except Exception:  # noqa: BLE001
            pass
        return "compressed"
    if e == "eml" or (e in ("", "txt") and re.match(rb"(?:[\w-]+: .*\r?\n){3}", head)
                      and b"\nSubject:" in data[:8000] and b"\nFrom:" in data[:8000]):
        return "eml"
    if e in IMAGE_EXT or head[:3] == b"\xff\xd8\xff" or head.startswith(b"\x89PNG") \
            or head[:6] in (b"GIF87a", b"GIF89a") or (head[:4] == b"RIFF" and head[8:12] == b"WEBP") \
            or head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image"
    if e in TEXT_EXT:
        return "text"
    if e in ("docx", "xlsx", "xlsm", "pptx", "odt", "ods", "odp", "zip"):
        return "zip"         # dichiarato così ma non è uno zip valido: ci pensa l'apertura
    # testo senza estensione nota: niente byte nulli e quasi tutto stampabile
    sample = data[:4096]
    if sample and b"\x00" not in sample:
        ok = sum(1 for b in sample if b >= 32 or b in (9, 10, 13))
        if ok / len(sample) > 0.95:
            return "text"
    return "unknown"


CONTAINERS = {"zip", "tar", "compressed", "bsdtar", "eml", "msg"}
MESSAGES = {"eml", "msg"}     # contenitori che si leggono come testo, allegati con inner_path


def _skip(name: str) -> bool:
    return any(j in name for j in JUNK)


def list_entries(name: str, data: bytes, kind: str, o: Opts) -> list[Entry]:
    if kind == "zip":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return [Entry(i.filename, i.file_size, i.is_dir()) for i in z.infolist()]
        except zipfile.BadZipFile as e:
            raise DocError(f"Archivio zip non valido ({e})") from None
    if kind == "tar":
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            return [Entry(m.name + ("/" if m.isdir() else ""), m.size if m.isfile() else None, m.isdir())
                    for m in t.getmembers() if m.isfile() or m.isdir()]
    if kind == "compressed":
        inner = re.sub(r"\.(gz|bz2|xz|z)$", "", name, flags=re.I) or "contenuto"
        return [Entry(inner, None)]
    if kind == "bsdtar":
        args = ["bsdtar"] + (["--passphrase", o.password] if o.password else [])
        names = run_tool(args + ["-tf"], data, "." + (ext_of(name) or "bin"), 8 << 20)
        listing = run_tool(args + ["-tvf"], data, "." + (ext_of(name) or "bin"), 8 << 20)
        out = []
        sizes = listing.decode("utf-8", "replace").splitlines()
        for i, n in enumerate(names.decode("utf-8", "replace").splitlines()):
            m = re.match(r"^(\S+)\s+\d+\s+\S+\s+\S+\s+(\d+)\s", sizes[i]) if i < len(sizes) else None
            # cartelle, link e simili (permessi che non iniziano con "-") non sono file
            not_file = n.endswith("/") or bool(m and not m.group(1).startswith("-"))
            out.append(Entry(n, int(m.group(2)) if m else None, not_file))
        return out
    if kind == "eml":
        msg = email.message_from_bytes(data, policy=email.policy.default)
        return [Entry(n, len(b)) for n, b in _eml_attachments(msg)]
    if kind == "msg":
        return [Entry(n, len(b)) for n, b in _msg_attachments(data)]
    raise DocError("Non è un archivio")


def read_entry(name: str, data: bytes, kind: str, entry: str, o: Opts) -> bytes:
    cap = int(MAX_ENTRY_MB * 1048576)
    if kind == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            try:
                info = z.getinfo(entry)
            except KeyError:
                info = next((i for i in z.infolist() if i.filename.lower() == entry.lower()), None)
            if info is None or info.is_dir():
                raise DocError(f"'{entry}' non c'è nell'archivio {name}")
            if info.file_size > cap:
                raise DocError(f"'{entry}' è di {human(info.file_size)}, oltre il limite di {human(cap)}")
            pwd = o.password.encode() if o.password else None
            try:
                with z.open(info, pwd=pwd) as f:
                    return f.read(cap + 1)[:cap]
            except NotImplementedError:
                # (prima di RuntimeError, di cui è sottoclasse) compressione o cifratura AES
                # non gestite da zipfile: ci prova bsdtar
                if info.flag_bits & 1 and not o.password:
                    raise DocError("Archivio protetto da password: indica password") from None
                return read_entry(name, data, "bsdtar", info.filename, o)
            except RuntimeError as e:
                if "password" in str(e).lower() or "encrypted" in str(e).lower():
                    raise DocError("Archivio protetto da password: indica password") from None
                raise DocError(str(e)) from None
    if kind == "tar":
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            try:
                m = t.getmember(entry)
            except KeyError:
                m = next((x for x in t.getmembers() if x.name.lower() == entry.lower()), None)
            if m is None or not m.isfile():
                raise DocError(f"'{entry}' non c'è nell'archivio {name}")
            if m.size > cap:
                raise DocError(f"'{entry}' è di {human(m.size)}, oltre il limite di {human(cap)}")
            return t.extractfile(m).read()
    if kind == "compressed":
        opener = {b"\x1f\x8b": gzip.GzipFile, b"BZ": bz2.BZ2File, b"\xfd7": lzma.LZMAFile}.get(data[:2])
        if opener is None:
            raise DocError("Formato compresso non riconosciuto")
        with opener(fileobj=io.BytesIO(data)) as f:
            out = f.read(cap + 1)
        if len(out) > cap:
            raise DocError(f"Contenuto decompresso oltre il limite di {human(cap)}")
        return out
    if kind == "bsdtar":
        args = ["bsdtar"] + (["--passphrase", o.password] if o.password else [])
        known = {e.name for e in list_entries(name, data, kind, o)}
        if entry not in known:
            low = {k.lower(): k for k in known}
            if entry.lower() not in low:
                raise DocError(f"'{entry}' non c'è nell'archivio {name}")
            entry = low[entry.lower()]
        return run_tool(args + ["-xOf", "{}", "--", entry], data, "." + (ext_of(name) or "bin"))
    if kind == "eml":
        msg = email.message_from_bytes(data, policy=email.policy.default)
        atts = _eml_attachments(msg)
        hit = next((b for n, b in atts if n == entry), None) or next(
            (b for n, b in atts if n.lower() == entry.lower()), None)
        if hit is None:
            raise DocError(f"Allegato '{entry}' non c'è nel messaggio {name}")
        return hit
    if kind == "msg":
        atts = _msg_attachments(data)
        hit = next((b for n, b in atts if n == entry), None) or next(
            (b for n, b in atts if n.lower() == entry.lower()), None)
        if hit is None:
            raise DocError(f"Allegato '{entry}' non c'è nel messaggio {name}")
        return hit
    raise DocError("Non è un archivio")


def _eml_attachments(msg) -> list[tuple[str, bytes]]:
    out = []
    for i, part in enumerate(msg.iter_attachments(), 1):
        ctype = part.get_content_type()
        if ctype == "message/rfc822":
            inner = part.get_content()
            subj = (inner.get("subject") or f"messaggio{i}") if hasattr(inner, "get") else f"messaggio{i}"
            n = re.sub(r'[\\/:*?"<>|]+', "_", str(subj))[:80] + ".eml"
            b = inner.as_bytes() if hasattr(inner, "as_bytes") else bytes(inner)
        else:
            n = part.get_filename() or f"allegato{i}"
            b = part.get_payload(decode=True) or b""
        out.append((n, b))
    return out


def eml_text(data: bytes) -> str:
    msg = email.message_from_bytes(data, policy=email.policy.default)
    lines = [f"{h}: {msg[h]}" for h in ("From", "To", "Cc", "Date", "Subject") if msg[h]]
    body = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None:
        try:
            text = body.get_content()
        except Exception:  # noqa: BLE001
            text = decode_text(body.get_payload(decode=True) or b"")
        if body.get_content_type() == "text/html":
            text = html_to_text(text)
    atts = _eml_attachments(msg)
    if atts:
        lines.append("Allegati: " + ", ".join(f"{n} ({human(len(b))})" for n, b in atts))
    return "\n".join(lines) + "\n\n" + text.strip()


def _open_msg(data: bytes):
    import extract_msg
    try:
        return extract_msg.openMsg(data, delayAttachments=False, errorBehavior=extract_msg.enums.ErrorBehavior.SUPPRESS_ALL)
    except Exception as e:  # noqa: BLE001
        raise DocError(f"Messaggio Outlook (.msg) non leggibile ({e})") from None


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', "_", s).strip()[:80] or "messaggio"


def _msg_attachments(data: bytes) -> list[tuple[str, bytes]]:
    msg = _open_msg(data)
    out, used = [], set()
    try:
        for i, a in enumerate(getattr(msg, "attachments", None) or [], 1):
            payload = getattr(a, "data", None)
            if isinstance(payload, (bytes, bytearray)):
                n = (getattr(a, "longFilename", None) or getattr(a, "shortFilename", None)
                     or getattr(a, "displayName", None) or f"allegato{i}")
                b = bytes(payload)
            elif hasattr(payload, "exportBytes"):          # messaggio Outlook allegato
                n = _safe_name(getattr(payload, "subject", None) or f"messaggio{i}") + ".msg"
                b = payload.exportBytes()
            else:
                continue
            base, k = n, 2
            while n.lower() in used:                       # nomi doppi: "foto.jpg (2)"
                n, k = f"{base} ({k})", k + 1
            used.add(n.lower())
            out.append((n, b))
    finally:
        msg.close()
    return out


def msg_text(data: bytes) -> str:
    msg = _open_msg(data)
    try:
        lines = []
        for label, attr in (("From", "sender"), ("To", "to"), ("Cc", "cc"), ("Date", "date"),
                            ("Subject", "subject")):
            v = getattr(msg, attr, None)
            if v:
                lines.append(f"{label}: {v}")
        text = getattr(msg, "body", None) or ""
        if not text.strip():
            h = getattr(msg, "htmlBody", None)
            if h:
                text = html_to_text(h.decode("utf-8", "replace") if isinstance(h, bytes) else h)
    finally:
        msg.close()
    atts = _msg_attachments(data)
    if atts:
        lines.append("Allegati: " + ", ".join(f"{n} ({human(len(b))})" for n, b in atts))
    return "\n".join(lines) + "\n\n" + text.replace("\r\n", "\n").strip()


# ---------------------------------------------------------------- punto d'ingresso

def _media_images(data: bytes, o: Opts) -> list[Part]:
    """Immagini dentro un documento Office/ODF (utile se il documento è solo immagini)."""
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for n in z.namelist():
            if re.match(r"(word|xl|ppt)/media/|Pictures/", n) and ext_of(n) in IMAGE_EXT:
                if not o.budget.images:
                    break
                try:
                    out += [p for p in image_parts(n, z.read(n), o) if p.kind == "image"]
                except DocError:
                    pass
    return out


def convert(name: str, data: bytes, o: Opts, depth: int = 0) -> list[Part]:
    """Un file -> parti di testo e immagini."""
    kind = detect(name, data)
    size = human(len(data))
    if kind == "image":
        return image_parts(name, data, o)
    if kind == "pdf":
        return pdf_parts(name, data, o)
    if kind in CONTAINERS and kind not in MESSAGES:
        return container_parts(name, data, kind, o, depth)
    head = f"{name}: "
    try:
        if kind in ("xlsx", "xls", "ods"):
            opener = {"xlsx": xlsx_sheets, "xls": xls_sheets, "ods": ods_sheets}[kind]
            sheets, close = opener(data)
            try:
                head, body = sheets_output(
                    head + {"xlsx": "foglio di calcolo Excel", "xls": "foglio di calcolo Excel (.xls)",
                            "ods": "foglio di calcolo OpenDocument"}[kind] + f", {size}", sheets, o)
            finally:
                close()
            text = body
        elif kind == "pptx":
            slides = pptx_slides(data)
            text = "\n".join(slides)
            head, body = paged_output(head + f"presentazione PowerPoint, {size}", slides, kind, o)
        else:
            if o.rows:
                raise DocError("rows vale solo per i fogli di calcolo (xlsx, xls, ods)")
            if kind == "docx":
                desc, text = "documento Word", docx_text(data)
            elif kind in ("odt", "odp"):
                desc, text = ("documento" if kind == "odt" else "presentazione") + " OpenDocument", \
                    odf_text(data, kind)
            elif kind == "doc":
                desc, text = "documento Word (vecchio formato .doc)", doc_text(data)
            elif kind == "ppt":
                desc, text = "presentazione (vecchio formato .ppt)", ppt_text(data)
            elif kind == "rtf":
                desc, text = "documento RTF", rtf_text(data)
            elif kind == "eml":
                desc, text = "messaggio email", eml_text(data)
            elif kind == "msg":
                desc, text = "messaggio Outlook (.msg)", msg_text(data)
            elif kind == "text":
                text = decode_text(data)
                if ext_of(name) in ("html", "htm") or re.match(r"\s*<(!doctype html|html)", text[:200], re.I):
                    text = html_to_text(text)
                desc = "testo"
            else:
                raise DocError("formato non riconosciuto: non so estrarne il contenuto")
            head, body = paginated(head + f"{desc}, {size}", text, kind, o)
    except DocError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DocError(f"{name}: lettura non riuscita ({type(e).__name__}: {e})") from None
    out = [Part("text", text=head + "\n\n" + body)]
    if kind in ("docx", "xlsx", "pptx", "odt", "ods", "odp") and len(text) < 200 and not o.text_only:
        imgs = _media_images(data, o)
        if imgs:
            out[0].text += f"\n[poco testo: incluse {len(imgs)} immagini contenute nel documento]"
            out += imgs
    if kind in MESSAGES and "\nAllegati: " in text:
        out[0].text += "\n[per leggere un allegato del messaggio: inner_path=[..., 'nome allegato']]"
    return out


PAGE_CHARS = int(os.environ.get("PAGE_CHARS", "3000"))   # pagina "virtuale" senza impaginazione
UNIT = {"odp": ("diapositiva", "diapositive"), "ppt": ("diapositiva", "diapositive"),
        "pptx": ("diapositiva", "diapositive")}


def _chunk(text: str) -> list[str]:
    """Pezzi di circa PAGE_CHARS caratteri, tagliati tra un paragrafo e l'altro."""
    pages, cur, size = [], [], 0
    for line in text.strip().split("\n"):
        while len(line) > PAGE_CHARS:
            if cur:
                pages.append("\n".join(cur).strip()); cur, size = [], 0
            cut = line.rfind(" ", 0, PAGE_CHARS)
            cut = cut if cut > PAGE_CHARS // 2 else PAGE_CHARS
            pages.append(line[:cut]); line = line[cut:].lstrip()
        if size + len(line) > PAGE_CHARS and cur:
            pages.append("\n".join(cur).strip()); cur, size = [], 0
        cur.append(line); size += len(line) + 1
    if cur or not pages:
        pages.append("\n".join(cur).strip())
    return pages


def split_pages(text: str) -> tuple[list[str], bool]:
    """Pagine del testo: quelle salvate nel file (segni \f) se ci sono e sono di dimensioni
    plausibili, altrimenti pezzi di circa PAGE_CHARS caratteri (che ripartono comunque dalle
    interruzioni di pagina). Il secondo valore dice se le pagine vengono dal file."""
    text = re.sub(r"\f(?:\s*\f)+", PAGE, text.replace("\r\n", "\n"))
    if PAGE not in text:
        return _chunk(text), False
    pieces = [p.strip() for p in text.split(PAGE)]
    if pieces and not pieces[0]:
        pieces.pop(0)
    if pieces and max(len(p) for p in pieces) <= 4 * PAGE_CHARS:
        return pieces, True
    # solo qualche interruzione manuale e "pagine" enormi: meglio pezzi regolari
    return [c for p in pieces for c in _chunk(p)] or [""], False


def paged_output(head: str, pages: list[str], kind: str, o: Opts, note: str = "") -> tuple[str, str]:
    """Pagine (o diapositive) scelte con pages; si ferma sempre alla fine di una pagina e
    dice da quale ripartire."""
    n = len(pages)
    one, many = UNIT.get(kind, ("pagina", "pagine"))
    sel = parse_pages(o.pages, n)
    if n > 1 or kind in UNIT:
        head += f", {n} {one if n == 1 else many}{note}"
        if len(sel) != n:
            head += f"; richieste: {o.pages}"
    chunks = []
    for idx, i in enumerate(sel):
        chunk = (f"--- {one} {i + 1} ---\n" if n > 1 else "") + (pages[i] or "(vuota)")
        if len(chunk) <= o.budget.chars:
            o.budget.chars -= len(chunk)
            chunks.append(chunk)
            continue
        o.budget.truncated = True
        if idx == 0:                       # una pagina sola più lunga del limite (raro)
            after = fmt_ranges([x + 1 for x in sel[1:]], n)
            chunks.append(o.budget.take(chunk, f"; {one} {i + 1} incompleta"
                                               + (f", poi pages='{after}'" if after else "")))
        else:
            chunks.append(stop_note(f"limite di {MAX_DOC_CHARS} caratteri raggiunto",
                                    f"pages='{fmt_ranges([x + 1 for x in sel[idx:]], n)}'"))
        break
    body = "\n\n".join(chunks).strip() if any(p.strip() for p in pages) else "(nessun testo)"
    return head, body


def paginated(head: str, text: str, kind: str, o: Opts) -> tuple[str, str]:
    pages, real = split_pages(text)
    note = ""
    if len(pages) > 1 and kind not in UNIT:
        note = (" (impaginazione salvata nel file: può differire un po' da come la vedi ora)" if real
                else f" (il file non contiene un'impaginazione utilizzabile: pagine di circa "
                     f"{PAGE_CHARS} caratteri)")
    return paged_output(head, pages, kind, o, note)


def container_parts(name: str, data: bytes, kind: str, o: Opts, depth: int) -> list[Part]:
    entries = list_entries(name, data, kind, o)
    files = [e for e in entries if not e.is_dir and not _skip(e.name)]
    if kind == "compressed":                  # .gz di un file solo: si apre direttamente
        inner = read_entry(name, data, kind, files[0].name, o)
        return convert(files[0].name, inner, o, depth + 1)
    total = sum(e.size or 0 for e in files)
    lines = [f"{name}: archivio {kind if kind != 'bsdtar' else ext_of(name) or ''}, {len(files)} file, "
             f"{human(total)} decompressi"]
    for e in files[:500]:
        lines.append(f"  {e.name}  ({human(e.size)})")
    if len(files) > 500:
        lines.append(f"  ... altri {len(files) - 500} file")
    if not o.all_files or depth > 0:
        lines.append("\nPer leggere un file: inner_path=['<nome come sopra>'] (per archivi dentro "
                     "archivi aggiungi un elemento per livello). Per leggerli tutti: all_files=true.")
        return [Part("text", text="\n".join(lines))]
    out = [Part("text", text="\n".join(lines))]
    for e in files:
        if o.budget.chars <= 0 and o.budget.images <= 0:
            out.append(Part("text", text=f"[spazio esaurito: {e.name} e i successivi non letti, "
                                         "usa inner_path per leggerli uno per volta]"))
            break
        try:
            parts = convert(e.name, read_entry(name, data, kind, e.name, o), o, depth + 1)
        except DocError as err:
            parts = [Part("text", text=f"{e.name}: {err}")]
        out.append(Part("text", text=f"\n===== {e.name} ====="))
        out += parts
    return out


def open_path(name: str, data: bytes, inner_path: list[str], o: Opts) -> tuple[str, bytes]:
    """Scende dentro archivi (ed email .eml) seguendo inner_path."""
    for step in inner_path:
        step = (step or "").strip()
        if not step:
            continue
        kind = detect(name, data)
        if kind not in CONTAINERS:
            raise DocError(f"{name} non è un archivio: non posso aprire '{step}' al suo interno")
        if kind == "compressed":
            entries = list_entries(name, data, kind, o)
            name, data = entries[0].name, read_entry(name, data, kind, entries[0].name, o)
            kind = detect(name, data)
            if kind not in CONTAINERS:
                raise DocError(f"{name} non è un archivio: non posso aprire '{step}' al suo interno")
        data = read_entry(name, data, kind, step, o)
        name = step.rstrip("/").rsplit("/", 1)[-1]
    return name, data


def read_document(name: str, data: bytes, inner_path: list[str] | None = None,
                  pages: str | None = None, as_images: bool = False, all_files: bool = False,
                  password: str | None = None, max_images: int | None = None,
                  rows: str | None = None) -> list[Part]:
    o = Opts(pages=pages, as_images=as_images, all_files=all_files, password=password,
             rows=rows, text_only=max_images == 0)
    if max_images is not None:
        o.budget.images = max_images
    name, data = open_path(name, data, inner_path or [], o)
    parts = convert(name, data, o)
    if o.budget.skipped_images and max_images == 0:
        parts.append(Part("text", text=f"[{o.budget.skipped_images} pagine o immagini senza testo: "
                                       "per vederle richiama senza text_only]"))
    elif o.budget.skipped_images:
        parts.append(Part("text", text=f"[{o.budget.skipped_images} immagini non incluse (massimo "
                                       f"{MAX_DOC_IMAGES} per risposta)]"))
    return parts
