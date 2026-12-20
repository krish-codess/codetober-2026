"""Synthetic city restaurants, written in exactly the landing format the Wayback collector writes.

Why it exists: the archived source is national chain price lists with no city and almost no
descriptions, so it cannot exercise the city comparison or description-based shrinkflation
detection. This generator can, and because it logs every event it plants (truth/*.jsonl), the
rename matcher and the shrinkflation detector can be scored instead of eyeballed.

It reproduces the defects seen in real captures (docs/DATA_PROFILE.md): reformatted names, several
price spellings, unparseable prices, duplicated lines, partial captures, months with no capture,
items that vanish for one capture, fat-finger prices, the same file delivered twice, and captures
that are delivered late.

Deterministic: each restaurant has its own random stream seeded from (seed, restaurant_key)."""

from __future__ import annotations

import json
import random
import re
import shutil
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from mim.collect import write_landing

# Approximate annual change in US CPI food away from home, used only as the drift of menu prices.
ANNUAL_INFLATION = {
    2015: 0.029,
    2016: 0.026,
    2017: 0.023,
    2018: 0.026,
    2019: 0.031,
    2020: 0.034,
    2021: 0.045,
    2022: 0.077,
    2023: 0.071,
    2024: 0.041,
    2025: 0.039,
    2026: 0.037,
}
# city -> (price level, extra annual drift)
CITIES = {
    "New York": (1.25, 0.004),
    "Chicago": (1.05, 0.0),
    "Houston": (0.95, -0.003),
    "San Francisco": (1.30, 0.006),
    "Boston": (1.15, 0.003),
    "Los Angeles": (1.20, 0.005),
}

Item = tuple[str, str, float, str, int]  # name, description, portion, unit, base price in cents


def _cross(bases: list[Item], variants: list[tuple[str, int]], fmt: str = "{v} {b}") -> list[Item]:
    return [
        (fmt.format(v=v, b=n), d, q, u, p + dp) for n, d, q, u, p in bases for v, dp in variants
    ]


