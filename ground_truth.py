"""Recomputes the expected answers in tasks_tests.py straight from the practice sites. Free, no Moss account.

    python3 ground_truth.py
"""
import html
import json
import re
import urllib.error
import urllib.request

BOOKS, QUOTES, HEROKU = "https://books.toscrape.com/catalogue/", "https://quotes.toscrape.com/", "https://the-internet.herokuapp.com/"
bad = []


def get(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "practice-site-check/1"}), timeout=40).read().decode("utf-8", "replace")


def expect(what, ok, got=""):
    print("ok   " if ok else "WRONG", what, got)
    if not ok:
        bad.append(what)


page = get(BOOKS + "a-light-in-the-attic_1000/index.html")
expect("c2, c6: UPC a897fe39b1053632, 22 in stock", "a897fe39b1053632" in page and "In stock (22 available)" in page)
main = page.split("product_main")[1]
expect("c3: price 51.77, 3 stars", "51.77" in main[:300] and re.search(r"star-rating (\w+)", main).group(1) == "Three")
expect("c3, c8: the page has no phone number", "phone" not in page.lower() and "tel:" not in page.lower())

books, name, pages = [], "index.html", 0
while name:
    t = get(BOOKS + "category/books/romance_8/" + name)
    pages += 1
    books += [(float(re.sub(r"[^\d.]", "", c)), html.unescape(a), pages) for a, c in re.findall(r'<h3><a href="[^"]+" title="([^"]+)".*?price_color">(.*?)<', t, re.S)]
    n = re.search(r'class="next"><a href="([^"]+)"', t)
    name = n and n.group(1)
expect("c8 paging: Reservations for Two, 11.10, 35 books, page 2 of 2", len(books) == 35 and min(books) == (11.10, "Reservations for Two", 2) and pages == 2, f"{min(books)} {len(books)} books, {pages} pages")

first = json.loads(get(QUOTES + "api/quotes?page=1"))["quotes"]
expect("c8 JavaScript page: 10 quotes, the last by Steve Martin", len(first) == 10 and first[-1]["author"]["name"] == "Steve Martin", f"{len(first)} {first[-1]['author']['name']}")
js = get(QUOTES + "js/")
expect("c8 JavaScript page: the quotes are not in the plain HTML", '<div class="quote"' not in js.split("<script")[0] and "Steve Martin" in js)

slow = get(HEROKU + "dynamic_loading/2")
expect("c8 slow load: the page's script shows Hello World!", "Hello World!" in slow)
try:
    get(BOOKS + "no-such-book_99999/index.html")
    expect("c8 missing page: 404", False, "it exists")
except urllib.error.HTTPError as e:
    expect("c8 missing page: 404", e.code == 404, e.code)

print("all expected answers match" if not bad else f"{len(bad)} expected answers are wrong, do not run the C groups yet")
raise SystemExit(1 if bad else 0)
