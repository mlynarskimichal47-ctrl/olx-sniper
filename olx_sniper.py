import json
import os
import time
import requests
from curl_cffi import requests as cffi_requests
from google import genai

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

OLX_API_URL = "https://www.olx.pl/api/v1/offers/"

SEARCH_CONFIGS = [
    {
        "label": "📍 LOKALNIE (Lublin +30km)",
        "params": {
            "offset": 0,
            "limit": 30,
            "sort_by": "created_at:desc",
            "city_id": 10119,
            "distance": 30,
            "filter_float_price:from": 300,
            "filter_float_price:to": 5000,
        },
    },
    {
        "label": "📦 CAŁA POLSKA (Przesyłka OLX)",
        "params": {
            "offset": 0,
            "limit": 30,
            "sort_by": "created_at:desc",
            "courier": 1,
            "filter_float_price:from": 300,
            "filter_float_price:to": 5000,
        },
    },
]

# Wykluczone: Nieruchomości, Praca, Usługi, Zwierzęta, Moda, Dla dzieci
BLACKLIST_CATEGORIES = {3, 4, 619, 103, 87, 88}
SEEN_FILE = "seen_offers.json"

client = genai.Client(api_key=GEMINI_API_KEY)

PROMPT_TEMPLATE = """
Jesteś bezlitosnym flipperem. Oceń poniższe ogłoszenie z OLX pod kątem szybkiego zakupu i odsprzedaży z zyskiem (minimum 20-30% na czysto).

ZASADY:
1. Analizuj WYŁĄCZNIE przedmioty z konkretną, rozpoznawalną marką i modelem (elektronika, elektronarzędzia, sprzęt sportowy, moto, audio, konsole itp.).
2. Jeśli przedmiotu nie da się jednoznacznie wycenić (np. zwykłe meble, ubrania, nieznane części, brak modelu) -> ODRZUĆ.
3. Wyłapuj red flagi w opisie (uszkodzony, nie sprawdzany, brak ładowarki, podejrzanie niska cena jak za scam).
4. Zwróć odpowiedź WYŁĄCZNIE w formacie JSON:
{{
  "decyzja": "TAK" lub "NIE",
  "szacowana_wartosc": "widełki w zł",
  "zysk_na_czysto": "kwota w zł",
  "powod": "maksymalnie 2 krótkie zdania: dlaczego warto i na co uważać"
}}

OGŁOSZENIE:
Tytuł: {title}
Cena: {price}
Opis: {description}
"""

def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()

def save_seen(seen_ids):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen_ids)[-3000:], f)

def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    requests.post(url, json={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False
    }, timeout=10)

def analyze_offer(title, price, description):
    prompt = PROMPT_TEMPLATE.format(title=title, price=price, description=description[:1500])
    try:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config={"response_mime_type": "application/json"}
        )
        return json.loads(response.text)
    except Exception as e:
        print(f"Błąd Gemini: {e}")
        return {"decyzja": "NIE"}

def check_olx():
    seen = load_seen()

    for config in SEARCH_CONFIGS:
        label = config["label"]
        try:
            resp = cffi_requests.get(
                OLX_API_URL,
                params=config["params"],
                impersonate="chrome",
                timeout=15
            )
            resp.raise_for_status()
            offers = resp.json().get("data", [])
        except Exception as e:
            print(f"Błąd pobierania OLX ({label}): {e}")
            continue

        for offer in offers:
            offer_id = str(offer.get("id"))
            if offer_id in seen:
                continue

            seen.add(offer_id)
            if offer.get("category", {}).get("id") in BLACKLIST_CATEGORIES:
                continue

            title = offer.get("title", "Brak tytułu")
            url = offer.get("url", "")
            description = offer.get("description", "").replace("<br />", "\n")

            price = "Brak ceny"
            for param in offer.get("params", []):
                if param.get("key") == "price":
                    price = param.get("value", {}).get("label", "Brak ceny")
                    break

            print(f"[{label}] Analizuję: {title} ({price})")
            result = analyze_offer(title, price, description)
            time.sleep(2)

            if result.get("decyzja") == "TAK":
                msg = (
                    f"{label}\n"
                    f"🔥 <b>OKAZJA: {title}</b>\n"
                    f"💰 <b>Cena:</b> {price}\n"
                    f"📈 <b>Wartość rynkowa:</b> {result.get('szacowana_wartosc')}\n"
                    f"💵 <b>Szacowany zysk:</b> {result.get('zysk_na_czysto')}\n"
                    f"📝 <b>Info:</b> {result.get('powod')}\n"
                    f"🔗 {url}"
                )
                send_telegram(msg)

    save_seen(seen)

if __name__ == "__main__":
    check_olx()
