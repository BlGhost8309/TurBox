"""Text extraction and local review filters adapted from HotelResearch 0.1.0."""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import urljoin
from bs4 import BeautifulSoup

from turbox.jobs import now

MONTHS = ('январ', 'феврал', 'март', 'апрел', 'ма', 'июн', 'июл', 'август', 'сентябр', 'октябр', 'ноябр', 'декабр')


def normalized(text):
    return re.sub(r'\s+', ' ', text.casefold().replace('ё', 'е')).strip()


def parse_date(value):
    if not value:
        return None
    raw = value.strip()
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError:
        pass
    match = re.search(r'\b(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})\b', raw)
    if match:
        day, month, year = map(int, match.groups())
        try:
            return date(year + 2000 if year < 100 else year, month, day).isoformat()
        except ValueError:
            return None
    return None


def text_of(node):
    return node.get_text('\n', strip=True) if node else None


def extract_reviews(html, url, hotel_id, detail=False):
    soup = BeautifulSoup(html, 'html.parser')
    nodes = soup.select('article.rev-grid') if detail else []
    if not nodes:
        nodes = soup.select('[itemtype$="/Review"], [data-review-id], article.review, .review-item, .review-block, section.hreview')
    if not nodes and detail and soup.select_one('[itemprop="reviewBody"], .review__text, .review-text, .js-review-text'):
        nodes = [soup.select_one('main') or soup.body or soup]
    items = []
    for node in nodes:
        body = node.select_one('[itemprop="reviewBody"], .review__text, .review-text, [data-review-text], .js-review-text, .hreview__content .bth__txt')
        if not body and not detail:
            continue
        link = None if detail else node.select_one('a[href*="/review/"]')
        review_url = urljoin(url, link['href']) if link else url
        match = re.search(r'/review/(\d+)', review_url)
        rid = node.get('data-review-id') or (match.group(1) if match else None)
        if not rid:
            continue  # Do not invent a source ID or bind a whole listing as one review.
        copied = BeautifulSoup(str(body) if body else "", 'html.parser')
        for excluded in copied.select('.comment, [data-comment-id], .hotel-response, script, style'):
            excluded.decompose()
        content = copied.get_text('\n', strip=True)
        published = node.select_one('[itemprop="datePublished"], time, .review-date, .rev-ip--border .mr20 b, .hreview__type span')
        pub_value = (published.get('content') or published.get('datetime') or text_of(published)) if published else None
        stay_node = node.select_one('[data-stay-date], .stay-date, .review__stay, .time-block .hint-parent, .hreview__year-date')
        stay_raw = (stay_node.get('data-stay-date') or text_of(stay_node)) if stay_node else None
        stay_date = parse_date(stay_raw)
        stay_month = stay_date[:7] if stay_date else None
        if stay_raw and not stay_month:
            year = re.search(r'\b(20\d{2})\b', stay_raw)
            for i, stem in enumerate(MONTHS, 1):
                if year and re.search(r'\b' + stem, stay_raw.casefold()):
                    stay_month = f'{year[1]}-{i:02d}'
                    break
        rating_node = node.select_one('[itemprop="ratingValue"], .review-rating, .rating__bb, .hreview__bb-rate b')
        rating = None
        if rating_node:
            m = re.search(r'\d+(?:[.,]\d+)?', rating_node.get('content') or text_of(rating_node) or '')
            rating = float(m[0].replace(',', '.')) if m else None
            if rating is not None and not 0 <= rating <= 5:
                rating = None
        categories = {}
        detailed_scores = {}
        for element in node.select('.rating__detail li'):
            score, label = element.select_one('b'), element.select_one('span')
            if score and label:
                detailed_scores[normalized(label.get_text(" ", strip=True))] = score.get_text(strip=True)
        for field, (selectors, label) in {
            'food': ('[data-food-rating], [itemprop="foodRating"], .hreview__bb-food b', 'питание'),
            'service': ('[data-service-rating], [itemprop="serviceRating"], .hreview__bb-serv b', 'сервис'),
            'accommodation': ('[data-accommodation-rating], [itemprop="accommodationRating"], .hreview__bb-acomm b', 'размещение'),
        }.items():
            element = node.select_one(selectors)
            value = (element.get(f'data-{field}-rating') or element.get('content') or text_of(element)) if element else detailed_scores.get(label)
            number = re.fullmatch(r'\s*([0-5](?:[.,]\d+)?)\s*', value or '')
            if number and (score := float(number[1].replace(',', '.'))) <= 5:
                categories[f'{field}_rating'] = score
        recommendation = node.select_one('[data-recommended]')
        recommended = recommendation.get('data-recommended') if recommendation else node.get('data-recommended')
        recommended = {'true': True, 'false': False, '1': True, '0': False}.get(str(recommended).lower())
        if recommended is None:
            if node.select_one('.recommend-icon.fa-thumbs-up, .hreview__rec.fa-thumbs-up'):
                recommended = True
            elif node.select_one('.recommend-icon.fa-thumbs-down, .hreview__rec.fa-thumbs-down'):
                recommended = False
        review_kind = node.get('data-review-kind')
        if not review_kind:
            kind = text_of(node.select_one('.hreview__type, .rating__check .bold')) or ''
            detected = re.match(r'^\s*(корректный отзыв|рекламный тур|correct review|advertising tour|мини[- ]отзыв|mini[- ]review|отзыв|review)\b', kind, re.I)
            review_kind = detected[1].casefold() if detected else None
        from core.parser.extractors import _affects_hotel_rating

        affects_hotel_rating = _affects_hotel_rating(review_kind)
        source_status = node.select_one('.rev-ip:not(.rev-ip--border) b')
        status_text = normalized(source_status.get_text(" ", strip=True)) if source_status else ""
        if status_text.startswith("статус отзыва:"):
            if "не влияет на рейтинг отеля" in status_text:
                affects_hotel_rating = False
            elif "влияет на рейтинг отеля" in status_text:
                affects_hotel_rating = True
        comments = []
        comment_scope = soup if detail else node
        comment_nodes = comment_scope.select('[data-comment-id], .comment, .hotel-response')
        for c in comment_nodes:
            body_node = c.select_one('.comment-text, .js-comment-text, .comment__txt')
            if not body_node and c.select_one('[data-comment-id], .comment, .hotel-response'):
                continue
            date_node = c.select_one('time, .comment-date, .comment__date')
            role_text = text_of(c.select_one('.comment__user')) or ''
            comment_text = text_of(body_node or c)
            if not comment_text:
                continue
            comments.append({'id': c.get('data-comment-id') or c.get('data-id'),
                             'kind': 'hotel_response' if 'hotel-response' in c.get('class', []) or c.get('data-role') == 'hotel' or 'Отельер' in role_text else 'user_comment',
                             'text': comment_text,
                             'published_at': parse_date(date_node.get('datetime') or text_of(date_node)) if date_node else None})
        advantages = text_of(node.select_one('.review-pros, [data-pros], .pros-cons ul.green'))
        disadvantages = text_of(node.select_one('.review-cons, [data-cons], .pros-cons ul.red'))
        if content:
            truncated = bool(body.select_one('a[href*="/review/"], .read-more')) or content.endswith(('...', '…'))
            text_status = 'partial' if not detail or truncated else 'complete'
        elif re.search(r'(?<!\d)0\s+символов\s+в\s+тексте|(?:текст отзыва|текст рецензии) отсутствует'
                       r'|автор отзыва не дал разв[её]рнутого описания',
                       node.get_text(" ", strip=True), re.I):
            text_status = 'absent'
        elif body or advantages or disadvantages or published or stay_node or rating_node:
            text_status = 'extraction_error'
        else:
            continue
        tourist = node.select_one('.tourist-category, .time-block > span:first-child, .hreview__bb-whom .hint')
        category = re.sub(r'^Отдыхал[аи]?\s+', '', tourist.get_text(' ', strip=True), flags=re.I) if tourist else None
        items.append({'id': str(rid), 'hotel_id': hotel_id, 'source': 'tophotels', 'url': review_url,
                      'title': text_of(node.select_one('[itemprop="name"], .title h1, .hreview__content .bth__ttl-h1')
                                       or node.select_one('h1, h2, h3')),
                      'text': content, 'text_complete': text_status == 'complete', 'text_status': text_status,
                      'advantages': advantages, 'disadvantages': disadvantages,
                      'rating': rating, 'published_at': parse_date(pub_value), 'stay_date': stay_date,
                      'stay_month': stay_month, 'stay_raw': stay_raw,
                      'tourist_category': category,
                      'comments': comments, 'comments_complete': False, 'fetched_at': now(),
                      'recommended': recommended, 'review_kind': review_kind,
                      'affects_hotel_rating': affects_hotel_rating, **categories})
    return deduplicate(items)


