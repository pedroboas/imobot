from bs4 import BeautifulSoup
import json
import re
import unicodedata


def _normalize(text):
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in text if not unicodedata.combining(c)).lower().strip()


def _parse_area(size_str):
    if not size_str:
        return None
    m = re.search(r'(\d{2,4}(?:[.,]\d{1,2})?)', str(size_str))
    if m:
        try:
            val = int(round(float(m.group(1).replace(',', '.'))))
            if 15 <= val <= 3000:
                return val
        except ValueError:
            pass
    return None


def _parse_from_next_data(soup):
    """
    Extracts organic search results from CustoJusto's __NEXT_DATA__ (listItems),
    excluding paid galleryAds/spotlightPartner ads and strictly filtering for Barcelos.
    """
    script = soup.find('script', id='__NEXT_DATA__')
    if not script or not script.string:
        return None

    try:
        data = json.loads(script.string)
    except Exception:
        return None

    page_props = data.get('props', {}).get('pageProps', {})
    list_items = page_props.get('listItems')
    if not isinstance(list_items, list):
        return None

    properties = []
    seen_ids = set()

    for item in list_items:
        if not isinstance(item, dict):
            continue

        # Strict municipality filter: keep only Barcelos listings
        loc = item.get('locationNames') or {}
        county = _normalize(loc.get('county', ''))
        if county != 'barcelos':
            continue

        raw_url = (item.get('url') or '').split('?')[0].strip()
        if not raw_url:
            continue
        url = raw_url if raw_url.startswith('http') else f"https://www.custojusto.pt{raw_url}"

        prop_id = str(item.get('listID') or '').strip()
        if not prop_id:
            id_match = re.search(r'-(\d{6,})(?:[/?#]|$)', url)
            prop_id = id_match.group(1) if id_match else url

        if prop_id in seen_ids:
            continue
        seen_ids.add(prop_id)

        title = (item.get('title') or '').strip() or "Imóvel CustoJusto"

        price_val = item.get('price')
        if price_val is not None and price_val != '':
            try:
                price = f"{int(float(price_val)):,} €".replace(',', '.')
            except (ValueError, TypeError):
                price = f"{price_val} €"
        else:
            price = "Preço N/A"

        image_url = item.get('imageFullURL') or None
        if image_url and 'data:image' in image_url:
            image_url = None

        params = item.get('params') or {}
        typology = params.get('rooms') if isinstance(params, dict) else None
        if typology and not re.match(r'^T\d+$', str(typology).strip(), re.I):
            typology = None
        elif typology:
            typology = str(typology).strip().upper()

        area_m2 = _parse_area(params.get('size')) if isinstance(params, dict) else None
        parish = (loc.get('parish') or '').strip() or None
        body = (item.get('body') or '').strip()

        prop = {
            'id': prop_id,
            'title': title,
            'url': url,
            'price': price,
            'site': 'custojusto',
            'image_url': image_url,
            'location': f"Barcelos, {parish}" if parish else "Barcelos",
        }
        if parish:
            prop['parish'] = parish
        if typology:
            prop['typology'] = typology
        if area_m2:
            prop['area_m2'] = area_m2
        if body:
            prop['description'] = body

        properties.append(prop)

    return properties


def parse_custojusto(html_content):
    """
    Parser for CustoJusto.pt listings.
    Strategy 1: __NEXT_DATA__ organic listItems strictly filtered to Barcelos.
    Strategy 2: DOM fallback excluding gallery/spotlight ads and requiring Barcelos in card text.
    """
    soup = BeautifulSoup(html_content, 'html.parser')

    # Strategy 1: Structured organic results from __NEXT_DATA__
    next_props = _parse_from_next_data(soup)
    if next_props is not None:
        return next_props

    # Strategy 2: DOM fallback
    properties = []
    links = soup.find_all('a', href=re.compile(r'/braga/imobiliario/.*?-\d{6,}', re.I))
    seen_ids = set()

    for link in links:
        try:
            raw_href = link.get('href', '')
            if not raw_href:
                continue

            # Ignore paid gallery / spotlight ads (often from other municipalities)
            href_lower = raw_href.lower()
            if any(utm in href_lower for utm in ('utm_medium=gallery', 'utm_medium=spotlight', 'utm_source=li')):
                continue

            clean_href = raw_href.split('?')[0]
            url = clean_href if clean_href.startswith('http') else "https://www.custojusto.pt" + clean_href

            id_match = re.search(r'-(\d{6,})(?:[/?#]|$)', url)
            prop_id = id_match.group(1) if id_match else url

            if prop_id in seen_ids:
                continue

            # Title
            h2 = link.find(['h2', 'h3'])
            title = h2.get_text(strip=True) if h2 else (link.get('title') or "Imóvel CustoJusto")

            # Climb parent hierarchy for Price, Image, and Location verification
            price = "Preço N/A"
            image_url = None
            is_barcelos = "barcelos" in _normalize(title)
            parent = link
            for _ in range(6):
                if not parent:
                    break
                parent_text = parent.get_text(" ", strip=True)
                if "barcelos" in _normalize(parent_text):
                    is_barcelos = True
                if "€" in parent_text and price == "Preço N/A":
                    price_match = re.search(r'(\d+[\s.\u00a0]?\d{3})\s*€', parent_text)
                    if price_match:
                        price = price_match.group(0).strip()

                if not image_url:
                    img = parent.find('img')
                    if img:
                        src = img.get('src') or img.get('data-src') or img.get('data-original')
                        if src and 'data:image' not in src:
                            image_url = src
                parent = parent.parent

            if not is_barcelos:
                continue

            seen_ids.add(prop_id)
            properties.append({
                'id': str(prop_id),
                'title': title,
                'url': url,
                'price': price,
                'site': 'custojusto',
                'image_url': image_url
            })
        except Exception:
            continue

    return properties
