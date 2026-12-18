"""Every loader that downloads goes through loader/fetch.py (polite fetch + raw archive). A loader below may call the network
directly only for the stated reason; anything new must use fetch.download / fetch.get / fetch.post."""
import re
from pathlib import Path

LOADER = Path(__file__).resolve().parent.parent / "loader"
DIRECT = re.compile(r"urllib\.request\.urlopen|urlretrieve|requests\.(get|post|head|request)\(|httpx\.(get|post|Client|stream)\(|\"curl\"|'curl'|\bwget\b")
ALLOWED = {
    "fetch.py": "the helper itself",
    "rawarchive.py": "the archive (Azure SDK)",
    "fsis_recalls.py": "FSIS agreement: ONE request a night, fixed User-Agent, no retries (2026-11-02)",
    "uk_officers.py": "Companies House API: own 575 req/5 min limiter and advisory lock 778102",
    "business_registry.py": "page-time lookup() with a 5-6 s budget; the batch crawl uses fetch",
    "indexnow.py": "pings search engines (outbound notification, not a data source)",
    "sitemap.py": "checks our own site and writes our own blob",
    "sec.py": "shared SEC httpx client kept for loader.sellers; fetch() in it uses loader.fetch",
    "alt_names.py": "AI call", "categorize.py": "AI call", "credit_run.py": "AI call", "formd_order.py": "AI call",
    "ip_firms.py": "AI call", "ntee.py": "AI calls (its data download uses fetch)", "xlink_llm.py": "AI call",
}


def test_no_loader_bypasses_fetch():
    bad = []
    for p in sorted(LOADER.glob("*.py")):
        if p.name in ALLOWED:
            continue
        for n, line in enumerate(p.read_text().splitlines(), 1):
            if DIRECT.search(line) and not line.lstrip().startswith("#"):
                bad.append(f"{p.name}:{n}: {line.strip()[:100]}")
    assert not bad, "direct network call outside loader/fetch.py:\n" + "\n".join(bad)


def test_ntee_taxonomy_download_uses_fetch():
    assert "fetch.download(url, dest, source=\"ntee\"" in (LOADER / "ntee.py").read_text()


def test_no_loader_hardcodes_an_email_in_a_user_agent():
    bad = []
    for p in sorted(LOADER.glob("*.py")):
        for n, line in enumerate(p.read_text().splitlines(), 1):
            if re.search(r"User-Agent.*[\w.]+@[\w.]+\.\w+", line) or re.search(r"\bUA\s*=\s*.*[\w.]+@[\w.]+\.\w+", line):
                bad.append(f"{p.name}:{n}")
    # fsis_recalls and business_registry keep the agreed / lookup UA (FSIS agreement)
    assert not [b for b in bad if not b.startswith(("fsis_recalls.py", "business_registry.py", "uk_officers.py"))], bad
