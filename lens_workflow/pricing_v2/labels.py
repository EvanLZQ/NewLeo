"""Human-readable labels for a CompleteSet.lens_selection (cart, order
pages, admin, e-mails). The cart serializer used to show the labels of the
legacy step rows in these same keys, so the storefront needs no change."""
from . import config as C
from lens_workflow.display import display_index


def _addon_rows(sel, snapshot, cfg):
    """[(label, kind)] of the chosen add-ons: the snapshot's names when given
    (a paid order keeps what was bought), else the live catalog (safe fallback
    to the code for a retired row)."""
    if snapshot is not None and snapshot.get("addon_coatings") is not None:
        return [(a["label"], a.get("kind", "coating")) for a in snapshot["addon_coatings"]]
    codes = [c for c in (sel.get("addon_coatings") or []) if isinstance(c, str)]
    if not codes:
        return []
    from lens_workflow.models import LensCoating
    rows = {r.code: r for r in LensCoating.objects.filter(code__in=codes)}
    return [(rows[c].v2_label, rows[c].kind) if c in rows else (c, "coating") for c in dict.fromkeys(codes)]


def selection_labels(sel, cfg=None, snapshot=None):
    cfg = cfg or C.get_config()
    cats = {c["code"]: c for c in cfg["categories"]}
    cat = cats.get(sel.get("category"), {})
    out = {
        "lens_type": cat.get("label", sel.get("category")),
        "is_prescription_required": bool(cat.get("rx_required", True)),
        "function_path": None, "tint_type": None, "color_option": None,
        "index_option": None, "reader_strength": None, "coatings": [], "accessories": [],
    }
    bits = [out["lens_type"]]
    if sel.get("category") == "NON_RX" and sel.get("non_rx_sunglasses") is True:
        out["function_path"] = "Sun Lenses (Included)"
        bits.append(out["function_path"])
        out["summary"] = " / ".join(str(b) for b in bits if b)
        return out
    if sel.get("category") == "NON_RX" and sel.get("non_rx_clipon") is True:
        lens_type_code = sel.get("lens_type") or "CLEAR"
        out["function_path"] = cfg["lens_type_labels"].get(lens_type_code, lens_type_code)
        bits.append(out["function_path"])
        snap = snapshot if isinstance(snapshot, dict) else {}
        line = sel.get("line") or snap.get("line")
        idx = sel.get("index") or snap.get("index")
        if line:
            from lens_workflow.models import LensLine
            ln = LensLine.objects.filter(code=line).first()
            name = ln.display_name if ln else line
            out["index_option"] = f"{name} · Index {display_index(idx)}" if idx else name
            bits.append(out["index_option"])
        out["summary"] = " / ".join(str(b) for b in bits if b)
        return out
    if sel.get("category") == "READERS":
        out["reader_strength"] = f"+{sel.get('power')}"
        coat = next((c["label"] for c in cfg["reader_coatings"] if c["code"] == sel.get("coating")),
                    sel.get("coating"))
        out["function_path"] = coat
        bits += [out["reader_strength"], coat]
        if sel.get("line"):
            from lens_workflow.models import LensLine
            ln = LensLine.objects.filter(code=sel["line"]).first()
            out["index_option"] = ln.display_name if ln else sel["line"]
            bits.append(out["index_option"])
    else:
        out["function_path"] = cfg["lens_type_labels"].get(sel.get("lens_type"), sel.get("lens_type"))
        bits.append(out["function_path"])
        if sel.get("tint"):
            out["tint_type"] = cfg["tint_labels"].get(sel["tint"], sel["tint"])
            bits.append(out["tint_type"])
        if sel.get("color"):
            color = cfg["color_labels"].get(sel["color"], sel["color"])
            if sel.get("depth"):
                color = f"{sel['depth']}% {color}"
            out["color_option"] = color
            bits.append(color)
        if sel.get("coating") == "BLUE":
            out["coatings"] = [cfg["coating_labels"]["BLUE"]]
            bits.append(out["coatings"][0])
        line = sel.get("line")
        if line:
            from lens_workflow.models import LensLine
            ln = LensLine.objects.filter(code=line).first()
            out["index_option"] = f"{ln.display_name if ln else line} · Index {display_index(sel.get('index'))}"
            bits.append(out["index_option"])
    for label, kind in _addon_rows(sel, snapshot, cfg):
        (out["accessories"] if kind == "accessory" else out["coatings"]).append(label)
        bits.append(label)
    out["summary"] = " / ".join(str(b) for b in bits if b)
    return out