def deduplicate(items):
    by_id, content_hashes = {}, set()
    for item in items:
        identity = (item.get('source'), item.get('hotel_id'), item.get('id'))
        signature = (item.get('hotel_id'), normalized(item.get('text') or ''), item.get('stay_month'))
        if identity in by_id:
            previous = by_id[identity]
            if (bool(item.get('text_complete')), len(item.get('text') or '')) >= (
                    bool(previous.get('text_complete')), len(previous.get('text') or '')):
                by_id[identity] = item
        elif not signature[1] or signature not in content_hashes:
            by_id[identity] = item
            content_hashes.add(signature)
    return list(by_id.values())


def filter_reviews(items, stay_from=None, stay_to=None, published_from=None, published_to=None,
                   rating_min=None, rating_max=None, include_unknown_dates=False, stay_months=None, include_unknown_ratings=False):
    result = []
    for item in deduplicate(items):
        accepted = True
        for value, lower, upper in ((item.get('stay_date') or item.get('stay_month'), stay_from, stay_to),
                                    (item.get('published_at'), published_from, published_to)):
            if lower or upper:
                if not value:
                    accepted &= include_unknown_dates
                else:
                    accepted &= not lower or value >= lower[:len(value)]
                    accepted &= not upper or value <= upper[:len(value)]
        rating = item.get('rating')
        if stay_months:
            month = item.get('stay_month')
            accepted &= (int(month[5:7]) in stay_months) if month else include_unknown_dates
        if rating_min is not None:
            accepted &= (include_unknown_ratings if rating is None else rating >= rating_min)
        if rating_max is not None:
            accepted &= (include_unknown_ratings if rating is None else rating <= rating_max)
        if accepted:
            result.append(item)
    return result


