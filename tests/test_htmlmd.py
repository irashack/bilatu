from bilatu.htmlmd import html_markdown


def test_main_and_noise():
    html = """<body>outside <article><nav>navigation</nav><div class="news_COOKIE-bar">cookies</div>
    <h2>First &amp; last</h2><section id="related-links">links</section><footer>footer</footer>
    <p><strong>Read</strong> <a href="/more">more</a><br><em>now</em></article></body>"""
    assert html_markdown(html) == "## First & last\n\n**Read** [more](/more)\n*now*"


def test_forum_table_and_lists():
    html = """<article class="post"><p>Question</article><article class="comment">
    <p>Answer<table><tr><th>A<th>B<tr><td>X | Y<td> Z </table>
    <ul><li>outer<ol><li>inner</ol><li>last</ul></article>"""
    text = html_markdown(html)
    assert "Question\n\nAnswer" in text
    assert "| A | B |\n| --- | --- |\n| X \\| Y | Z |" in text
    assert "- outer\n  1. inner\n- last" in text


def test_verbatim():
    code = "  first  \n\n\n    second & third\n"
    assert html_markdown('<pre><code class="language-python">' + code + "</code></pre>") == (
        "```python\n" + code + "```")


def test_largest_article_wins_over_related_card():
    from bilatu.htmlmd import html_markdown
    card = '<article><a href="/r1">Other recipe</a> <a href="/r2">Another</a></article>'
    body = "<article><h1>Cookies</h1>" + "<p>Cream the butter and sugar until fluffy. </p>" * 30 + "</article>"
    md = html_markdown(f"<html><body>{card}<main>{body}</main></body></html>")
    assert "Cream the butter" in md and "Other recipe" not in md


def test_code_caption_and_numbered_lines():
    html = ('<pre><span class="code-caption">Language: Python Filename: example.py</span>'
            '<code class="language-python"><span class="lineno">1</span>x = 2<br>'
            '<span class="line-number">2</span>print(x)</code></pre>')
    assert html_markdown(html) == "```python\nx = 2\nprint(x)\n```"
    assert html_markdown("<pre><code>1 23 42</code></pre>") == "```\n1 23 42\n```"


def test_table_keeps_header_and_first_column():
    html = ('<table><thead><tr><th>Phone<th>Storage</thead>'
            '<tbody><tr><th>Example 1<td>128 GB<tr><th>Example 2<td>256 GB</tbody></table>')
    assert html_markdown(html) == (
        "| Phone | Storage |\n| --- | --- |\n| Example 1 | 128 GB |\n| Example 2 | 256 GB |")


async def test_source_html_host_preserves_first_column_and_header_in_one_read(tmp_path):
    import httpx
    from bilatu.config import load
    from bilatu.fetcher import Fetcher
    from test_bilatu import crw_ok, transport

    config = tmp_path / "bilatu.toml"
    config.write_text('source_html_hosts=["Docs.Example"]\nallow_private_targets=true\n'
                      '[[lanes]]\nname="fixture"\ncrw="http://crw"')
    source = ("<main><h1>Product comparison and storage conditions</h1><p>Keep the fruit cool for longer storage.</p>"
              "<table><tr><th>Fruit</th><th>Temperature</th></tr>"
              "<tr><th>Pear</th><td>4 C</td></tr></table></main>")
    calls = []
    route = {("crw", "/v1/scrape"): crw_ok(md="4 C", raw=source)}
    async with httpx.AsyncClient(transport=transport(route, calls)) as client:
        page = await Fetcher(load(config), client).fetch("https://docs.example/storage")
    assert page.ok and "| Fruit | Temperature |" in page.markdown and "| Pear | 4 C |" in page.markdown
    assert len(calls) == 1
