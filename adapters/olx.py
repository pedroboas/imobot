from bs4 import BeautifulSoup
import re
import hashlib
import unicodedata
from adapters.utils import extract_image


# All 61 official freguesias / uniões de freguesias of Concelho de Barcelos (normalized)
BARCELOS_OLX_PARISHES = {
    "abade de neiva",
    "aborim",
    "adaes",
    "airo",
    "aldreu",
    "alheira",
    "alheira e igreja nova",
    "igreja nova",
    "alvelos",
    "alvito",
    "alvito (sao pedro e sao martinho) e couto",
    "alvito sao pedro",
    "alvito sao martinho",
    "couto",
    "arcozelo",
    "areias",
    "areias de vilar",
    "areias de vilar e encourados",
    "encourados",
    "balugaes",
    "barcelinhos",
    "barcelos",
    "barcelos, vila boa e vila frescainha",
    "barcelos, vila boa e vila frescainha (sao martinho e sao pedro)",
    "vila boa",
    "vila frescainha",
    "vila frescainha (sao martinho)",
    "vila frescainha (sao pedro)",
    "barqueiros",
    "cambeses",
    "campo",
    "campo e tamel (sao pedro fins)",
    "tamel (sao pedro fins)",
    "carapecos",
    "carreira",
    "carreira e fonte coberta",
    "fonte coberta",
    "carvalhal",
    "carvalhas",
    "chavao",
    "chorente",
    "chorente, goios, courel, pedra furada e gueral",
    "goios",
    "courel",
    "pedra furada",
    "gueral",
    "cossourado",
    "creixomil",
    "creixomil e mariz",
    "mariz",
    "cristelo",
    "durraes",
    "durraes e tregosa",
    "tregosa",
    "fornelos",
    "fragoso",
    "galegos",
    "galegos (santa maria)",
    "galegos (sao martinho)",
    "gamil",
    "gamil e midoes",
    "midoes",
    "gilmonde",
    "lama",
    "lijo",
    "macieira de rates",
    "manhente",
    "martim",
    "milhazes",
    "milhazes, vilar de figos e faria",
    "vilar de figos",
    "faria",
    "moure",
    "negreiros",
    "negreiros e chavao",
    "oliveira",
    "palme",
    "panque",
    "paradela",
    "pereira",
    "perelhal",
    "pousa",
    "quintiaes",
    "quintiaes e aguiar",
    "aguiar",
    "remelhe",
    "roriz",
    "santa eugenia de rio covo",
    "rio covo (santa eugenia)",
    "rio covo (santa eulalia)",
    "sequeade",
    "sequeade e bastuco (sao joao e santo estevao)",
    "bastuco",
    "bastuco (sao joao)",
    "bastuco (santo estevao)",
    "silva",
    "silveiros",
    "silveiros e rio covo (santa eulalia)",
    "tamel",
    "tamel (santa leocadia)",
    "tamel (santa leocadia) e vilar do monte",
    "vilar do monte",
    "tamel (sao verissimo)",
    "ucha",
    "varzea",
    "viatodos",
    "viatodos, grimancelos, minhotaes e monte de fralaes",
    "grimancelos",
    "minhotaes",
    "monte de fralaes",
    "vila cova",
    "vila cova e feitos",
    "feitos",
    "vila seca",
}


def _normalize(text):
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'\s+', ' ', text).lower().strip()


def _clean_tag_text(tag):
    if not tag:
        return ""
    parts = [
        str(s).strip()
        for s in tag.strings
        if getattr(s, "parent", None) is None or s.parent.name not in ("style", "script")
    ]
    return " ".join(p for p in parts if p).strip()


def _extract_location_place(item):
    loc_tag = item.find('p', {'data-testid': 'location-date'})
    loc_text = _clean_tag_text(loc_tag)
    if not loc_text:
        return None
    # Format: "Arcozelo - Hoje às 19:45" or "Apúlia E Fão - 17 de dezembro de 2026"
    place = re.split(r'\s+[-–—]\s+', loc_text, maxsplit=1)[0].strip()
    return place or None


def parse_olx(html_content):
    """
    Parser for OLX.pt listings.
    Targets elements with 'data-testid="l-card"', strictly filters to
    Concelho de Barcelos parishes, and extracts property details.
    """
    soup = BeautifulSoup(html_content, 'html.parser')
    properties = []
    seen_ids = set()

    # OLX listings are in cards with data-testid="l-card"
    listings = soup.find_all('div', {'data-testid': 'l-card'})

    for item in listings:
        try:
            # Strictly verify parish belongs to Concelho de Barcelos
            place = _extract_location_place(item)
            if not place or _normalize(place) not in BARCELOS_OLX_PARISHES:
                continue

            # Extract ID from id attribute
            prop_id = item.get('id')

            # Link and Title
            link_tag = item.find('a', href=True)
            url = link_tag['href'] if link_tag else ""
            if url and not url.startswith('http'):
                url = "https://www.olx.pt" + url

            title_tag = item.find('h4') or item.find('h6')
            title = _clean_tag_text(title_tag) or "Sem título"

            # Price (strip inline Emotion <style> tags before extracting price)
            price_tag = item.find('p', {'data-testid': 'ad-price'})
            price_raw = _clean_tag_text(price_tag)
            price_match = re.search(r'\d+(?:[\s.\u00a0]\d{3})*(?:,\d{2})?\s*€', price_raw)
            price = price_match.group(0).strip() if price_match else (price_raw or "Preço não disponível")

            if not prop_id and url:
                prop_id = hashlib.md5(url.encode()).hexdigest()

            if not prop_id or prop_id in seen_ids:
                continue
            seen_ids.add(prop_id)

            # Image
            image_url = extract_image(item, "https://www.olx.pt")

            properties.append({
                'id': str(prop_id),
                'title': title,
                'url': url,
                'price': price,
                'site': 'olx',
                'image_url': image_url,
                'parish': place,
                'location': f"Barcelos, {place}",
            })
        except Exception as e:
            print(f"Erro ao processar um item do OLX: {e}")

    return properties