MENUS: dict[str, list[Item]] = {
    "mexican": _cross(
        [
            ("Burrito", "flour tortilla, rice, beans, salsa", 14, "oz", 895),
            ("Burrito Bowl", "rice, beans, lettuce, salsa", 16, "oz", 925),
            ("Tacos", "corn tortillas, onion, cilantro", 3, "pc", 795),
            ("Quesadilla", "flour tortilla, melted cheese", 10, "oz", 845),
            ("Nachos", "chips, cheese, beans, jalapenos", 12, "oz", 945),
            ("Enchiladas", "red sauce, cheese, crema", 3, "pc", 1095),
        ],
        [
            ("Chicken", 0),
            ("Carne Asada", 150),
            ("Carnitas", 50),
            ("Al Pastor", 50),
            ("Veggie", -50),
        ],
    )
    + [
        ("Chips & Guacamole", "house-made guacamole", 6, "oz", 495),
        ("Chips & Salsa", "roasted tomato salsa", 5, "oz", 295),
        ("Horchata", "rice milk, cinnamon", 16, "floz", 325),
        ("Mexican Rice", "tomato rice", 8, "oz", 250),
        ("Churros", "cinnamon sugar", 4, "pc", 450),
        ("Elote", "grilled corn, cotija, lime", 1, "", 425),
    ],
    "burgers": _cross(
        [("Milkshake", "hand-spun", 16, "floz", 495)],
        [("Vanilla", 0), ("Chocolate", 0), ("Strawberry", 0)],
    )
    + [
        ("Cheeseburger", "beef patty, american cheese, pickles", 4, "oz", 695),
        ("Double Cheeseburger", "two beef patties, american cheese", 8, "oz", 945),
        ("Bacon Burger", "beef patty, smoked bacon, cheddar", 5.5, "oz", 895),
        ("Mushroom Swiss Burger", "beef patty, mushrooms, swiss", 5.5, "oz", 925),
        ("Veggie Burger", "black bean patty, lettuce, tomato", 4, "oz", 795),
        ("Patty Melt", "beef patty, rye, grilled onions", 5, "oz", 875),
        ("Crispy Chicken Sandwich", "fried chicken breast, pickles", 5, "oz", 795),
        ("Grilled Chicken Sandwich", "grilled chicken breast, lettuce", 5, "oz", 825),
        ("Chicken Tenders", "buttermilk breaded", 5, "pc", 745),
        ("Chicken Nuggets", "all white meat", 10, "pc", 595),
        ("French Fries", "sea salt", 5, "oz", 325),
        ("Sweet Potato Fries", "chipotle mayo", 5, "oz", 395),
        ("Chili Cheese Fries", "beef chili, cheddar", 9, "oz", 595),
        ("Onion Rings", "beer battered", 8, "pc", 425),
        ("Hot Dog", "all-beef frank", 1, "", 495),
        ("Fish Sandwich", "beer battered cod, tartar", 4, "oz", 795),
        ("Side Salad", "mixed greens", 1, "", 395),
        ("Fountain Soda", "free refills", 20, "floz", 225),
        ("Iced Tea", "fresh brewed", 20, "floz", 225),
        ("Apple Pie", "baked daily", 1, "", 295),
        ("Kids Burger", "beef patty, ketchup", 2, "oz", 495),
        ("Breakfast Burger", "beef patty, fried egg, bacon", 5.5, "oz", 975),
        ("Coleslaw", "creamy", 4, "oz", 250),
        ("Mac & Cheese", "three cheese", 6, "oz", 395),
    ],
    "pizza": _cross(
        [
            ("Cheese Pizza", "mozzarella, tomato sauce", 0, "inch", 0),
            ("Pepperoni Pizza", "pepperoni, mozzarella", 0, "inch", 200),
            ("Margherita Pizza", "fresh mozzarella, basil", 0, "inch", 150),
            ("Veggie Pizza", "peppers, onions, mushrooms, olives", 0, "inch", 250),
            ("Meat Lovers Pizza", "pepperoni, sausage, bacon, ham", 0, "inch", 400),
            ("Hawaiian Pizza", "ham, pineapple", 0, "inch", 250),
        ],
        [("Small", 1099), ("Medium", 1399), ("Large", 1699)],
    )
    + [
        ("Garlic Knots", "garlic butter, parmesan", 6, "pc", 495),
        ("Buffalo Wings", "blue cheese dip", 8, "pc", 1095),
        ("Mozzarella Sticks", "marinara", 6, "pc", 695),
        ("Calzone", "ricotta, mozzarella, marinara", 12, "oz", 995),
        ("Caesar Salad", "romaine, croutons, parmesan", 1, "", 795),
        ("Cannoli", "sweet ricotta", 2, "pc", 495),
        ("Meatball Sub", "marinara, provolone", 8, "inch", 895),
        ("Tiramisu", "espresso, mascarpone", 1, "", 595),
    ],
    "chinese": [
        ("General Tso's Chicken", "sweet and spicy sauce", 16, "oz", 1195),
        ("Orange Chicken", "orange peel sauce", 16, "oz", 1195),
        ("Sesame Chicken", "sesame glaze", 16, "oz", 1195),
        ("Kung Pao Chicken", "peanuts, dried chili", 16, "oz", 1150),
        ("Beef with Broccoli", "brown sauce", 16, "oz", 1295),
        ("Mongolian Beef", "scallions, onions", 16, "oz", 1350),
        ("Pepper Steak", "bell peppers, onions", 16, "oz", 1295),
        ("Sweet and Sour Pork", "pineapple, peppers", 16, "oz", 1150),
        ("Twice Cooked Pork", "cabbage, chili bean paste", 16, "oz", 1195),
        ("Mapo Tofu", "sichuan peppercorn", 16, "oz", 1050),
        ("Shrimp with Lobster Sauce", "egg, peas", 16, "oz", 1395),
        ("Shrimp Fried Rice", "egg, scallions", 20, "oz", 1095),
        ("Chicken Fried Rice", "egg, scallions", 20, "oz", 995),
        ("Chicken Lo Mein", "egg noodles, vegetables", 20, "oz", 1050),
        ("Vegetable Chow Mein", "crispy noodles, vegetables", 20, "oz", 950),
        ("Singapore Noodles", "curry rice noodles, shrimp", 20, "oz", 1195),
        ("Egg Rolls", "pork and cabbage", 2, "pc", 395),
        ("Spring Rolls", "vegetable", 3, "pc", 395),
        ("Pork Dumplings", "steamed or fried", 8, "pc", 795),
        ("Crab Rangoon", "cream cheese, crab", 6, "pc", 695),
        ("Scallion Pancake", "ginger soy dip", 1, "", 595),
        ("Hot and Sour Soup", "tofu, bamboo, egg", 12, "floz", 395),
        ("Wonton Soup", "pork wontons", 12, "floz", 395),
        ("Egg Drop Soup", "scallions", 12, "floz", 350),
        ("Steamed Rice", "jasmine", 8, "oz", 200),
        ("Boneless Spare Ribs", "barbecue glaze", 12, "oz", 1095),
        ("Moo Shu Pork", "four pancakes, hoisin", 16, "oz", 1195),
        ("Eggplant in Garlic Sauce", "chinese eggplant", 16, "oz", 1050),
    ],
    "cafe": _cross(
        [
            ("Latte", "espresso, steamed milk", 0, "floz", 425),
            ("Cappuccino", "espresso, foamed milk", 0, "floz", 425),
            ("Cold Brew", "steeped 18 hours", 0, "floz", 395),
            ("Drip Coffee", "house blend", 0, "floz", 250),
            ("Mocha", "espresso, chocolate, milk", 0, "floz", 475),
            ("Chai Latte", "spiced black tea, milk", 0, "floz", 450),
        ],
        [("Small", 0), ("Large", 75)],
    )
    + [
        ("Butter Croissant", "baked every morning", 1, "", 375),
        ("Almond Croissant", "frangipane, sliced almonds", 1, "", 450),
        ("Blueberry Muffin", "streusel top", 5, "oz", 350),
        ("Bagel with Cream Cheese", "plain or everything", 1, "", 395),
        ("Avocado Toast", "sourdough, chili flakes", 2, "pc", 895),
        ("Breakfast Sandwich", "egg, cheddar, bacon, brioche", 6, "oz", 695),
        ("Chocolate Chip Cookie", "sea salt", 3, "oz", 295),
        ("Banana Bread", "walnuts", 4, "oz", 350),
        ("Yogurt Parfait", "granola, berries", 8, "oz", 550),
        ("Quiche Lorraine", "bacon, gruyere", 6, "oz", 695),
        ("Turkey Pesto Panini", "provolone, tomato", 8, "oz", 995),
        ("Fresh Orange Juice", "squeezed to order", 12, "floz", 495),
        ("Hot Chocolate", "whipped cream", 12, "floz", 375),
        ("Cinnamon Roll", "cream cheese icing", 5, "oz", 425),
    ],
    "sandwiches": _cross(
        [
            ("Italian Sub", "salami, ham, provolone, oil and vinegar", 0, "inch", 100),
            ("Turkey Sub", "roast turkey, lettuce, tomato", 0, "inch", 50),
            ("Ham & Cheese Sub", "smoked ham, swiss", 0, "inch", 0),
            ("Meatball Sub", "marinara, provolone", 0, "inch", 50),
            ("Tuna Sub", "tuna salad, lettuce", 0, "inch", 50),
            ("Veggie Sub", "peppers, cucumber, sprouts", 0, "inch", -50),
            ("Roast Beef Sub", "horseradish mayo", 0, "inch", 150),
            ("Chicken Parm Sub", "breaded chicken, marinara, mozzarella", 0, "inch", 100),
            ("Cheesesteak", "shaved ribeye, onions, american", 0, "inch", 200),
        ],
        [("Half", 695), ("Whole", 1195)],
    )
    + [
        ("Kettle Chips", "sea salt", 1.5, "oz", 175),
        ("Soup of the Day", "ask your server", 10, "floz", 495),
        ("Potato Salad", "dill, mustard", 6, "oz", 295),
        ("Pickle Spear", "half sour", 1, "", 100),
        ("Chocolate Brownie", "walnuts", 4, "oz", 325),
        ("Lemonade", "fresh squeezed", 16, "floz", 295),
        ("Garden Salad", "mixed greens, balsamic", 1, "", 695),
        ("BLT", "bacon, lettuce, tomato, toasted white", 6, "oz", 795),
    ],
}
SIZE_PORTION = {  # portions for the size-variant items above
    ("pizza", "Small"): 10,
    ("pizza", "Medium"): 12,
    ("pizza", "Large"): 14,
    ("cafe", "Small"): 12,
    ("cafe", "Large"): 16,
    ("sandwiches", "Half"): 6,
    ("sandwiches", "Whole"): 12,
}
NAME_PARTS = {
    "mexican": (
        ["El", "La", "Casa", "Taqueria", "Cantina"],
        ["Sol", "Luna", "Azteca", "Jalisco", "Oaxaca", "Fuego"],
    ),
    "burgers": (
        ["Big", "Lucky", "Smash", "Corner", "Red"],
        ["Burger Co", "Grill", "Patty Shack", "Burger Bar", "Diner"],
    ),
    "pizza": (
        ["Tony's", "Mama's", "Slice of", "Brick Oven", "Little"],
        ["Pizzeria", "Pizza", "Napoli", "Pie Co", "Sicily"],
    ),
    "chinese": (
        ["Golden", "Jade", "Lucky", "Red", "Happy"],
        ["Dragon", "Wok", "Garden", "Panda", "Lantern", "Palace"],
    ),
    "cafe": (
        ["Blue", "Daily", "Corner", "Little", "Morning"],
        ["Bean", "Grind", "Cup", "Roasters", "Bakery Cafe"],
    ),
    "sandwiches": (
        ["Sal's", "Uptown", "Corner", "Best", "Papa's"],
        ["Deli", "Subs", "Hoagies", "Sandwich Shop", "Heroes"],
    ),
}
UNIT_SPELLINGS = {
    "oz": ["oz", "oz.", "ounce"],
    "floz": ["oz", "fl oz", "oz."],
    "pc": ["pc", "pieces", "pc."],
    "inch": ["inch", '"', "in."],
    "": [""],
}
SYNONYMS = [
    ("Carne Asada", "Steak"),
    ("Veggie", "Vegetarian"),
    (" & ", " and "),
    ("French Fries", "Fries"),
    ("Fountain Soda", "Soft Drink"),
    ("Chicken Tenders", "Chicken Strips"),
    (" Sub", " Hoagie"),
    ("Cheeseburger", "Cheese Burger"),
    ("Drip Coffee", "Brewed Coffee"),
    ("Tacos", "Street Tacos"),
    ("Buffalo Wings", "Wings"),
    ("Pork Dumplings", "Potstickers"),
    ("Milkshake", "Shake"),
]
REBRANDS = ["The Big Stack", "House Favorite", "Chef's Special", "Number One", "The Original"]
FLUFF = [", made fresh daily", ", a customer favorite", " - new recipe", ", locally sourced"]


