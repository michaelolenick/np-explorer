"""FURP is Courier everywhere (owner standing rule, 2026-12-22). Any other font on any page, template, stylesheet, script,
HTML email or share image fails the build. Fix the font; do not add an exception."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STACK = "couriernew,courier,monospace"
# the favicon maker draws the logo mark as an image; it is not page text
SKIP = ("tests/", "docs/", "scripts/make_favicon.py")


def _family(value: str) -> str:
    return re.sub(r"[\s'\"]", "", value.replace("!important", "")).lower()


def bad_fonts(text: str, css: bool) -> list[str]:
    text = text.replace("\\", "")
    end = r"[^;{}<>]" if css else r"[^;{}<>\"\n]"
    bad = []
    for m in re.finditer(rf"(?<![\w-])(--[\w-]*(?:font|mono|sans|serif)[\w-]*|font-family)\s*:\s*({end}*)", text):
        if _family(m.group(2)) not in (STACK, "inherit"):
            bad.append(m.group(0))
    for m in re.finditer(rf"(?<![\w-])font\s*:\s*((?:inherit|italic|bold|normal|small-caps|[1-9]00|\d[\d.]*(?:px|em|rem|pt|%))\b{end}*)", text):
        value = m.group(1).strip()
        size = re.search(r"\d[\d.]*(?:px|em|rem|pt|%)(?:\s*/\s*[\d.]+(?:px|em|rem|%)?)?\s+(.*)", value)
        if value != "inherit" and not (size and _family(size.group(1)) == STACK):
            bad.append(m.group(0))
    bad += re.findall(r"@font-face|fonts\.(?:googleapis|gstatic)\.com|font-family\s*=\s*[\"'](?!Courier)[^\"']*|fontFamily|\.font\s*=[^=].*", text)
    return bad


def test_every_font_is_courier():
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    found = []
    for name in files:
        if name.startswith(SKIP) or not name.endswith((".css", ".html", ".py", ".js", ".svg", ".sh")):
            continue
        path = ROOT / name
        if path.is_file():
            found += [f"{name}: {b}" for b in bad_fonts(path.read_text(errors="replace"), name.endswith(".css"))]
    assert not found, "FURP is Courier everywhere:\n" + "\n".join(found[:40])


def test_form_fields_and_code_blocks_are_told_to_use_courier():
    css = (ROOT / "static" / "style.css").read_text()
    assert 'button, input, select, textarea, pre, code, kbd, samp, tt {\n  font-family: "Courier New", Courier, monospace;' in css


def test_the_check_catches_other_fonts():
    assert bad_fonts("a { font-family: Arial, sans-serif; }", True)
    assert bad_fonts("a { font: bold 13px var(--x); }", True)
    assert bad_fonts('<p style="font: 14px/1.5 monospace">', False)
    assert not bad_fonts('a { font: inherit; font-family: "Courier New", Courier, monospace; }', True)
