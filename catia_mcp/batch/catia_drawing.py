"""Fixed CATIA Drafting jobs. Only new, isolated drawings are saved."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import math
from pathlib import Path

from catia_mcp.tools.drawing import add_model_view, new_drawing
from catia_mcp.tools.export import export_document

from . import file_sha256
from .catia import DRAWING_FILES

# First-angle projection: left view on the right, top view below the front.
# Each tuple gives the model-space horizontal and vertical basis vectors.
VIEWS = (
    ("Front", "主视图", (1, 0, 0, 0, 0, 1)),
    ("Left", "左视图", (0, -1, 0, 0, 0, 1)),
    ("Top", "俯视图", (1, 0, 0, 0, 1, 0)),
    ("Isometric", "轴测图", (1, 1, 0, -1, 1, 2)),
)
PAPER = {"A0": 2, "A1": 3, "A2": 4, "A3": 5, "A4": 6}

# CATIA's Size takes a ByRef SAFEARRAY. Late-bound pywin32 otherwise returns
# the unchanged input array. Pass only the COM view, never interpolated code.
SIZE_SCRIPT = """
Function ViewBounds(view)
    Dim box(3)
    view.Size box
    ViewBounds = box
End Function
"""


def _box(app, view):
    box = tuple(map(float, app.SystemService.Evaluate(SIZE_SCRIPT, 1, "ViewBounds", (view,))))
    left, right, bottom, top = box
    if (not all(math.isfinite(x) for x in box) or right < left or top < bottom
            or max(right - left, top - bottom) < 1e-6):
        raise ValueError("CATIA returned an empty or invalid projection")
    return box


def _layout(width, height, boxes):
    """Return a common drawing scale and four centers in paper millimetres."""
    cell_w, cell_h = (width - 20) / 2, (height - 40) / 2
    w = max(b[1] - b[0] for b in boxes)
    h = max(b[3] - b[2] for b in boxes)
    limit = min((cell_w - 14) / max(w, 1e-6), (cell_h - 21) / max(h, 1e-6))
    choices = [n * 10.0 ** p for p in range(-4, 3) for n in (1, 1.25, 1.5, 2, 2.5, 4, 5, 8)]
    if limit < choices[0]:
        raise ValueError("Projection exceeds supported scales; select a larger sheet or a single body")
    scale = max(n for n in choices if n <= limit)
    centers = [(10 + (i % 2 + .5) * cell_w, 34 + (1.5 - i // 2) * cell_h) for i in range(4)]
    return scale, centers


def _label(view, text, x, y, size):
    label = view.Texts.Add(text, float(x), float(y))
    label.AnchorPosition = 5
    label.SetFontName(0, 0, "Microsoft YaHei (TrueType)")
    label.SetFontSize(0, 0, float(size))


def _frame(sheet, centers, title, paper, scale):
    w, h = sheet.GetPaperWidth(), sheet.GetPaperHeight()
    main = sheet.Views.Item(1)
    main.Activate()
    main.FrameVisualization = False
    pen = main.Factory2D
    for segment in ((8, 8, w-8, 8), (w-8, 8, w-8, h-8), (w-8, h-8, 8, h-8),
                    (8, h-8, 8, 8), (8, 28, w-8, 28), (w-115, 8, w-115, 28),
                    (w-66, 8, w-66, 28), (w-27, 8, w-27, 28)):
        pen.CreateLine(*map(float, segment))
    for (_, label, _), (x, y) in zip(VIEWS, centers):
        _label(main, label, x, y - (h - 40) / 4 + 1, 3.5)
    _label(main, title, (w - 107) / 2, 18, min(5., (w - 130) / (1.5 * max(1, len(title)))))
    _label(main, "第一角法", w - 90.5, 18, 3.5)
    ratio = f"{scale:g}:1" if scale >= 1 else f"1:{1/scale:.8g}"
    _label(main, ratio, w - 46.5, 18, 3.5)
    _label(main, paper, w - 17.5, 18, 3.5)
    main.SaveEdition()


def _build_views(app, sheet, model, arguments, title):
    paper = arguments["paper_size"]
    sheet.PaperSize = PAPER[paper]
    sheet.Orientation = 1  # landscape
    sheet.ProjectionMethod = 0
    sheet.Scale2 = 1.
    if sheet.Views.Count != 2:
        raise RuntimeError("Expected a new drawing with main and background views only")
    views, boxes = [], []
    for name, _, basis in VIEWS:
        print("CATIA_PROJECT", name, flush=True)
        view = add_model_view(
            sheet, model, name, basis, projection="isometric" if name == "Isometric" else "front"
        )
        if not view.IsGenerative():
            raise RuntimeError(f"CATIA failed to project {name}")
        view.Isolate()
        if view.IsGenerative() or view.GeometricElements.Count < 2:
            raise RuntimeError(f"Empty or linked view {name}; check body visibility and geometry")
        # Remove only the automatic captions in our newly generated views.
        for i in range(view.Texts.Count, 0, -1):
            view.Texts.Remove(i)
        view.FrameVisualization = False
        view.Scale2 = 1.
        views.append(view)
        boxes.append(_box(app, view))
    scale, centers = _layout(sheet.GetPaperWidth(), sheet.GetPaperHeight(), boxes)
    for view, (x, y) in zip(views, centers):
        view.Scale2 = scale
        left, right, bottom, top = _box(app, view)
        # A view's local origin may be far outside the projected solid.
        view.xAxisData += x - (left + right) / 2
        view.yAxisData += y - (bottom + top) / 2
    _frame(sheet, centers, title, paper, scale)
    sheet.Update()
    return scale, centers, [v.GeometricElements.Count for v in views]


def _verify_drawing(app, drawing, paper, scale, centers, counts):
    sheet = drawing.Sheets.Item(1)
    views = sheet.Views
    if (drawing.Sheets.Count != 1 or sheet.PaperSize != PAPER[paper] or sheet.Orientation != 1
            or views.Count != 6 or views.Item(1).Texts.Count != 8):
        raise RuntimeError("Saved drawing sheet, captions or view count changed")
    w, h = sheet.GetPaperWidth(), sheet.GetPaperHeight()
    for i, ((x, y), count) in enumerate(zip(centers, counts), 3):
        view = views.Item(i)
        if (view.IsGenerative() or view.GeometricElements.Count != count
                or not math.isclose(view.Scale2, scale, rel_tol=1e-6)):
            raise RuntimeError("Reopened drawing links, geometry or scale changed")
        left, right, bottom, top = _box(app, view)
        if (abs((left + right) / 2 - x) > .1 or abs((bottom + top) / 2 - y) > .1
                or right - left > (w - 20) / 2 - 13 or top - bottom > (h - 40) / 2 - 20):
            raise RuntimeError(f"Saved {view.Name} exceeds its intended paper area")
    return [w, h]


@contextmanager
def _private_document(documents, path, *, create=False):
    """Prove ownership before writing to or closing any CATIA document."""
    from .catia_worker import describe, document_identity, open_documents, same_path
    before = [document_identity(d) for d in open_documents(documents)]
    doc = new_drawing(documents) if create else documents.Open(str(path))
    identity = document_identity(doc)
    after = [document_identity(d) for d in open_documents(documents)]
    if (identity in before or identity not in after or len(after) != len(before) + 1
            or any(i not in after for i in before)
            or (not create and not same_path(describe(doc)["full_name"], path))):
        raise RuntimeError("CATIA did not confirm one new private document; left it untouched")
    try:
        yield doc
    finally:
        state = describe(doc)
        if state["saved"] is True and same_path(state["full_name"], path):
            doc.Close()
        else:
            print("CATIA retained an unsaved or renamed document; manual review needed", flush=True)


def _create(app, source, output, args):
    from .catia_worker import same_path
    model = source
    index = args["body_index"]
    if index is not None:
        bodies = source.Part.Bodies
        if index > bodies.Count:
            raise ValueError(f"body_index exceeds the {bodies.Count} bodies in this CATPart")
        model = bodies.Item(index)
    title = args["title"].strip() or (model.Name if index else Path(args["catia_path"]).stem)[:40]
    with _private_document(app.Documents, output, create=True) as drawing:
        if drawing.Sheets.Count != 1:
            raise RuntimeError("Expected one sheet in a new CATDrawing")
        sheet = drawing.Sheets.ActiveSheet
        scale, centers, counts = _build_views(app, sheet, model, args, title)
        if output.exists():
            raise FileExistsError("Private drawing destination already exists")
        drawing.SaveAs(str(output))
        if not drawing.Saved or not same_path(drawing.FullName, output) or not output.is_file():
            raise RuntimeError("CATIA could not confirm the private drawing SaveAs")
    with _private_document(app.Documents, output) as reopened:
        size = _verify_drawing(app, reopened, args["paper_size"], scale, centers, counts)
    return {"drawing_file": str(output), "drawing_sha256": file_sha256(output),
            "sheet_count": 1, "paper_size": args["paper_size"], "paper_mm": size,
            "title": args["title"], "display_title": title, "scale": scale,
            "body_index": index, "body_name": model.Name if index else None,
            "view_count": len(counts), "geometry_counts": counts, "projection": "first_angle",
            "isolated": True, "reopened": True, "manufacturing_dimensions_added": False}


def _pdf_page(pdf, names, index):
    """CATIA can emit one multipage PDF or one named PDF per sheet."""
    files = list(pdf.parent.glob(pdf.stem + "*.pdf"))
    if files == [pdf]:
        return pdf, index, len(names)
    # V5 replaces dots in default names such as Sheet.1 with underscores.
    wanted = [(pdf.stem + "_" + name.replace(".", "_").replace(" ", "_") + ".pdf").casefold()
              for name in names]
    found = {path.name.casefold(): path for path in files}
    if len(files) != len(names) or len(set(wanted)) != len(names) or set(found) != set(wanted):
        raise RuntimeError("CATIA PDF filenames do not uniquely identify every requested sheet")
    return found[wanted[index - 1]], 1, 1


def _export_pdf(source, pdf, index):
    sheets = source.Sheets
    if index > sheets.Count:
        raise ValueError(f"sheet_index exceeds the {sheets.Count} sheets in this CATDrawing")
    names = [sheets.Item(i).Name for i in range(1, sheets.Count + 1)]
    sheet = sheets.Item(index)
    size = [sheet.GetPaperWidth(), sheet.GetPaperHeight()]
    export_document(source, str(pdf), "pdf")
    return names, size


def run_drawing_job(app, action, args, directory):
    from .catia_worker import describe, document_identity, find_open_document, open_documents
    create = action == "catia_create_drawing"
    source_path = Path(args["catia_path"])
    snapshot, output = (directory / name for name in DRAWING_FILES[action])
    pdf = directory / "print.pdf"
    if output.exists() or any(directory.glob("print*.pdf")) or not snapshot.is_file():
        raise ValueError("A fresh job directory and a staged CATIA file are required")
    digest = file_sha256(snapshot)
    if file_sha256(source_path) != digest:
        raise ValueError("Source changed after snapshot")
    documents = app.Documents
    existing = open_documents(documents)
    identities = [document_identity(d) for d in existing]
    before = [describe(d) for d in existing]
    previous = app.ActiveDocument if existing else None
    source = find_open_document(existing, source_path)
    if source is not None and describe(source)["saved"] is not True:
        raise ValueError("Source is open with unsaved changes; no drawing was created or exported")
    if source is None:
        for item in before:
            path = Path(item["full_name"])
            if (path.is_absolute() and path.suffix.lower() == source_path.suffix.lower()
                    and path.is_file() and file_sha256(path) == digest):
                raise ValueError("A byte-identical file is open under another name; use its open path")
    context = nullcontext(source) if source is not None else _private_document(documents, snapshot)
    try:
        with context as native:
            if create:
                result = _create(app, native, output, args)
            else:
                names, size = _export_pdf(native, pdf, args["sheet_index"])
    finally:
        if previous is not None and document_identity(app.ActiveDocument) != document_identity(previous):
            previous.Activate()
    current = [document_identity(d) for d in open_documents(documents)]
    if (len(identities) != len(current) or any(i not in current for i in identities)
            or [describe(d) for d in existing] != before or file_sha256(source_path) != digest
            or file_sha256(snapshot) != digest):
        raise RuntimeError("CATIA session or source changed; refusing drawing job result")
    if not create:
        from .drawing_tif import render_tif
        index = args["sheet_index"]
        selected, page, pages = _pdf_page(pdf, names, index)
        result = render_tif(selected, output, dpi=args["dpi"], sheet_index=page, sheet_count=pages)
        if any(abs(result[k] * 25.4 / args["dpi"] - mm) > .5
               for k, mm in zip(("width_px", "height_px"), size)):
            raise RuntimeError("TIFF dimensions differ from the requested CATIA paper size")
        result.update(sheet_index=index, sheet_count=len(names), sheet_name=names[index-1], paper_mm=size)
    result.update(backend="CATIA COM Automation", source_path=str(source_path), source_sha256=digest,
                  source_geometry_modified=False, preexisting_documents_preserved=True,
                  document_mode="reused_saved_document" if source is not None else "private_snapshot")
    return result