@dataclass
class _Line:
    name: str
    text: str
    portion: float
    unit: str
    cents: int
    listed: bool = True
    gap: int = 0  # captures left to stay missing


@dataclass
class _Restaurant:
    key: str
    name: str
    city: str
    cuisine: str
    kind: str
    rng: random.Random
    items: list[_Line] = field(default_factory=list)
    pool: list[Item] = field(default_factory=list)
    pressure: float = 1.0
    price_style: int = 0
    desc_style: int = 0
    unit_style: int = 0


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _round_price(cents: float) -> int:
    return max(95, int(round(cents / 5.0)) * 5)


def _portion_text(r: _Restaurant, item: _Line) -> str:
    if not item.unit:
        return ""
    unit = UNIT_SPELLINGS[item.unit][r.unit_style % len(UNIT_SPELLINGS[item.unit])]
    return f"{item.portion:g}{'' if unit == chr(34) else ' '}{unit}"


def _description(r: _Restaurant, item: _Line) -> str | None:
    if r.desc_style == 3:
        return None  # some menus simply have no descriptions
    portion = _portion_text(r, item)
    if not portion:
        return item.text
    return [f"{portion} {item.text}", f"{item.text}. {portion}.", f"{item.text} ({portion})"][
        r.desc_style
    ]


