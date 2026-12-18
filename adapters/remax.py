from bs4 import BeautifulSoup
from urllib.parse import urlparse, parse_qs
import hashlib
import json
import re
import requests
from adapters.utils import extract_image, extract_image_from_dict

REMAX_IMAGE_CDN = "https://i.maxwork.pt/l-view/"
REMAX_SEARCH_API = "https://remax.pt/api/Listing/PaginatedMultiMatchSearch"
REMAX_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9,en-US;q=0.8",
    "Origin": "https://remax.pt",
    "Referer": "https://remax.pt/",
}


def _build_remax_image_url(item):
    """
    Resolves RE/MAX listing images. The API returns relative paths like
    'listings/12628/7276407/uuid.jpg' which live under https://i.maxwork.pt/l-view/.
    """
    if not isinstance(item, dict):
        return None

    candidates = []
    pic_url = item.get('listingPictureUrl')
    if isinstance(pic_url, str) and pic_url.strip():
        candidates.append(pic_url.strip())

    pics = item.get('listingPictures')
    if isinstance(pics, list):
        for p in pics:
            if isinstance(p, str) and p.strip():
                candidates.append(p.strip())
                break

    for path in candidates:
        if path.startswith('http'):
            return path
        clean_path = path.lstrip('/')
        if clean_path:
            return f"{REMAX_IMAGE_CDN}{clean_path}"

    return extract_image_from_dict(item)


def _extract_from_api_results(results):
    properties = []
    seen_ids = set()

    for item in results:
        if not isinstance(item, dict):
            continue

        listing_id = str(item.get('listingTitle', '') or item.get('listingId', '') or item.get('id', '')).strip()
        tags = (item.get('descriptionTags') or '').strip()

        if tags:
            clean_tags = re.sub(r'^(venda|comprar)-', '', tags, flags=re.I)
            title = clean_tags.replace('-', ' ').title()
            title = re.sub(r'\bT(\d)', r'T\1', title)
        else:
            title = f"Imóvel RE/MAX {listing_id}"

        if tags and listing_id:
            url = f"https://www.remax.pt/pt/imoveis/{tags}/{listing_id}"
        elif tags:
            url = f"https://www.remax.pt/pt/imoveis/{tags}"
        else:
            url = item.get('detailUrl', '') or item.get('url', '')
            if url and not url.startswith('http'):
                url = "https://www.remax.pt" + url

        price_val = item.get('listingPrice') or item.get('price')
        if price_val:
            try:
                price = f"{int(float(price_val)):,} €".replace(',', '.')
            except (ValueError, TypeError):
                price = str(price_val)
        else:
            price = "Preço sob Consulta"

        prop_id = listing_id or (hashlib.md5(url.encode()).hexdigest() if url else "")
        if not prop_id or not url or prop_id in seen_ids:
            continue
        seen_ids.add(prop_id)

        image_url = _build_remax_image_url(item)

        prop = {
            'id': prop_id,
            'title': title,
            'url': url,
            'price': price,
            'site': 'remax',
            'image_url': image_url,
        }

        # Structured attributes from RE/MAX API
        parish = (item.get('regionName3') or '').strip()
        municipality = (item.get('regionName2') or '').strip()
        if parish:
            prop['parish'] = parish
        if municipality:
            prop['location'] = f"{municipality}, {parish}" if parish else municipality

        bedrooms = item.get('numberOfBedrooms')
        if isinstance(bedrooms, (int, float)) and 0 <= int(bedrooms) <= 10:
            prop['typology'] = f"T{int(bedrooms)}"

        raw_area = item.get('livingArea') or item.get('totalArea')
        if raw_area:
            try:
                area_val = int(round(float(raw_area)))
                if 15 <= area_val <= 3000:
                    prop['area_m2'] = area_val
            except (ValueError, TypeError):
                pass

        listing_type_id = item.get('listingTypeID')
        if listing_type_id == 1:
            prop['property_type'] = 'Apartamento'
        elif listing_type_id == 11:
            prop['property_type'] = 'Moradia'

        if item.get('garage') or item.get('parking'):
            prop['has_garage'] = True

        properties.append(prop)

    return properties


