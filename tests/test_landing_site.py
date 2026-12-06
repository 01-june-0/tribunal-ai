"""The landing page (site/, published by .github/workflows/pages.yml): it assembles, every local file it names is there,
text from the GitHub API goes in only as text, and none of it ships in the wheel."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_site  # noqa: E402

PAGES = {"ko": "index.html", "en": "en/index.html"}           # the same page in Korean and English
HTML = {lang: (ROOT / "site" / page).read_text(encoding="utf-8") for lang, page in PAGES.items()}
JS = (ROOT / "site" / "assets" / "site.js").read_text(encoding="utf-8")
DEMO_NOTE = {"ko": "지어낸", "en": "made up"}


@pytest.mark.parametrize("lang", PAGES)
def test_the_page_assembles_with_every_local_file_it_names(tmp_path, lang):
    out = build_site.build(tmp_path / "site")
    page = out / PAGES[lang]
    html = page.read_text(encoding="utf-8")
    assert f'<html lang="{lang}">' in html
    local = [u for u in re.findall(r'(?:src|href)="([^"]+)"', html)
             if not u.startswith(("http://", "https://", "#", "mailto:"))]
    assert any(u.endswith("assets/site.js") for u in local) and any(u.endswith("assets/shots/overview.jpg") for u in local)
    for name in local:
        target = (page.parent / name).resolve()
        assert target.is_file() or (target / "index.html").is_file(), name
    for anchor in re.findall(r'href="#([^"]+)"', html):
        assert f'id="{anchor}"' in html, anchor
    assert (out / ".nojekyll").exists()
    assert not list(out.rglob(".DS_Store"))


def test_both_languages_have_the_same_sections_and_link_to_each_other():
    ids = {lang: re.findall(r'<section[^>]*id="([^"]+)"', html) for lang, html in HTML.items()}
    assert ids["ko"] == ids["en"] and "news" in ids["ko"] and "install" in ids["ko"]
    assert 'href="en/" hreflang="en"' in HTML["ko"] and 'href="../" hreflang="ko"' in HTML["en"]
    for html in HTML.values():
        assert html.count('class="star-btn" href="https://github.com/01-june-0/tribunal-ai"') == 2
        assert html.count("data-stars hidden") == 2                   # no count shown until the API says it is worth it


@pytest.mark.parametrize("lang", PAGES)
def test_every_triangle_side_is_drawn(lang):
    # a gradient in the default (bounding-box) units paints nothing on a straight horizontal or vertical line,
    # whose box has no height or width; such a line's gradient must use userSpaceOnUse
    html = HTML[lang]
    lines = re.findall(r'<line x1="([^"]+)" y1="([^"]+)" x2="([^"]+)" y2="([^"]+)" stroke="url\(#(\w+)\)"', html)
    assert len(lines) == 3
    for x1, y1, x2, y2, grad in lines:
        if x1 == x2 or y1 == y2:
            assert re.search(rf'<linearGradient id="{grad}" gradientUnits="userSpaceOnUse"', html), grad


@pytest.mark.parametrize("where", ["", "site", "docs", "site/assets", ".."])
def test_building_never_deletes_the_sources(where):
    with pytest.raises(SystemExit):
        build_site.build(ROOT / where)
    assert (ROOT / "site" / "index.html").is_file()


def test_api_text_goes_in_as_text_and_links_stay_on_this_repository():
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|setAttribute\(\s*[\"'](?:href|src)", JS)
    assert not re.search(r"\.src\s*=", JS)
    assert "textContent" in JS
    # every link set from script passes through safeUrl, which keeps only this repository's GitHub pages
    assigned = re.findall(r"\.href\s*=\s*([^;]+);", JS)
    assert assigned and all(value.startswith("safeUrl(") for value in assigned), assigned
    assert 'indexOf("https://github.com/" + REPO + "/") === 0' in JS


@pytest.mark.parametrize("lang", PAGES)
def test_each_screenshot_carries_the_demo_note(lang):
    html = HTML[lang]
    shots = list(re.finditer(r'<img src="(?:\.\./)?assets/shots/[^"]+"', html))
    assert len(shots) == 3
    for shot in shots:
        caption = re.search(r'<p class="caption">(.*?)</p>', html[shot.end():])
        assert caption and DEMO_NOTE[lang] in caption.group(1)


def _bullets(body, en):
    """Run the page's own bullets() in node, as the Korean (en=False) or English (en=True) page would."""
    source = re.search(r"\n  function bullets\(body\) \{\n.*?\n  \}\n", JS, re.S).group(0)
    script = f"var EN = {'true' if en else 'false'};{source}process.stdout.write(JSON.stringify(bullets({json.dumps(body)})));"
    done = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_each_page_reads_its_own_language_of_the_release_notes():
    assert 'document.documentElement.lang === "en"' in JS
    notes = (ROOT / "docs" / "releases" / "v3.2.0.md").read_text(encoding="utf-8")
    korean, english = _bullets(notes, False), _bullets(notes, True)
    assert len(korean) == 3 and len(english) == 3
    assert all(re.search("[가-힣]", s) for s in korean) and not any(re.search("[가-힣]", s) for s in english)
    # a subheading inside the English part stays in it; only a heading of the same level ends it,
    # and a Korean heading that merely starts with "English" is not the English part
    body = "## 바뀐 점\n- 가\n## English 모드 개선\n- 나\n## English\n### Fixes\n- one\n## 받을 파일\n- 다\n"
    assert _bullets(body, False) == ["가", "나", "다"] and _bullets(body, True) == ["one"]
    assert _bullets("- 가\n- 나", True) == []              # notes with no English part: the page falls back to its own card


def test_the_page_is_published_from_main_and_not_packaged():
    flow = (ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    assert "branches: [main]" in flow and '"site/**"' in flow and '"docs/images/**"' in flow
    assert "scripts/build_site.py build/site" in flow and "path: build/site" in flow and "deploy-pages" in flow
    # the wheel takes only the packages and files it names; site/ is neither
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    packages = re.search(r"^packages\s*=\s*\[([^\]]*)\]", pyproject, re.M).group(1)
    assert "site" not in re.findall(r'"([^"]+)"', packages)
    forced = pyproject.split("[tool.hatch.build.targets.wheel.force-include]", 1)[1].split("\n[", 1)[0]
    assert not any(key.split("/")[0] == "site" for key in re.findall(r'^"([^"]+)"\s*=', forced, re.M))