def _price_text(r: _Restaurant, cents: int) -> str:
    dollars = f"{cents / 100:.2f}"
    return [f"${dollars}", dollars, f"$ {dollars}", f"USD {dollars}", dollars.replace(".", ",")][
        r.price_style
    ]


def _restaurants(seed: int, per_city: int) -> list[_Restaurant]:
    out = []
    cuisines = sorted(MENUS)
    for city, (level, _) in CITIES.items():
        for i in range(per_city):
            cuisine = cuisines[i % len(cuisines)]
            first, second = NAME_PARTS[cuisine]
            n = i // len(cuisines)
            name = f"{first[n % len(first)]} {second[(n // len(first) + n) % len(second)]}"
            key = f"{_slug(city)}-{_slug(name)}-{i:02d}"
            rng = random.Random(f"{seed}:{key}")
            r = _Restaurant(
                key, name, city, cuisine, "chain" if rng.random() < 0.3 else "independent", rng
            )
            r.price_style = rng.choices(range(5), [70, 15, 5, 5, 5])[0]
            r.desc_style = rng.choices(range(4), [40, 25, 25, 10])[0]
            r.unit_style = rng.randrange(3)
            markup = level * rng.uniform(0.85, 1.2)
            pool = list(MENUS[cuisine])
            rng.shuffle(pool)
            for name_, text, portion, unit, cents in pool[: rng.randint(18, 26)]:
                portion = portion or SIZE_PORTION[(cuisine, name_.split()[0])]
                r.items.append(_Line(name_, text, portion, unit, _round_price(cents * markup)))
            r.pool = pool[len(r.items) :]
            out.append(r)
    return out


