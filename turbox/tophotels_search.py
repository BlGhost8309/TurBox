"""Use Core's search and ranking with TurBox's cancellable source transport."""
import re
from dataclasses import replace
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from core.api import HotelAnalyticsService
from core.config import DEFAULT_SETTINGS
from core.parser.hotel_parser import AmbiguousHotelError, HotelNotFoundError, TopHotelsParser

from turbox.reviews import normalized


# Search title formats from Hotel Analytics Bot app/search_display.py.
TITLE_SUFFIX = re.compile(
    r"\s+(?:(?P<stars>[1-5])(?:\*|★)(?:\s+(?P<rating>[0-5](?:[.,]\d{1,2})?))?"
    r"|(?P<reverse_stars>[1-5])\s+(?P<reverse_rating>[0-5](?:[.,]\d{1,2})?)\*"
    r"|(?P<rating_only>[0-5][.,]\d{1,2}))$"
)
NO_RESULTS = re.compile(r"ничего не найдено|нет результатов|найдено\s*[:–-]?\s*0\b|\b0\s+отелей", re.I)


def title_parts(raw):
    title = " ".join(raw.split())
    match = TITLE_SUFFIX.search(title)
    if not match:
        return title, None, None
    stars = match["stars"] or match["reverse_stars"]
    rating = match["rating"] or match["reverse_rating"] or match["rating_only"]
    return title[:match.start()], int(stars) if stars else None, float(rating.replace(",", ".")) if rating else None


def name_key(name):
    name = title_parts(name)[0]
    return normalized(re.sub(r"[^\w\s]", " ", re.sub(r"['’‘ʼ`]", "", name)))


def matching_names(title):
    """Include explicit former names supplied by TopHotels."""
    title = title_parts(title)[0]
    former = re.search(r"\s*\((?:ex\.|бывш\.|ранее)\s+([^()]+)\)\s*$", title, re.I)
    if not former:
        return {name_key(title)}
    return {name_key(title[:former.start()]), name_key(former[1])}


class SearchTransport:
    """Keep the original HTTP response for the conditional Core render step."""

    def __init__(self, fetcher, source_error):
        self.fetcher = fetcher
        self.source_error = source_error
        self.response = None

    def get(self, url):
        try:
            self.response = self.fetcher.get(url)
        except self.source_error as error:
            if error.status == "not_found":
                raise self.source_error("parse_error", "Адрес поиска TopHotels вернул HTTP 404") from error
            raise
        return self.response


class SearchParser(TopHotelsParser):
    """Adapt the asynchronous results panel to the same Core result template."""

    def __init__(self, transport):
        settings = replace(DEFAULT_SETTINGS, parser=replace(DEFAULT_SETTINGS.parser, use_selenium_fallback=True))
        super().__init__(settings=settings, fetcher=transport)
        self.empty = False
        self.details = {}

    def _extract_search_candidates(self, html, hotel_name, country):
        soup = BeautifulSoup(html, "html.parser")
        panel = soup.select_one("#searchItemsPanel")
        scope = panel or soup
        state = scope.select_one("#hotelCount") or scope
        self.empty = bool(NO_RESULTS.search(state.get_text(" ", strip=True)))
        if self.empty or (not panel and not scope.select_one(".search__link, .search__ttl")):
            return []
        if panel:
            for card in scope.select(".suggest__result"):
                anchor = card if card.name == "a" else card.select_one('a[href*="/hotel/"]')
                title = card.select_one(".suggest__ttl")
                if not anchor or not anchor.get("href") or not title or not title.get_text(strip=True):
                    continue
                wrapper = soup.new_tag("section", attrs={"class": "search"})
                card.wrap(wrapper)
                anchor["class"] = [*anchor.get("class", []), "search__link"]
                title["class"] = [*title.get("class", []), "search__ttl"]
        # Feed Core the same title that the Bot shows, without stars and score
        # tokens influencing Core's rank.
        titles = scope.select(".search__ttl")
        for anchor in scope.select("a[href*='/hotel/']"):
            card = anchor.find_parent(class_="search")
            if card and (anchor is not card.select_one("a.search__link") or card.select_one(".search__ttl")):
                continue
            if not anchor.find(["a", "div", "section"]):
                titles.append(anchor)
        for title in titles:
            container = title if title.name == "a" else title.find_parent("a")
            if container is None and (card := title.find_parent(class_="search")):
                container = card.select_one("a.search__link[href]")
            match = re.search(r"/hotel/(al\d+)(?:[/?#]|$)", container.get("href", "") if container else "", re.I)
            name, stars, rating = title_parts(title.get_text(" ", strip=True))
            if match and (stars or rating is not None):
                self.details[match[1].lower()] = stars, rating
                title.string = name
        rows = super()._extract_search_candidates(str(scope), hotel_name, country)
        result = []
        seen = set()
        for row in rows:
            target = urlsplit(row.url)
            if (row.source_id and row.source_id not in seen and target.scheme == "https"
                    and target.netloc in {"tophotels.ru", "www.tophotels.ru"}):
                result.append(row)
                seen.add(row.source_id)
        return result

    def _search_with_selenium(self, hotel_name, country):
        if self.empty:
            return []
        response = self.fetcher.response
        panel = BeautifulSoup(response.text, "html.parser").select_one("#searchItemsPanel")
        if panel and panel.select_one(".suggest__result, #items"):
            def ready(html):
                return self._extract_search_candidates(html, hotel_name, country) or self.empty

            rendered = self.fetcher.fetcher.render_search(response.url, ready)
            rows = self._extract_search_candidates(rendered.text, hotel_name, country)
            if rows or self.empty:
                return rows
        raise self.fetcher.source_error("parse_error", "TopHotels не подтвердил результаты поиска или их отсутствие")


