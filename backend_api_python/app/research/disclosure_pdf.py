"""Optional, local Adobe glyph maps for issuer PDFs without a Unicode map."""

from functools import lru_cache
from pathlib import Path


_TABLES = {
    "GB1": Path("/usr/share/poppler/cidToUnicode/Adobe-GB1"),
    "CNS1": Path("/usr/share/poppler/cidToUnicode/Adobe-CNS1"),
}


@lru_cache(maxsize=2)
def _unicode_map(ordering):
    # Identity-H uses two-byte character IDs, not Unicode code points. Only
    # trusted, locally installed tables can supply a missing ToUnicode map.
    try:
        table = _TABLES[ordering].read_text(encoding="ascii").splitlines()
        if not table or len(table) > 65536:
            return None
        entries = [
            f"<{cid:04x}> <{chr(int(code, 16)).encode('utf-16be').hex()}>"
            for cid, code in enumerate(table) if code != "0000"
        ]
    except (OSError, ValueError, OverflowError):
        return None
    if not entries:
        return None
    lines = ["begincmap", "1 begincodespacerange", "<0000> <ffff>", "endcodespacerange"]
    for index in range(0, len(entries), 100):
        group = entries[index:index + 100]
        lines.extend([f"{len(group)} beginbfchar", *group, "endbfchar"])
    return ("\n".join(lines) + "\nendcmap\n").encode("ascii")


def prepare_page(page):
    """Stop before an unmappable page. Never overwrite issuer-provided maps."""
    from pypdf.generic import DecodedStreamObject, NameObject

    if not isinstance(page, dict) or "/Resources" not in page:
        return True
    resources = page["/Resources"]
    if "/Font" not in resources:
        return True
    fixed = 0
    for ref in resources["/Font"].values():
        font = ref.get_object()
        if font.get("/Encoding") != "/Identity-H" or "/ToUnicode" in font or not font.get("/DescendantFonts"):
            continue
        descendant = font["/DescendantFonts"][0].get_object()
        if "/CIDSystemInfo" not in descendant:
            continue
        info = descendant["/CIDSystemInfo"]
        ordering = str(info.get("/Ordering"))
        if info.get("/Registry") != "Adobe" or ordering not in _TABLES:
            continue
        cmap = _unicode_map(ordering)
        if not cmap or fixed >= 4:
            return False
        stream = DecodedStreamObject()
        stream.set_data(cmap)
        font[NameObject("/ToUnicode")] = stream
        fixed += 1
    return True