def _rename(rng: random.Random, name: str) -> str:
    for old, new in SYNONYMS:
        if old in name and rng.random() < 0.7:
            return name.replace(old, new)
    roll = rng.random()
    if roll < 0.1:
        return rng.choice(REBRANDS)  # a rename no string similarity can recover
    if roll < 0.4:
        return f"{rng.choice(['Classic', 'Signature', 'House', 'Famous'])} {name}"
    if roll < 0.6:
        return f"{name} {rng.choice(['Supreme', 'Deluxe', 'Special'])}"
    if roll < 0.8 and " " in name:
        head, tail = name.rsplit(" ", 1)
        return f"{tail} - {head}"
    return f"The {name}"


def _shrink(item: _Line) -> float:
    if item.unit == "pc":
        return item.portion - 1 if item.portion >= 3 else item.portion
    if item.unit == "inch":
        return item.portion - (2 if item.portion >= 12 else 1)
    step = 0.5 if item.portion < 10 else 1.0
    return max(step, round(item.portion * 0.87 / step) * step)


def _evolve(r: _Restaurant, month: date, truth: list[dict[str, Any]]) -> None:
    """One month of what the restaurant does to its menu, whether or not anyone captures it."""
    rng = r.rng
    annual = ANNUAL_INFLATION[month.year] + CITIES[r.city][1]
    r.pressure *= (1 + annual) ** (1 / 12)
    hot = 3.0 if 2021 <= month.year <= 2023 else 1.0  # shrinkflation clusters when costs spike
    busy = 2.0 if r.kind == "chain" else 1.0  # chains rotate their menus faster

    def log(event: str, item: _Line, **extra: Any) -> None:
        truth.append(
            {
                "event": event,
                "restaurant_key": r.key,
                "month": month.isoformat()[:7],
                "item": item.name,
                **extra,
            }
        )

    if rng.random() < 0.11:
        for item in r.items:
            if item.listed and rng.random() < 0.85:
                item.cents = _round_price(item.cents * r.pressure * rng.gauss(1.0, 0.015))
        r.pressure = 1.0

    for item in r.items:
        if not item.listed:
            continue
        if item.unit and rng.random() < 0.0015 * hot:
            before, item.portion = item.portion, _shrink(item)
            if item.portion != before:
                price_before = item.cents
                if rng.random() < 0.3:
                    item.cents = _round_price(item.cents * rng.uniform(1.02, 1.04))
                log(
                    "shrink",
                    item,
                    unit=item.unit,
                    portion_before=before,
                    portion_after=item.portion,
                    price_before=price_before,
                    price_after=item.cents,
                )
        if rng.random() < 0.002:
            new_name = _rename(rng, item.name)
            if not any(other.name == new_name for other in r.items):
                log("rename", item, new_name=new_name)
                item.name = new_name
        if rng.random() < 0.003:
            log("desc_rewrite", item)
            base = item.text
            for fluff in FLUFF:
                base = base.removesuffix(fluff)
            item.text = base + rng.choice([f for f in FLUFF if not item.text.endswith(f)])
        if rng.random() < 0.002 * busy:
            log("retire", item)
            item.listed = False
        elif rng.random() < 0.002:
            item.gap = rng.randint(1, 2)

    if r.pool and rng.random() < 0.03 * busy:
        name, text, portion, unit, cents = r.pool.pop()
        portion = portion or SIZE_PORTION[(r.cuisine, name.split()[0])]
        price = cents * CITIES[r.city][0]
        for y in range(2015, month.year):
            price *= 1 + ANNUAL_INFLATION[y]
        item = _Line(name, text, portion, unit, _round_price(price))
        r.items.append(item)
        log("add", item)


