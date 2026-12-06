"""The landing page (site/, published by .github/workflows/pages.yml): it assembles, every local file it names is there,
text from the GitHub API goes in only as text, and none of it ships in the wheel."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_site  # noqa: E402

HTML = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "site" / "assets" / "site.js").read_text(encoding="utf-8")


def test_the_page_assembles_with_every_local_file_it_names(tmp_path):
    out = build_site.build(tmp_path / "site")
    html = (out / "index.html").read_text(encoding="utf-8")
    local = [u for u in re.findall(r'(?:src|href)="([^"]+)"', html)
             if not u.startswith(("http://", "https://", "#", "mailto:"))]
    assert "assets/site.css" in local and "assets/site.js" in local and "assets/shots/overview.jpg" in local
    for name in local:
        assert (out / name).is_file(), name
    for anchor in re.findall(r'href="#([^"]+)"', html):
        assert f'id="{anchor}"' in html, anchor
    assert (out / ".nojekyll").exists()
    assert not list(out.rglob(".DS_Store"))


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


def test_each_screenshot_carries_the_demo_note():
    shots = list(re.finditer(r'<img src="assets/shots/[^"]+"', HTML))
    assert len(shots) == 3
    for shot in shots:
        caption = re.search(r'<p class="caption">(.*?)</p>', HTML[shot.end():])
        assert caption and "지어낸" in caption.group(1)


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
