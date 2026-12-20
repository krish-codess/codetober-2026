"""The three page layouts found in the archive (docs/DATA_PROFILE.md), cut down to a few rows
each but keeping the markup that matters."""

import gzip

from mim.parse_html import decode, extract_menu_lines

LAYOUT_2013 = b"""<html><body><h1>Chipotle Prices</h1>
<table id="tablepress-25" class="tablepress">
<thead><tr class="row-1"><th>Food</th><th>Size</th><th>Price</th></tr></thead>
<tbody>
<tr><td colspan="3" class="column-1"><h2>Burrito, Bowl, Tacos &amp; Salad</h2></td></tr>
<tr><td>Burrito (Chicken)</td><td></td>
    <td><input type="hidden" class="table-press-ori" value="$6.50" /><span>$6.50</span></td></tr>
<tr><td>Burrito (Steak)</td><td></td><td>$7.50</td></tr>
<tr><td colspan="3"><h2>Drinks</h2></td></tr>
<tr><td>Soda</td><td>Large</td><td>$1.90</td></tr>
<tr><td>Kid&#8217;s Drink</td><td>Regular</td><td></td></tr>
</tbody></table></body></html>"""

LAYOUT_2024 = """<html><body>
<h3><span>Most Popular</span></h3>
<table><thead><tr><th>FOOD</th><th>PRICE</th><th>CAL</th></tr></thead><tbody>
<tr><td>10 pc. Chicken McNuggets\xae</td><td>$7.49</td><td>410 Cal.</td></tr>
<tr><td>Big Mac\xae Meal</td><td>$12.19</td><td>920 - 1160 Cal.</td></tr>
</tbody></table>
<h3>Opening hours</h3>
<table><thead><tr><th>Day</th><th>Hours</th></tr></thead><tbody>
<tr><td>Monday</td><td>6am - 11pm</td></tr></tbody></table>
</body></html>""".encode(
    "cp1252"
)  # the page says UTF-8; the registered-trademark byte says otherwise

LAYOUT_2025 = b"""<html><body>
<h3><span id="Burrito">Burrito</span></h3>
<table><thead><tr><th>Food</th> <th>Size</th> <th>Calories</th> <th>Price ($)</th></tr></thead>
<tbody><tr><td>Chicken</td> <td>Normal</td> <td>180</td> <td>10.70</td></tr></tbody></table>
<h3><span id="Burrito_Bowl">Burrito Bowl</span></h3>
<table><thead><tr><th>Food</th> <th>Size</th> <th>Calories</th> <th>Price ($)</th></tr></thead>
<tbody><tr><td>Chicken</td> <td>Normal</td> <td>180</td> <td>10.70</td></tr></tbody></table>
</body></html>"""


def test_2013_layout_sections_are_rows_and_prices_may_be_wrapped() -> None:
    page = extract_menu_lines(LAYOUT_2013)
    assert page.tables == 1 and page.tables_skipped == 0
    assert page.lines == [
        {"section": "Burrito, Bowl, Tacos & Salad", "item_name": "Burrito (Chicken)", "size": None,
         "description": None, "price_text": "$6.50"},
        {"section": "Burrito, Bowl, Tacos & Salad", "item_name": "Burrito (Steak)", "size": None,
         "description": None, "price_text": "$7.50"},
        {"section": "Drinks", "item_name": "Soda", "size": "Large", "description": None,
         "price_text": "$1.90"},
        # "Kid's Drink" has no price in the page: there is no observation to record
    ]  # fmt: skip


def test_2024_layout_columns_moved_calories_kept_and_other_tables_skipped() -> None:
    page = extract_menu_lines(LAYOUT_2024)
    assert page.tables == 2 and page.tables_skipped == 1
    assert [
        (line["item_name"], line["price_text"], line["description"]) for line in page.lines
    ] == [
        ("10 pc. Chicken McNuggets\xae", "$7.49", "410 Cal."),
        ("Big Mac\xae Meal", "$12.19", "920 - 1160 Cal."),
    ]
    assert {line["section"] for line in page.lines} == {"Most Popular"}


def test_2025_layout_section_comes_from_the_heading_and_prices_have_no_dollar_sign() -> None:
    page = extract_menu_lines(LAYOUT_2025)
    assert [(line["section"], line["item_name"], line["size"], line["price_text"],
             line["description"]) for line in page.lines] == [
        ("Burrito", "Chicken", "Normal", "10.70", "180 Cal."),
        ("Burrito Bowl", "Chicken", "Normal", "10.70", "180 Cal."),
    ]  # fmt: skip


def test_bodies_still_gzip_encoded_are_decoded() -> None:
    assert (
        extract_menu_lines(gzip.compress(LAYOUT_2013)).lines
        == extract_menu_lines(LAYOUT_2013).lines
    )
    assert "\xae" in decode(gzip.compress(LAYOUT_2024))


def test_a_page_without_menu_tables_yields_nothing_rather_than_guessing() -> None:
    page = extract_menu_lines(b"<html><body><p>Temporarily offline</p></body></html>")
    assert page.lines == [] and page.tables == 0
