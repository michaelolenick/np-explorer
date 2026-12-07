"""SEC Exhibit 21 reader: names and places from table and plain-text exhibits (no network)."""
from loader import ex21


def test_table_exhibit():
    html = (b"<html><body><table><tr><td>Name of Subsidiary</td><td>Jurisdiction of Organization</td></tr>"
            b"<tr><td>Acme Widgets, Inc.</td><td>Delaware</td></tr><tr><td>Acme Europe GmbH</td><td>Germany</td></tr>"
            b"<tr><td>Acme UK Limited</td><td>England and Wales</td></tr><tr><td>Acme UK Limited</td><td>England and Wales</td></tr>"
            b"<tr><td>Subsidiaries of the Registrant</td></tr></table></body></html>")
    got = ex21.parse(html)
    assert [n for n, _ in got] == ["Acme Widgets, Inc.", "Acme Europe GmbH", "Acme UK Limited"]
    assert dict(got)["Acme Europe GmbH"] == "Germany"


def test_plain_text_exhibit():
    text = b"<html><body><pre>Subsidiaries of Example Corp\n\nExample Holdings LLC        Delaware\nExample Canada Ltd.        Ontario\nexhibit 21.1\n</pre></body></html>"
    got = ex21.parse(text)
    assert ("Example Holdings LLC", "Delaware") in got and ("Example Canada Ltd.", "Ontario") in got
    assert all(not n.lower().startswith("exhibit") for n, _ in got)


def test_clean():
    assert ex21.clean("  Foo\xa0Bar, ") == "Foo Bar"
