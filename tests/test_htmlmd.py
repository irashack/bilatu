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