def fetch_remax_api(search_url, max_pages=6, page_size=20, timeout=20):
    """
    Fetches RE/MAX listings directly via HTTP without requiring a headless browser:
    1. Fetches the search URL HTML to extract initialSearchFilters from __NEXT_DATA__.
    2. Queries RE/MAX's PaginatedMultiMatchSearch API across pages.
    Returns a list of property dicts on success, or None to trigger browser fallback.
    """
    try:
        session = requests.Session()
        session.headers.update(REMAX_HEADERS)

        resp = session.get(search_url, timeout=timeout)
        if resp.status_code != 200:
            return None

        match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
        if not match:
            return None

        next_data = json.loads(match.group(1))
        page_props = next_data.get('props', {}).get('pageProps', {})
        initial_filters = page_props.get('initialSearchFilters') or {}

        filters = [
            f for f in initial_filters.values()
            if isinstance(f, dict) and f.get('field') and f.get('value') is not None
        ]
        if not filters:
            return None

        # Respect sort query param (?o=-PublishDate), default to newest first
        qs = parse_qs(urlparse(search_url).query)
        sort_param = qs.get('o', ['-PublishDate'])[0] or '-PublishDate'

        all_results = []
        for page_num in range(1, max_pages + 1):
            payload = {
                'filters': filters,
                'pageNumber': page_num,
                'pageSize': page_size,
                'sort': [sort_param],
                'searchValue': '',
            }
            api_resp = session.post(REMAX_SEARCH_API, json=payload, timeout=timeout)
            if api_resp.status_code != 200:
                if page_num == 1:
                    return None
                break

            api_json = api_resp.json()
            page_results = api_json.get('results') or []
            if not page_results:
                break

            all_results.extend(page_results)
            total_pages = int(api_json.get('totalPages') or 1)
            if page_num >= total_pages:
                break

        return _extract_from_api_results(all_results)
    except Exception:
        return None


def parse_remax(html_content, api_data=None):
    """
    Parser for Remax.pt listings.
    Strategy 0: Direct intercepted API data (dict or JSON string)
    Strategy 1: Injected __REMAX_API_DATA__ in HTML
    Strategy 2: __NEXT_DATA__ JSON extraction
    Strategy 3: Rendered DOM parsing fallback
    """
    properties = []

    # Strategy 0: Direct intercepted API data
    if api_data:
        try:
            if isinstance(api_data, str):
                parsed = json.loads(api_data)
            elif isinstance(api_data, dict):
                parsed = api_data
            else:
                parsed = {}

            results = parsed.get('results', [])
            if results:
                props = _extract_from_api_results(results)
                if props:
                    return props
        except Exception as e:
            print("Direct API parsing failed:", e)

    soup = BeautifulSoup(html_content, 'html.parser')

    # Strategy 1: Extract from intercepted API data (injected into DOM)
    api_script = soup.find('script', id='__REMAX_API_DATA__')
    if api_script and api_script.string:
        try:
            data = json.loads(api_script.string)
            results = data.get('results', [])
            if results:
                props = _extract_from_api_results(results)
                if props:
                    return props
        except Exception as e:
            print("API Strategy failed:", e)

    # Strategy 2: Extract from __NEXT_DATA__ JSON (Next.js SSR/SSG)
    next_data = soup.find('script', id='__NEXT_DATA__')
    if next_data and next_data.string:
        try:
            data = json.loads(next_data.string)
            page_props = data.get('props', {}).get('pageProps', {})
            search_info = page_props.get('initialSearchResultsInfo', {})
            results = search_info.get('results', [])

            if results:
                props = _extract_from_api_results(results)
                if props:
                    return props
        except Exception:
            pass

    # Strategy 3: Parse rendered DOM (client-side rendered content)
    cards = soup.find_all('div', attrs={'data-id': re.compile(r'listing-card', re.I)})
    if not cards:
        cards = soup.find_all('a', href=re.compile(r'/(?:pt/)?imoveis/.*?\d+-\d+', re.I))

    seen_ids = set()
    for card in cards:
        try:
            link = card if card.name == 'a' else card.find('a', href=True)
            if not link:
                continue

            url = link.get('href', '')
            if not url or 'comprar/imoveis' in url:
                continue
            if not url.startswith('http'):
                url = "https://www.remax.pt" + url

            prop_id = link.get('itemid') or card.get('itemid')
            if not prop_id:
                id_match = re.search(r'/(\d+-\d+)(?:[/?#]|$)', url)
                prop_id = id_match.group(1) if id_match else hashlib.md5(url.encode()).hexdigest()

            if prop_id in seen_ids:
                continue
            seen_ids.add(prop_id)

            slug_match = re.search(r'/imoveis/([\w-]+)/\d+-\d+', url)
            if slug_match:
                slug = slug_match.group(1)
                slug = re.sub(r'^(venda|comprar)-', '', slug)
                title = slug.replace('-', ' ').title()
                title = re.sub(r'\bT(\d)', r'T\1', title)
            else:
                title = link.get('title', 'Remax Property') or 'Remax Property'

            card_text = card.get_text(separator=" ", strip=True)
            price_match = re.search(r'(\d+[\s.\u00a0]\d{3}(?:[\s.\u00a0]\d+)?)\s*€', card_text)
            if price_match:
                price = price_match.group(0).strip()
            elif 'consulta' in card_text.lower():
                price = "Preço sob Consulta"
            else:
                price = "N/A"

            image_url = extract_image(card, "https://www.remax.pt")

            properties.append({
                'id': str(prop_id),
                'title': title,
                'url': url,
                'price': price,
                'site': 'remax',
                'image_url': image_url
            })
        except Exception:
            continue

    return properties