class CandidateSelection(TopHotelsParser):
    """Use Core's decision rule without fetching a second card or redoing search."""

    def __init__(self, candidates):
        self.candidates = candidates

    def search(self, hotel_name, country=None):
        return self.candidates

    def parse_url(self, hotel_url, include_reviews=True):
        return next(candidate for candidate in self.candidates if candidate.url == hotel_url)


def resolve_name(item, fetcher, source_error):
    name, requested_stars, _ = title_parts(item["name"])
    country = item.get("country")
    resort = item.get("resort")
    transport = SearchTransport(fetcher, source_error)
    parser = SearchParser(transport)
    service = HotelAnalyticsService(parser=parser)
    key = name_key(name)
    # One punctuation-free spelling retry for search engines that tokenize
    # apostrophes/hyphens differently. The same Core path ranks both results.
    alternative = re.sub(r"['’‘ʼ`]", "", name)
    alternative = re.sub(r"[-‐‑–—]", " ", alternative)
    results = {}
    for query in dict.fromkeys((name, alternative)):
        query = " ".join(part for part in (query, resort) if part)
        for candidate in service.search_hotels(query, country=country, limit=20):
            previous = results.get(candidate.source_id)
            if previous is None or (key not in matching_names(previous.name) and key in matching_names(candidate.name)):
                results[candidate.source_id] = candidate
        if any(key in matching_names(row.name) for row in results.values()):
            break
    tokens = set(key.split())
    plausible = []
    for row in results.values():
        candidate_name, stars, rating = title_parts(row.name)
        stars, rating = parser.details.get(row.source_id, (stars, rating))
        names = matching_names(candidate_name)
        candidate_key = name_key(candidate_name)
        candidate_tokens = set(candidate_key.split())
        if not tokens or not (key in names or tokens <= candidate_tokens or (len(candidate_tokens) >= 3 and candidate_tokens < tokens)):
            continue
        if country and row.country and normalized(row.country) != normalized(country):
            continue
        if resort and row.region and normalized(row.region) != normalized(resort):
            continue
        exact = key in names and (not requested_stars or not stars or requested_stars == stars)
        # Core can strongly prefer one fuzzy match. A batch auto-selects only a
        # full-name match with confirmed location hints and no equivalent rival.
        eligible = exact and all(not hint or value and normalized(value) == normalized(hint)
                                 for hint, value in ((country, row.country), (resort, row.region)))
        plausible.append((row, candidate_name, stars, rating, eligible))
    exact_matches = [row for row, _, _, _, eligible in plausible if eligible]
    choices = [{"source_id": row.source_id, "url": row.url, "name": label, "stars": stars, "rating": rating,
                "country": row.country, "region": row.region, "score": row.score}
               for row, label, stars, rating, _ in sorted(plausible, key=lambda match: not match[4])[:5]]
    if len(exact_matches) > 1:
        exact_ids = {row.source_id for row in exact_matches}
        return None, [choice for choice in choices if choice["source_id"] in exact_ids]
    ranked = sorted((row for row, *_ in plausible), key=lambda row: row.score, reverse=True)
    try:
        chosen = CandidateSelection(ranked).parse_by_name(name, country, include_reviews=False)
    except (AmbiguousHotelError, HotelNotFoundError):
        chosen = None
    if chosen is not None and chosen in exact_matches:
        return chosen.source_id, choices
    # A sole full-name match beats a similar but differently named property.
    # Multiple full-name matches above always require explicit confirmation.
    return (exact_matches[0].source_id if exact_matches else None), choices
