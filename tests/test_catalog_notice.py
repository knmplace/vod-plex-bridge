"""The Catalog tab explains an all-zero category list (the Dispatcharr agent's lists never arrived)."""
import os

PAGE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "templates", "index.html")


def _page():
    with open(PAGE, encoding="utf-8") as f:
        return f.read()


def test_zero_count_note_is_wired_to_the_category_grid():
    html = _page()
    assert 'id="catNoCountsNote"' in html
    assert "function categoriesHaveNoCounts(cats)" in html
    # Rendered every time the grid is, so it appears on load and clears after Reload Categories.
    assert "catNoCountsNote').style.display = categoriesHaveNoCounts(allCategories)" in html
    assert "showSettingsSection('setup')" in html.split('id="catNoCountsNote"')[1][:900]