def _capture(r: _Restaurant, month: date) -> list[dict[str, Any]]:
    """What a crawler would record this month, defects included."""
    rng = r.rng
    captured_at = datetime(
        month.year,
        month.month,
        rng.randint(1, 28),
        rng.randrange(24),
        rng.randrange(60),
        tzinfo=UTC,
    )
    shout = rng.random() < 0.05  # the site was restyled in capitals for a while
    listed = []
    for item in r.items:
        if not item.listed:
            continue
        if item.gap:
            item.gap -= 1
            continue
        listed.append(item)
    if rng.random() < 0.01:
        listed = listed[: max(2, len(listed) // 4)]  # the page was cut off
    lines = []
    for item in listed:
        name = item.name.upper() if shout else item.name
        if rng.random() < 0.03:
            name = f"  {name.replace(' ', '  ')}®"
        price = _price_text(r, item.cents)
        roll = rng.random()
        if roll < 0.002:
            price = rng.choice(["Market Price", "", "$-1.00", "8.9.5", "$4.00 - $6.00"])
        elif roll < 0.0025:
            price = _price_text(r, item.cents * 10)  # decimal point slipped
        line: dict[str, Any] = {
            "source_system": "synthetic",
            "restaurant_key": r.key,
            "restaurant_name": r.name,
            "restaurant_type": r.kind,
            "city": r.city,
            "cuisine": r.cuisine,
            "captured_at": captured_at.isoformat(),
            "source_url": f"https://example.invalid/{r.key}/menu",
            "section": None,
            "item_name": name,
            "description": _description(r, item),
            "size": None,
            "price_text": price,
        }
        roll = rng.random()
        if roll < 0.0005:
            line["item_name"] = "   "
        elif roll < 0.001:
            line["captured_at"] = "1999-12-31T00:00:00+00:00"
        elif roll < 0.0015:
            del line["city"]
        lines.append(line)
        if rng.random() < 0.005:
            lines.append(dict(line))
    return lines


def _months(start: date, end: date) -> list[date]:
    out, m = [], start
    while m <= end:
        out.append(m)
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def generate(
    data_dir: Path,
    seed: int = 4,
    per_city: int = 30,
    start: date = date(2015, 1, 1),
    end: date = date(2026, 9, 1),
) -> dict[str, int]:
    restaurants = _restaurants(seed, per_city)
    truth: list[dict[str, Any]] = []
    stats = {"restaurants": len(restaurants), "months": 0, "files": 0, "lines": 0, "late_files": 0}
    landing = data_dir / "landing" / "menus" / "synthetic"
    for month in _months(start, end):
        on_time: list[dict[str, Any]] = []
        late: list[dict[str, Any]] = []
        for r in restaurants:
            _evolve(r, month, truth)
            if r.rng.random() < 0.8:
                # 0.5% of captures reach us long after the month they describe
                (late if r.rng.random() < 0.005 else on_time).extend(_capture(r, month))
        key = month.isoformat()[:7]
        path = landing / key / "captures.jsonl.gz"
        stats["files"] += write_landing(path, on_time)
        stats["lines"] += len(on_time) + len(late)
        stats["months"] += 1
        if late:
            # held back outside landing/: move the folder in to see late arrival handled
            stats["late_files"] += write_landing(
                data_dir / "late" / "menus" / "synthetic" / key / "late.jsonl.gz", late
            )
        if month.month == 6 and month.year % 4 == 0 and path.exists():
            shutil.copyfile(path, path.with_name("captures-redelivered.jsonl.gz"))
    truth_path = data_dir / "truth" / "synthetic_events.jsonl"
    truth_path.parent.mkdir(parents=True, exist_ok=True)
    truth_path.write_text("".join(json.dumps(t) + "\n" for t in truth), encoding="utf-8")
    stats["truth_events"] = len(truth)
    return stats
