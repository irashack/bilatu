import httpx
import pytest

from bilatu.fetcher import Fetcher
from bilatu.tidy import tidy
from test_bilatu import cfg, crw_ok, transport


def test_skip():
    assert tidy("- [SKIP TO CONTENT](#main)\nJump to content\n[Skip to main content](/main)\nBody") == "Body"


def test_controls():
    assert tidy("ADVERTISEMENT\n[Sources](#s) [Print](#p) [Share](#q)\n- copy link\n"
                "Tweet Pin\nSources\nShare this recipe") == "Sources\nShare this recipe"


def test_images():
    assert tidy("| ![](flag) UK | ![Icon](a(b)) | ![map](m) |") == "|  UK |  | ![map](m) |"


def test_copy():
    assert tidy("Body\nCopy to clipboard\n\n~~~py\nPython Use with AI Copy\nx\nCopy\n~~~") == (
        "Body\n\n~~~py\nx\nCopy\n~~~")


MENU = "\n".join(f"- [Page {i}](/wiki/{i})" for i in range(10))
BODY = "Words in the article. " * 100


def test_farms():
    assert tidy(f"{MENU}\n{BODY}\n{MENU}") == BODY.strip()
    nine = MENU.split("\n", 1)[1]
    assert tidy(f"{nine}\n{BODY}").startswith(nine)


def test_sections():
    assert tidy("# Article\nBody\n## Empty\n\n## Related stories\n- [Another story](/s)\n"
                "Read on\n## Next\nText\n## Last") == "# Article\nBody\n## Next\nText"


def test_duplicate_heading():
    assert tidy("## Title\n\n## Title\nBody").splitlines().count("## Title") == 1


def test_spacing():
    assert tidy("  Start\n\n\n\nEnd  ") == "Start\n\nEnd"
    assert tidy("Start\n\n\nEnd") == "Start\n\n\nEnd"


@pytest.mark.parametrize("source", [
    "## Ingredients\n- Sea salt\n- 2 eggs\n## Directions\n1. Beat the eggs.",
    "## See also\n- [History](history) for historical context.\n## References\n- Author, Title (2020).",
    f"{BODY}\n{MENU}\n{BODY.strip()}",
    "## Related\n| Name |\n| --- |\n| [Page](url) |",
    "````md\n\nSkip to content\nShare\n![](icon)\n\n\n\n## Empty\n```\n````",
    "## Reply from Jo\n> I agree\n\nThanks for explaining!",
], ids=["recipe", "wikipedia", "middle-links", "table", "code", "forum"])
def test_kept(source):
    assert tidy(source) == source


def test_idempotency():
    source = f"{MENU}\n# Article\n{BODY}\n## Empty\nshare\n## Related\n[Story](s)\n## Last"
    assert tidy(tidy(source)) == tidy(source)


async def test_fetcher_tidies_crw():
    calls = []
    routes = {("pia-crw", "/v1/scrape"): crw_ok("Skip to content\n" + BODY + "\nShare")}
    async with httpx.AsyncClient(transport=transport(routes, calls)) as client:
        page = await Fetcher(cfg(), client).fetch("https://example.org/story")
    assert page.ok and page.markdown == BODY.strip()
    assert calls == [("pia-crw", "/v1/scrape")]


@pytest.mark.parametrize("body", [
    "1. Beat the eggs and salt together until pale.\n2. Pour the mixture into a buttered baking dish.",
    "The answer works because the retry setting belongs to the client.",
    "Tonight: Skies will be cloudy with a chance of rain.",
    "Note: Use the dedicated service account for automated requests.",
])
def test_untyped_prose_fences(body):
    assert tidy(f"```\n{body}\n```") == body
    assert tidy(f"```text\n{body}\n```") == f"```text\n{body}\n```"


def test_adjacent_code_caption():
    code = "```python\nprint('kept')\n```"
    caption = "Language: Python Filename: example.py"
    assert tidy(f"{caption}\n\n{code}") == code
    assert tidy(f"```python\n{caption}\nprint('kept')\n```") == code
    assert tidy(f"{caption}\n\nThis paragraph refers to the demo.") == (
        f"{caption}\n\nThis paragraph refers to the demo.")
