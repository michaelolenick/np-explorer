import gzip

from fastapi.testclient import TestClient

from app.main import app


def test_sitemaps_are_served_from_furp_org_with_no_blob_address(monkeypatch, tmp_path):
    monkeypatch.setenv("SITEMAP_DIR", str(tmp_path))
    (tmp_path / "sitemap.xml").write_text('<sitemapindex><sitemap><loc>https://furp.org/sitemaps/org-00001.xml.gz</loc></sitemap></sitemapindex>')
    (tmp_path / "org-00001.xml.gz").write_bytes(gzip.compress(b"<urlset/>"))
    c = TestClient(app, follow_redirects=False)
    r = c.get("/sitemap.xml")
    assert r.status_code == 200 and "blob.core.windows.net" not in r.text and "furp.org" in r.text
    r = c.get("/sitemaps/org-00001.xml.gz")
    assert r.status_code == 200 and r.headers["content-type"] == "application/gzip" and "location" not in r.headers
    assert c.get("/sitemaps/..%2Fsecret.xml").status_code == 404 and c.get("/sitemaps/nothere.xml.gz").status_code == 404
    assert c.get("/sitemaps/_state/state.json").status_code == 404