def search_reviews(items, groups, mode='any', context=180, offset=0, limit=20, include_comments=False):
    if not isinstance(groups, dict) or not groups or any(not isinstance(v, list) or not v or any(not isinstance(t, str) or not t.strip() for t in v) for v in groups.values()):
        raise ValueError('groups must map topic names to nonempty lists of words/phrases')
    matches, counts = [], {name: 0 for name in groups}
    for item in deduplicate(items):
        # Preserve whitespace positions for reliable slices of the original text.
        texts = [('review', item.get('text', ''))]
        if include_comments:
            texts += [(c['kind'], c['text']) for c in item.get('comments', [])]
        found, fragments = set(), []
        for kind, original in texts:
            windows = []
            for name, terms in groups.items():
                pattern = '|'.join(re.escape(t.replace('ё', 'е').replace('Ё', 'Е')).replace(r'\ ', r'\s+') for t in terms)
                for match in re.finditer(pattern, original.replace('ё', 'е').replace('Ё', 'Е'), re.I):
                    found.add(name)
                    start, end = max(0, match.start() - context), min(len(original), match.end() + context)
                    windows.append((start, end, name))
            merged = []
            for start, end, name in sorted(windows):
                if merged and start <= merged[-1]['end']:
                    merged[-1]['end'] = max(end, merged[-1]['end'])
                    if name not in merged[-1]['groups']:
                        merged[-1]['groups'].append(name)
                else:
                    merged.append({'kind': kind, 'start': start, 'end': end, 'groups': [name]})
            for window in merged:
                window['text'] = original[window['start']:window['end']]
            fragments.extend(merged)
        for name in found:
            counts[name] += 1
        if found and (mode == 'any' or len(found) == len(groups)):
            matches.append({'id': item['id'], 'hotel_id': item['hotel_id'], 'url': item['url'],
                            'stay_month': item.get('stay_month'), 'published_at': item.get('published_at'),
                            'rating': item.get('rating'), 'groups': sorted(found), 'fragments': fragments})
    return {'matched_reviews': len(matches), 'unique_review_mentions': counts,
            'offset': offset, 'limit': limit, 'items': matches[offset:offset + limit],
            'note': 'Mentions are selection signals, not factual confirmations; comments in one thread are not independent witnesses.'}
